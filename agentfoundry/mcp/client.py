"""Client for the bundled MCP server. One short-lived process per call keeps it stateless."""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import sys
import tempfile
import time
from typing import Any

from agentfoundry.canonical import digest
from agentfoundry.mcp import SUPPORTED_VERSIONS
from agentfoundry.tools import REGISTRY

MAX_MESSAGE_BYTES = 64 * 1024
CLIENT_VERSION = SUPPORTED_VERSIONS[0]


class McpError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def pinned_catalog() -> dict[str, str]:
    """Server tool name -> pinned input-schema digest, from the registry."""
    return {t.removeprefix("mcp."): s.schema_digest for t, s in REGISTRY.items() if s.adapter == "mcp"}


class McpSession:
    """A connection to the bundled server: fixed executable, constrained env, bounded I/O."""

    def __init__(self, timeout_s: float = 5.0):
        self.timeout_s = timeout_s
        env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        if os.environ.get("AF_MCP_FAULT"):
            env["AF_MCP_FAULT"] = os.environ["AF_MCP_FAULT"]  # test hook only
        # The program is fixed: this interpreter running the bundled module. Nothing a model or a
        # workflow writes can choose it.
        self.proc = subprocess.Popen([sys.executable, "-m", "agentfoundry.mcp.server"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                     cwd=tempfile.gettempdir())
        self.sel = selectors.DefaultSelector()
        self.sel.register(self.proc.stdout, selectors.EVENT_READ)
        self.buf = b""
        self.next_id = 1
        self.version: str | None = None
        self.catalog: dict[str, dict] = {}

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            self.proc.kill()
            self.proc.wait()
        self.sel.close()

    def __enter__(self) -> McpSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _send(self, msg: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def _read_line(self, deadline: float) -> bytes:
        while b"\n" not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0 or not self.sel.select(timeout=left):
                raise McpError("TOOL_TIMEOUT", f"no response from the MCP server within {self.timeout_s:.0f} s")
            chunk = os.read(self.proc.stdout.fileno(), 65536)  # type: ignore[union-attr]
            if not chunk:
                raise McpError("TOOL_FAILED", "the MCP server closed the connection")
            self.buf += chunk
            if len(self.buf) > MAX_MESSAGE_BYTES:
                raise McpError("TOOL_RESULT_TOO_LARGE", "MCP message larger than 64 KiB")
        line, _, self.buf = self.buf.partition(b"\n")
        return line

    def request(self, method: str, params: dict) -> dict:
        mid = self.next_id
        self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        line = self._read_line(time.monotonic() + self.timeout_s)
        try:
            msg = json.loads(line)
        except ValueError as exc:
            raise McpError("TOOL_FAILED", "malformed JSON-RPC message from the MCP server") from exc
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise McpError("TOOL_FAILED", "not a JSON-RPC 2.0 message")
        if "id" not in msg:
            raise McpError("UNEXPECTED_MESSAGE", f"unexpected server notification {str(msg.get('method'))[:40]!r}")
        if msg["id"] != mid:
            raise McpError("TOOL_FAILED", "response id does not match the request")
        if "error" in msg:
            raise McpError("TOOL_FAILED", f"server error: {str(msg['error'].get('message'))[:80]}")
        result = msg.get("result")
        if not isinstance(result, dict):
            raise McpError("TOOL_FAILED", "response has no result object")
        return result

    def handshake(self) -> dict[str, Any]:
        init = self.request("initialize", {"protocolVersion": CLIENT_VERSION, "capabilities": {},
                                           "clientInfo": {"name": "agentfoundry", "version": "1"}})
        version = init.get("protocolVersion")
        if version not in SUPPORTED_VERSIONS:
            raise McpError("VERSION_UNSUPPORTED", f"server offered protocol {version!r}; "
                                                  f"supported: {', '.join(SUPPORTED_VERSIONS)}")
        self.version = version
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = self.request("tools/list", {}).get("tools", [])
        self.catalog = {t.get("name"): t for t in tools if isinstance(t, dict)}
        pins = pinned_catalog()
        for name, want in pins.items():
            got = self.catalog.get(name)
            if got is None:
                raise McpError("TOOL_MISSING", f"pinned tool {name!r} is not offered by the server")
            if digest(got.get("inputSchema")) != want:
                raise McpError("SCHEMA_DRIFT", f"schema of {name!r} differs from the pinned version")
        return {"protocol": version, "server": init.get("serverInfo", {}), "tools": sorted(self.catalog)}

    def call(self, name: str, arguments: dict) -> dict:
        if name not in pinned_catalog():
            raise McpError("TOOL_UNKNOWN", f"{name!r} is not a pinned tool")
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise McpError("TOOL_FAILED", "the tool reported an error")
        data = result.get("structuredContent")
        if not isinstance(data, dict):
            raise McpError("TOOL_FAILED", "the tool returned no structured content")
        return data


def call_tool(tool_id: str, arguments: dict, timeout_s: float = 5.0) -> dict:
    """Registry id (mcp.<name>) -> result. Opens a session, checks it, calls, closes."""
    with McpSession(timeout_s) as session:
        session.handshake()
        return session.call(tool_id.removeprefix("mcp."), arguments)


def probe(timeout_s: float = 5.0) -> dict[str, Any]:
    """Health check used by the API and the doctor command."""
    t0 = time.monotonic()
    try:
        with McpSession(timeout_s) as session:
            info = session.handshake()
        info.update(ok=True, ms=int((time.monotonic() - t0) * 1000))
        return info
    except McpError as exc:
        return {"ok": False, "code": exc.code, "message": str(exc)}
