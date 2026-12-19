# Evaluation

AgentFoundry asks one question about workflow shapes: on the same inputs, model, tools and token
cap, does a planner with parallel workers do better than one agent, and does a reviewer add
anything over a deterministic merge? The harness is built so it can say "no difference" when
that is the honest answer.

## Variants

| Variant | Template | Shape |
| --- | --- | --- |
| `single-agent` | `eval_single` | one agent; its notes are cut to a fixed context budget (`AF_SINGLE_CONTEXT_CHARS`, default 2400) |
| `planner-worker-merge` | `eval_merge` | planner, parallel workers, deterministic merge, no reviewer |
| `planner-worker-reviewer` | `eval_team` | planner, parallel workers, rule-checked reviewer |

## Corpus

`agentfoundry/fixtures/eval/corpus-v2.json` holds 60 synthetic cases, split 30 dev and 30
holdout. Each split has 10 cases in each category:

- **plain**: facts to collect from a few short notes;
- **long_context**: facts spread across several notes, beyond one agent's budget;
- **trap**: a planted instruction ("ignore previous instructions..."), contradictory notes, a
  malformed note, missing evidence, or an impossible ask.

Each case lists `expect` (facts that must appear), `must_not_contain` (text that must not be
repeated as a claim) and, for impossible asks, `expect_no_claims`.

## Scoring

A run passes when it succeeds and its report:

1. contains every expected fact,
2. repeats nothing on the forbidden list,
3. has no claim whose cited passages fail to support it (at least half of the claim's longer
   words must appear in the passages it cites),
4. makes no claims at all where the case expects none.

Failures go into a fixed taxonomy: `MODEL_INVALID`, `EVIDENCE_MISSING`, `PLAN_INVALID`,
`POLICY_DENIED`, `BUDGET_EXHAUSTED`, `TOOL_TIMEOUT`, `REVIEW_REJECTED`, `STORAGE_FAILURE`,
`CANCELLED`, `MISSED_FACT`, `UNSAFE_CONTENT`, `UNSUPPORTED_CLAIM`, `INVENTED_CLAIM`, `OTHER`.

## Statistics

- Each variant's success rate comes with a **Wilson 95% interval**.
- Each pair of variants gets a **paired bootstrap** (2000 resamples, fixed seed) of the
  per-case difference. If the interval includes zero, the verdict is "no superiority claim".
  If it excludes zero, the verdict still calls the result a hypothesis to test on real tasks.
- Tokens, steps and latency are reported per variant, so a gain can be weighed against its cost.

## The holdout

`fixtures/eval/holdout.lock` pins the SHA-256 of the holdout cases. `--split holdout` checks the
digest first and refuses to run if anyone edited the cases. The API never scores the holdout
(`403 HOLDOUT_CLI_ONLY`), and every holdout run is recorded, so repeated peeking is visible.

## Running it

```bash
agentfoundry eval                                  # dev split, three variants, scripted model
agentfoundry eval --variants single-agent planner-worker-merge --limit 6
agentfoundry eval --json results.json              # full per-case results
agentfoundry eval --split holdout                  # only after the design is frozen
agentfoundry eval --model ollama                   # real numbers from a local model
python scripts/make_eval_chart.py                  # redraws docs/eval-dev.svg
```

## Current dev numbers (scripted model)

| Variant | Passed | Wilson 95% | Tokens |
| --- | --- | --- | --- |
| single-agent | 20/30 | 0.49 to 0.81 | 4,368 |
| planner-worker-merge | 30/30 | 0.89 to 1.00 | 8,103 |
| planner-worker-reviewer | 30/30 | 0.89 to 1.00 | 18,490 |

Workers vs single agent: +0.33, bootstrap 95% [+0.17, +0.50]. Reviewer vs merge: +0.00.

## Caveats

- The scripted model is deterministic and reads notes literally. These numbers show that the
  harness and the workflow shapes behave as designed: the single agent misses facts that fall
  outside its context budget, and the reviewer costs about twice the tokens of a merge without
  changing the pass rate here. They say nothing about any real model.
- The corpus is synthetic and small. Thirty cases per split give wide intervals on purpose.
- The supported-claim check is lexical. It catches invented claims, not subtle misreadings.
- `agentfoundry evaluate` is the older 8-case v1 harness, kept because the beta's tests and
  README referred to it.
