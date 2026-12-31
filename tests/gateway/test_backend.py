from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from src.gateway.backend import (
    BackendError,
    BackendTimeoutError,
    BridgeSettings,
    CommandBackend,
)


def _settings(tmp_path: Path) -> BridgeSettings:
    return BridgeSettings(directory=tmp_path, python=Path(sys.executable), module="fake_bridge")


def _bridge(tmp_path: Path, body: str) -> None:
    (tmp_path / "fake_bridge.py").write_text(body, encoding="utf-8")


def test_backend_invokes_bridge_with_operation_and_payload(tmp_path) -> None:
    _bridge(
        tmp_path,
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        "print(json.dumps({'operation': sys.argv[1], 'payload': payload}))\n",
    )

    result = CommandBackend(_settings(tmp_path)).invoke("call", {"name": "x"})

    assert result == {"operation": "call", "payload": {"name": "x"}}


def test_backend_rejects_unknown_operation_before_launch(tmp_path) -> None:
    with pytest.raises(BackendError, match="unsupported"):
        CommandBackend(_settings(tmp_path)).invoke("delete-everything")


def test_backend_hides_invalid_json(tmp_path) -> None:
    _bridge(tmp_path, "print('not-json')\n")

    with pytest.raises(BackendError, match="invalid JSON"):
        CommandBackend(_settings(tmp_path)).invoke("list")


def test_backend_converts_timeout(tmp_path) -> None:
    _bridge(tmp_path, "import time\ntime.sleep(2)\n")
    settings = BridgeSettings(
        directory=tmp_path,
        python=Path(sys.executable),
        module="fake_bridge",
        timeout_seconds=0.1,
    )

    with pytest.raises(BackendTimeoutError, match="exceeded"):
        CommandBackend(settings).invoke("list")


def test_backend_kills_oversized_output(tmp_path) -> None:
    _bridge(tmp_path, "import sys\nsys.stdout.write('x' * 5000)\n")
    settings = BridgeSettings(
        directory=tmp_path,
        python=Path(sys.executable),
        module="fake_bridge",
        max_output_bytes=1024,
    )

    with pytest.raises(BackendError, match="exceeded"):
        CommandBackend(settings).invoke("list")


def test_backend_does_not_surface_private_stderr(tmp_path) -> None:
    _bridge(
        tmp_path,
        "import sys\nprint('/private/secret/path', file=sys.stderr)\nraise SystemExit(9)\n",
    )

    with pytest.raises(BackendError, match="backend list failed") as captured:
        CommandBackend(_settings(tmp_path)).invoke("list")

    assert "secret" not in str(captured.value)



def test_extra_environment_reaches_only_that_process(tmp_path, monkeypatch) -> None:
    _bridge(
        tmp_path,
        "import json, os\n"
        "print(json.dumps({'value': os.environ.get('ICLOUD_APP_PASSWORD')}))\n",
    )
    monkeypatch.setenv("ICLOUD_APP_PASSWORD", "alex-secret")
    backend = CommandBackend(_settings(tmp_path))

    named = backend.invoke("call", {"name": "x"}, environment={"ICLOUD_APP_PASSWORD": ""})
    usual = backend.invoke("call", {"name": "x"})

    assert named == {"value": ""}
    assert usual == {"value": "alex-secret"}


@pytest.mark.parametrize("timeout, expected", [(60.0, 600.0), (900.0, 900.0)])
def test_a_long_tool_gets_its_own_time_limit(tmp_path, monkeypatch, timeout, expected) -> None:
    from src.gateway import backend
    from src.gateway.backend import _Completed

    limits = []

    def record(command, **kwargs):
        limits.append(kwargs["timeout_seconds"])
        return _Completed(returncode=0, stdout=b"{}")

    monkeypatch.setattr(backend, "_run_bounded", record)
    settings = BridgeSettings(directory=tmp_path, python=Path(sys.executable), timeout_seconds=timeout)
    command = CommandBackend(settings)
    command.invoke("call", {"name": "mail_archive_batch"})
    command.invoke("call", {"name": "mail_search"})
    command.invoke("list")
    assert limits == [expected, timeout, timeout]


def test_no_direct_action_is_stopped_before_its_own_time_limit() -> None:
    from src.brain.actions.executor import handler_timeout
    from src.gateway.backend import tool_time_limit
    from src.gateway.profiles import TRUSTED_WRITE_TOOLS

    default = BridgeSettings.timeout_seconds
    for name in TRUSTED_WRITE_TOOLS:
        assert tool_time_limit(name, default) >= handler_timeout(name) + 30, name


def test_the_time_limit_also_counts_while_the_request_is_sent(tmp_path) -> None:
    _bridge(tmp_path, "import time\ntime.sleep(5)\n")
    settings = BridgeSettings(
        directory=tmp_path, python=Path(sys.executable), module="fake_bridge", timeout_seconds=0.3,
    )

    started = time.monotonic()
    with pytest.raises(BackendTimeoutError, match="exceeded"):
        CommandBackend(settings).invoke("list", {"text": "x" * 300_000})
    assert time.monotonic() - started < 3
