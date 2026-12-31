"""Subprocess adapter for the private Brain tool backend."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from src.gateway.profiles import WRITE_TOOLS

_MODULE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


# The backend gives an action 60 seconds and a mail batch 300 (`handler_timeout` in the
# action executor), after it has started and looked at each mail.
_TOOL_TIME_LIMITS = {"mail_archive_batch": 600.0}
_LEAST_TIME_LIMIT_FOR_A_CHANGE = 120.0


def tool_time_limit(name: object, default: float) -> float:
    """Seconds a tool may take; stopping one that changes something leaves it half done."""
    least = _LEAST_TIME_LIMIT_FOR_A_CHANGE if name in WRITE_TOOLS else 0.0
    return max(default, _TOOL_TIME_LIMITS.get(str(name), least))


class BackendError(RuntimeError):
    """The backend could not safely complete a bridge operation."""


class BackendTimeoutError(BackendError):
    """The backend exceeded its configured deadline."""


@dataclass(frozen=True)
class BridgeSettings:
    directory: Path
    python: Path
    module: str = "src.brain.mcp.pi_bridge"
    timeout_seconds: float = 60.0
    max_output_bytes: int = 16 * 1024 * 1024

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> BridgeSettings:
        raw_directory = environment.get(
            "BRAIN_MCP_BACKEND_DIR",
            environment.get("BRAIN_DIR", str(Path.home() / "brain")),
        )
        directory = Path(raw_directory).expanduser()
        raw_python = environment.get(
            "BRAIN_MCP_BACKEND_PYTHON",
            environment.get("BRAIN_PYTHON", str(directory / ".venv" / "bin" / "python")),
        )
        module = environment.get("BRAIN_MCP_BACKEND_MODULE", cls.module).strip()
        if not _MODULE_PATTERN.fullmatch(module):
            raise BackendError("BRAIN_MCP_BACKEND_MODULE must be a dotted Python name")

        try:
            timeout = float(environment.get("BRAIN_MCP_TIMEOUT_SECONDS", "60"))
            max_output = int(environment.get("BRAIN_MCP_MAX_OUTPUT_BYTES", str(16 * 1024 * 1024)))
        except ValueError as exc:
            raise BackendError("backend timeout and output limit must be numeric") from exc
        if not 0.1 <= timeout <= 300:
            raise BackendError("BRAIN_MCP_TIMEOUT_SECONDS must be between 0.1 and 300")
        if not 1024 <= max_output <= 64 * 1024 * 1024:
            raise BackendError("BRAIN_MCP_MAX_OUTPUT_BYTES must be between 1 KiB and 64 MiB")

        return cls(
            directory=directory,
            python=Path(raw_python).expanduser(),
            module=module,
            timeout_seconds=timeout,
            max_output_bytes=max_output,
        )


class CommandBackend:
    """Invoke a one-shot JSON bridge without a shell."""

    def __init__(self, settings: BridgeSettings):
        self.settings = settings

    def invoke(
        self,
        operation: str,
        payload: dict[str, Any] | None = None,
        *,
        environment: Mapping[str, str] | None = None,
    ) -> Any:
        """Run the bridge once; ``environment`` adds or replaces variables for that process only."""
        if operation not in {"list", "call"}:
            raise BackendError(f"unsupported backend operation: {operation}")
        if not self.settings.directory.is_dir():
            raise BackendError("configured Brain backend directory does not exist")
        if not self.settings.python.is_file():
            raise BackendError("configured Brain Python interpreter does not exist")

        request = json.dumps(payload or {}, separators=(",", ":")).encode("utf-8")
        command = [
            str(self.settings.python),
            "-m",
            self.settings.module,
            operation,
        ]
        completed = _run_bounded(
            command,
            cwd=self.settings.directory,
            request=request,
            timeout_seconds=(
                tool_time_limit((payload or {}).get("name"), self.settings.timeout_seconds)
                if operation == "call" else self.settings.timeout_seconds
            ),
            max_stdout_bytes=self.settings.max_output_bytes,
            max_stderr_bytes=min(self.settings.max_output_bytes, 64 * 1024),
            environment=environment,
        )
        if completed.returncode != 0:
            raise BackendError(f"backend {operation} failed")
        try:
            return json.loads(completed.stdout)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackendError(f"backend {operation} returned invalid JSON") from exc


@dataclass(frozen=True)
class _Completed:
    returncode: int
    stdout: bytes


def _run_bounded(
    command: list[str],
    *,
    cwd: Path,
    request: bytes,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    environment: Mapping[str, str] | None = None,
) -> _Completed:
    """Run a bridge while bounding both captured streams during execution."""
    process_environment = {**os.environ, **(environment or {})}
    try:
        process = subprocess.Popen(  # noqa: S603 - fixed executable and no shell
            command,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=process_environment,
        )
    except OSError as exc:
        raise BackendError(f"could not start backend: {exc.strerror}") from exc

    assert process.stdin is not None
    assert process.stdout is not None
    assert process.stderr is not None
    stdout = bytearray()
    stderr = bytearray()
    overflow = threading.Event()
    readers = [
        threading.Thread(
            target=_drain_bounded,
            args=(process.stdout, stdout, max_stdout_bytes, overflow, process),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_bounded,
            args=(process.stderr, stderr, max_stderr_bytes, overflow, process),
            daemon=True,
        ),
    ]
    writer = threading.Thread(target=_send, args=(process.stdin, request), daemon=True)
    for thread in (writer, *readers):
        thread.start()

    try:
        try:
            returncode = process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise BackendTimeoutError(f"backend exceeded {timeout_seconds:g} seconds") from exc
    finally:
        for thread in (writer, *readers):
            thread.join(timeout=1)

    if overflow.is_set():
        raise BackendError("backend output exceeded the configured limit")
    return _Completed(returncode=returncode, stdout=bytes(stdout))


def _send(stream: BinaryIO, request: bytes) -> None:
    """Write the request in a thread, so that a child that does not read it runs into the time limit."""
    with contextlib.suppress(OSError):
        stream.write(request)
    with contextlib.suppress(OSError):
        stream.close()


def _drain_bounded(
    stream: BinaryIO,
    target: bytearray,
    limit: int,
    overflow: threading.Event,
    process: subprocess.Popen[bytes],
) -> None:
    while chunk := stream.read(64 * 1024):
        remaining = limit - len(target)
        if remaining > 0:
            target.extend(chunk[:remaining])
        if len(chunk) > remaining:
            overflow.set()
            process.kill()
            return
