"""Bundled, read-only MCP integration over stdio (plan capability C08).

server.py is a fixed, trusted executable that speaks newline-delimited JSON-RPC 2.0 on stdin and
stdout. client.py launches it with a constrained environment, negotiates the protocol version,
checks the tool catalog against the pinned schema digests in the registry, and enforces message
size and response deadlines. No remote MCP servers, no model-specified program paths.
"""

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18")
