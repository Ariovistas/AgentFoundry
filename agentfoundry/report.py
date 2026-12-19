"""Deterministic Markdown rendering of a validated report. Same report, same bytes."""

from __future__ import annotations

from typing import Any


def render_markdown(report: dict[str, Any], workflow: str) -> bytes:
    lines = [f"# {report['title']}", ""]
    if not report["sections"]:
        lines += ["No cited decisions, risks, actions or dates were found in the inputs.", ""]
    for sec in report["sections"]:
        lines += [f"## {sec['heading']}", ""]
        for claim in sec["claims"]:
            refs = ", ".join(f"`{e}`" for e in claim["evidence"])
            lines.append(f"- {claim['text']} ({refs})")
        lines.append("")
    if report.get("limitations"):
        lines += ["## Limitations", ""]
        lines += [f"- {x}" for x in report["limitations"]]
        lines.append("")
    lines += ["---", f"Produced by the AgentFoundry beta workflow `{workflow}`. Every claim cites the "
              "note passage it came from (`note-id#passage`).", ""]
    return "\n".join(lines).encode("utf-8")
