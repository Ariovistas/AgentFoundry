"""The bundled read-only MCP server. Run as: python -m agentfoundry.mcp.server

It serves two pure tools, glossary_lookup and word_stats. AF_MCP_FAULT selects a deliberate
fault so the client's checks can be tested: drift, garbage, slow, notify, wrong_id, old_version.
"""

from __future__ import annotations

import json
import os
import sys
import time

from agentfoundry import __version__
from agentfoundry.mcp import SUPPORTED_VERSIONS
from agentfoundry.tools import GLOSSARY_ARGS, WORD_STATS_ARGS, glossary_entries, word_stats

FAULT = os.environ.get("AF_MCP_FAULT", "")


def catalog() -> list[dict]:
    glossary_schema = json.loads(json.dumps(GLOSSARY_ARGS))
    if FAULT == "drift":
        glossary_schema["properties"]["language"] = {"type": "string"}
    return [
        {"name": "glossary_lookup", "description": "Look up a project term in the bundled glossary.",
         "inputSchema": glossary_schema},
        {"name": "word_stats", "description": "Count words, sentences and long words in a text.",
         "inputSchema": WORD_STATS_ARGS},
    ]


def call(name: str, args: dict) -> dict:
    if name == "glossary_lookup":
        term = str(args.get("term", "")).strip().upper()
        entries = glossary_entries()
        if term in entries:
            return {"term": term, "found": True, "definition": entries[term]}
        return {"term": term, "found": False, "definition": None}
    if name == "word_stats":
        return word_stats(str(args.get("text", "")))
    raise KeyError(name)


def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(msg: dict) -> None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return  # notifications such as notifications/initialized need no answer
    if method == "initialize":
        supported = ("2024-11-05",) if FAULT == "old_version" else SUPPORTED_VERSIONS
        asked = msg.get("params", {}).get("protocolVersion")
        version = asked if asked in supported else supported[0]
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "agentfoundry-bundled", "version": __version__}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": catalog()}})
    elif method == "tools/call":
        if FAULT == "garbage":
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
            return
        if FAULT == "slow":
            time.sleep(10)
        if FAULT == "notify":
            send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "unexpected"}})
        params = msg.get("params", {})
        try:
            result = call(params.get("name", ""), params.get("arguments", {}))
        except KeyError:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
            return
        rid = "not-your-id" if FAULT == "wrong_id" else mid
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": json.dumps(result)}],
            "structuredContent": result, "isError": False}})
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        handle(msg)


if __name__ == "__main__":
    main()
