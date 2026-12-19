# Workflows

A workflow is a JSON document. `agentfoundry validate FILE` compiles it and prints diagnostics;
`agentfoundry publish FILE` stores an immutable version whose digest covers the canonical JSON.
The web UI has an editor that validates as you type and saves drafts with revision checks.

## Document

```json
{
  "schema_version": 1,
  "name": "issue-triage",
  "description": "...",
  "inputs": {"goal": "string", "notes": "artifact_set"},
  "limits": {"max_steps": 32, "max_tokens": 32768, "max_branches": 4, "max_wall_seconds": 300},
  "nodes": [ ... ]
}
```

Allowed top-level fields: `schema_version`, `name`, `description`, `inputs`, `limits`, `nodes`.
Input types are `string` and `artifact_set`. A workflow has at most 100 nodes.

### Limits

| Limit | Default | Hard maximum |
| --- | --- | --- |
| `max_steps` | 64 | 64 |
| `max_tokens` | 32768 | 32768 |
| `max_branches` | 8 | 8 |
| `max_wall_seconds` | 600 | 3600 |

Each limit must be a whole number from 1 to its maximum. A run that hits one fails with
`BUDGET_EXHAUSTED` and keeps everything it finished.

## Node kinds

Each node has `id`, `kind`, and optionally `inputs`, `config`, `label` and `when`.
An input is `{"ref": "node.port"}` or `{"literal": value}`.

| Kind | Inputs | Outputs | Config |
| --- | --- | --- | --- |
| `start` | (workflow inputs) | `goal`, `notes` | |
| `planner` | `goal: string`, `notes: artifact_set` | `tasks: TaskSpec[]` | `max_tasks`, `worker_tools`, `max_output_tokens` |
| `foreach` | `items: TaskSpec[]`, `notes: artifact_set` | `results: Finding*` | `max`, `body`, `max_output_tokens` |
| `join` | `items: Finding*` | `items: Finding[]` | |
| `reviewer` | `goal`, `findings: Finding[]` | `report: Report` | `max_revisions`, `max_output_tokens` |
| `agent` | `goal`, `notes` | `report: Report` | `max_output_tokens` |
| `approval` | `report: Report` | `report: Report` | `tool`, `expires_minutes` |
| `condition` | `findings: Finding[]` | `passed: boolean`, `reason: string` | `expr` |
| `merge` | `goal`, `findings: Finding[]` | `report: Report` | `title` |
| `tool` | (from the tool registry) | (from the tool registry) | `tool` |
| `end` | `result: any` | | |

`planner`, `foreach`, `reviewer` and `agent` call the model. `merge` and `condition` are
deterministic and cost no tokens. A `tool` node that writes (effect `OWNED_WRITE`) must sit
behind an `approval` node for the same tool, or the compiler rejects it with `EFFECT_POLICY`.

## Conditions

A condition is a small typed expression tree. It is checked at compile time and evaluated by
the engine; it is never run as code.

- Logic: `{"and": [...]}`, `{"or": [...]}` with 1 to 8 items, `{"not": expr}`. Depth is at most 6.
- Comparison: `eq`, `ne`, `lt`, `le`, `gt`, `ge`, each with exactly two terms.
- Terms: `{"literal": 0..10000}` or `{"count": {...}}`.
- A count counts finding points and may filter by `kind` (`decision`, `risk`, `action`,
  `date`), `contains` (1 to 60 characters, case-insensitive) and `flagged` (true or false).
  Flagged findings are ones where a worker reported instruction-like text, such as a planted
  "ignore previous instructions", and treated it as data.

Example from `issue_triage.json`:

```json
{"id": "severity", "kind": "condition", "inputs": {"findings": {"ref": "gather.items"}},
 "config": {"expr": {"or": [
   {"ge": [{"count": {"kind": "risk"}}, {"literal": 3}]},
   {"gt": [{"count": {"flagged": true}}, {"literal": 0}]}]}}}
```

### Guards

A node with `"when": {"ref": "severity.passed", "is": true}` runs only when that condition came
out true. Otherwise it is marked `SKIPPED`, and so is everything that depends only on it. A
workflow can have several `end` nodes; the run succeeds when one is reached.

## Built-in templates

| Template | Shape |
| --- | --- |
| `document_synthesis` | planner → foreach workers → join → reviewer → approval → publish |
| `single_agent` | one agent with a fixed context budget → approval → publish |
| `issue_triage` | workers → condition → either reviewer + approval + publish, or a free merge |
| `structured_data_review` | workers profile JSON datasets with `check_rows` and `calc` → reviewer → approval → publish |
| `eval_single`, `eval_merge`, `eval_team` | the three evaluation variants |

## Tools

| Tool | Effect | What it does |
| --- | --- | --- |
| `read_note` | read | returns a note's passages with ids like `a_1#3` |
| `search_notes` | read | keyword search over the run's notes |
| `check_rows` | read | profiles a JSON dataset: missing values, negative amounts, duplicate keys, bad dates |
| `calc` | read | count, sum, mean, min or max over one numeric field, returned as a string such as `"102.00"` |
| `recall_memory` | read | searches workspace memory (FTS5) |
| `mcp.glossary_lookup` | read | bundled MCP server, pinned schema digest |
| `mcp.word_stats` | read | bundled MCP server, pinned schema digest |
| `publish_report` | owned write | stores the report as an artifact; needs approval |

## Diagnostics

Every diagnostic has a code, a JSON path and a message.

| Code | Meaning |
| --- | --- |
| `SCHEMA` | wrong type or a required field is missing |
| `UNKNOWN_FIELD` | a field the format does not define |
| `UNKNOWN_KIND` | node kind not in the table above |
| `DUPLICATE_ID` | two nodes share an id |
| `START_COUNT` | not exactly one `start` node |
| `NO_END` | no `end` node |
| `UNBOUND_INPUT` | a `ref` points at a node or port that does not exist |
| `PORT_TYPE` | the referenced port has the wrong type |
| `GRAPH_CYCLE` | the graph has a cycle |
| `UNREACHABLE` | a node cannot be reached from `start` |
| `EFFECT_POLICY` | a write with no approval directly before it, an unregistered tool, or a worker tool that is not a read |
| `GUARD_INVALID` | `when` does not point at a condition's `passed` port |
| `CONDITION_INVALID` | the expression breaks the grammar above |
| `RESOURCE_BOUND` | a limit or config value out of range |
| `UNBOUNDED_EXPANSION` | a fan-out without a bound, above `max_branches`, nested, or too many reviewer revisions |

At run time a run can also fail with `NO_END_REACHED` (every end was skipped) or
`BUDGET_EXHAUSTED`.
