---
name: fixture-recording
description: |
  Add or fix recorded tool replies in pulse-agent replay fixtures (sre_agent/evals/fixtures/*.json).
  Use when a live eval shows unrecorded_tool_calls, when a fixture regressed because a tool answered
  "unavailable", or when the user asks to fill fixture gaps.
---

# Recording replay fixture replies

A replay fixture is a prompt, a reply per tool (`recorded_responses`, or per turn in `turns[]`), and the `expected` checks. A tool with no reply answers "unavailable", and the agent is graded on a scenario with a hole in it. Fill holes so the agent is graded on its reasoning. Never fill them in a way that changes the right answer.

## Find the gaps

From a live run's `live_judge.json`, collect `unrecorded_tool_calls` per fixture across several runs. Haiku picks different tools each run, so one run shows only part of the gap. Note which turn each call happened in (`turn_tool_attempts`).

Leave write tools unrecorded unless the fixture already records the equivalent older tool. In that case, mirror its reply (`scale_deployment` → `scale_workload`, and the same for restart and rollback).

## Write each reply

- **Copy** from what the fixture already says where possible: `describe_resource` ← `describe_node`/`describe_deployment`, `list_resources` ← `list_pods`/`list_nodes`, `list_saved_views` ← `list_views`.
- **Derive** otherwise, consistent with the scenario: restart rankings from the fixture's own `list_pods`, an empty endpoint slice for a service whose selector matches no pods, a `FailedScheduling` event giving the cause the fixture already states.
- **Empty result** ("No changes recorded in production in the last 24h", "No firing alerts") only where the scenario has nothing, and never where it would contradict another reply.
- **Multi-turn:** record the reply only in the turns live runs call it in, with the state as of that turn. Pods before a rollback are still crashing.
- **Argument cases:** for `{"recording_kind": "argument_cases"}` tools, add a case with the exact input the agent sends.
- Read every new reply against the prompt and the expected answer. If a reply makes a different answer correct, or would let the agent skip the diagnosis, remove it.

## Adding a whole fixture

- Write its `reference_answer`: the facts a correct reply must establish. The judge grades against it, so have the maintainer check it.
- Add its name to `sre_agent/evals/acceptance_manifest.json`. The live gate refuses to run when the manifest and the fixture folder differ; `tests/test_mandatory_acceptance.py` catches this offline.
- Add a `false` entry to `sre_agent/evals/baselines/replay.json`, so it enters non-gating until it has a pass history.
- For a Kubernetes scenario, prefer a `cluster` section over per-tool replies (TESTING.md, "Simulated-cluster fixtures"). Every Kubernetes read then answers with any arguments, so there are no gaps to fill. Keep `recorded_responses` for non-Kubernetes tools. Check `sim.unserved` in the dry run: each entry is a request the cluster could not answer.

## Keep the files clean

Fixtures differ in indentation and in whether non-ASCII is escaped. Insert lines next to existing keys, or re-dump with each file's own indent and `ensure_ascii` setting. Never reformat a whole file: a diff should show only the added replies.

## Check before pushing

```bash
python -m sre_agent.evals.replay_cli --all --dry-run          # every fixture must pass
python -m pytest tests/ -q -k "replay or eval or fixture or equivalent or multi_turn"
```

The dry-run mock calls every recorded tool in every turn. A fixture with a tight `max_tool_calls` can fail just because many replies were added to every turn; record them only in the turns they're used.

## Then measure

Open the PR with the `run-live-evals` label. Report per fixture: before and after, unanswered calls, pass/fail and judge score.

A newly answered read can make Haiku keep reading, past a call cap set while that read answered "unavailable" (on 2026-12-01, `release_security_summary` went 7 calls against a cap of 6, judge 73–92). If that happens, leave that fixture as it was and ask the maintainer about the cap. Changing a cap or an expected tool is a gate change.
