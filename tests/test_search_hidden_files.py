"""The bundled Claude Code program, run with a session's options, may not return hidden files.

The model is a small local HTTP server that asks for one search and records the answer, so
this test checks what the program really does with the options and costs nothing.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import claude_agent_sdk
import pytest

from src.orchestrator.runners.claude_runner import build_options, denied_for

MODEL = "claude-haiku-4-5"
HIDDEN = [".obsidian/plugins/sync/data.json", ".trash/Deleted.md", "Projects/.private/Plan.md", "Projects/.draft.md"]
VISIBLE = ["Projects/Plan.md", "Home.md"]


def _events(content: dict[str, Any], stop_reason: str) -> list[dict[str, Any]]:
    is_tool = content["type"] == "tool_use"
    start = {**content, "input": {}} if is_tool else {**content, "text": ""}
    delta = (
        {"type": "input_json_delta", "partial_json": json.dumps(content["input"])}
        if is_tool else {"type": "text_delta", "text": content["text"]}
    )
    return [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        }},
        {"type": "content_block_start", "index": 0, "content_block": start},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]


class _Model(ThreadingHTTPServer):
    daemon_threads = True
    call: dict[str, Any]
    results: list[str]


class _Handler(BaseHTTPRequestHandler):
    server: _Model

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        content = (body.get("messages") or [{}])[-1].get("content")
        results = [
            block for block in content if block.get("type") == "tool_result"
        ] if isinstance(content, list) else []
        self.server.results += [json.dumps(block.get("content")) for block in results]
        wants_tool = not results and any(
            tool.get("name") == self.server.call["name"] for tool in body.get("tools") or []
        )
        events = (
            _events({"type": "tool_use", "id": "toolu_1", **self.server.call}, "tool_use")
            if wants_tool else _events({"type": "text", "text": "done"}, "end_turn")
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


@pytest.fixture
def model() -> Iterator[_Model]:
    server = _Model(("127.0.0.1", 0), _Handler)
    server.results = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("name, tool_input", [
    ("Grep", {"pattern": "needle", "output_mode": "content"}),
    ("Grep", {"pattern": "needle"}),
    ("Grep", {"pattern": "needle", "glob": "*.md"}),
    ("Glob", {"pattern": "**/*"}),
])
def test_a_search_never_returns_hidden_files(model, tmp_path, name, tool_input):
    vault, home = tmp_path / ".sync" / "vault", tmp_path / "home"
    home.mkdir()
    for relative in [*HIDDEN, *VISIBLE]:
        file = vault / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"needle in {relative}\n")
    model.call = {"name": name, "input": tool_input}
    options = build_options(
        system_prompt="Search.", model=MODEL, effort="low", max_turns=3,
        builtins=["Read", "Glob", "Grep"], brain_tool_names=[], brain_server=None, hooks={},
        cwd=vault, denied=denied_for(["Read", "Glob", "Grep"]), agents=None,
        env={
            "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / "claude"),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_port}",
            "ANTHROPIC_API_KEY": "local-test", "CLAUDE_CODE_OAUTH_TOKEN": "",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        },
    )

    async def run() -> None:
        async for _message in claude_agent_sdk.query(prompt="Search.", options=options):
            pass

    asyncio.run(asyncio.wait_for(run(), timeout=60))

    [found] = model.results
    assert all(relative in found for relative in VISIBLE), found
    assert [relative for relative in HIDDEN if relative in found] == []
