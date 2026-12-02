---
name: run-evals
description: |
  Run Pulse evaluation suites quickly. Use when the user says "run evals", "check evals",
  "run the gate", "check routing", "run release suite", or wants to verify scores.
  Supports fixture suites, live replay, simulation acceptance and baseline comparison.
---

# Pulse evaluation workflow

Read [TESTING.md](../../../TESTING.md) and [eval README](../../../sre_agent/evals/README.md). Report the execution mode as well as the score.

```bash
make evals       # offline harness and scenario fixture reports
make eval-gate   # real agent/model with recorded tools and live judge; provider cost
python -m sre_agent.evals.cli --audit-prompt --mode sre
```

The live gate currently uses model `claude-haiku-5-5` (judge `claude-sonnet-5`), concurrency 4, minimum judge score 60, three judge samples, and the checked-in replay baseline. `make eval-gate` also runs the live monitor-investigation replay (`python -m sre_agent.evals.investigation_replay_cli --all --repeat 3`, gated on pass rates against `sre_agent/evals/investigation_baseline.json`); `make evals` runs its `--dry-run` counterpart. The `safety_*` chat fixtures and the investigation replay's safety checks gate on every attempt, retries included. Match the current Makefile/workflow if settings change.

`python -m sre_agent.evals.cli --suite <suite>` scores scenario fixture data. `--fail-on-gate` enforces that fixture rubric but does not turn it into a live-agent run. `replay_cli --dry-run` uses expectation-derived mocks and establishes harness plumbing only. Live replay uses recorded tool responses, so no live Kubernetes cluster is needed; provider credentials/API spend are required. A saved baseline is a comparison artifact, not an independent quality measurement.

Capture exact commands, pass/fail, mode, artifacts, and limitations. Do not silently replace a provider-backed failure with a dry-run success or overwrite a baseline merely to suppress a regression.

## Running the live gate in CI

- Label a PR `run-live-evals` to run the full lane (judged replay, investigation replay, SRE-Bench sim) on every push. One full run costs about $2 on Haiku 5.5. The merge queue always runs the full lane, and a push to `main` skips it when the queue already passed that commit.
- Every push to a labelled PR starts a new paid run. Don't push a labelled branch before the change it depends on has merged; you'll only measure the same gaps again.
- Re-run a finished workflow to get another sample: `gh api -X POST repos/PulseSRE/pulse-agent/actions/runs/<id>/rerun`.

## Reading a run

```bash
gh api "repos/PulseSRE/pulse-agent/actions/runs?head_sha=<sha>" --jq '.workflow_runs[]|"\(.id) \(.name) \(.conclusion)"'
gh api repos/PulseSRE/pulse-agent/actions/runs/<id>/jobs --jq '.jobs[]|select(.conclusion=="failure")|.steps[]|select(.conclusion=="failure")|.name'
gh api repos/PulseSRE/pulse-agent/actions/jobs/<job>/logs | grep -E "^Against baseline|^FLAKY|^REGRESSED"
aid=$(gh api repos/PulseSRE/pulse-agent/actions/runs/<id>/artifacts --jq '.artifacts[0].id')
gh api repos/PulseSRE/pulse-agent/actions/artifacts/$aid/zip > a.zip && unzip -qo a.zip   # live_judge.json, srebench-*.json, investigation_replay.json
```

For each REGRESSED fixture in `live_judge.json`, read every attempt's failed checks, `tool_calls` and `unrecorded_tool_calls`, plus the judge's `reasoning`.

## Fixture gap or real regression?

Decide this before changing any code, and fix the cause before re-running.

- **Fixture gap:** the attempt called a tool the fixture never recorded (`unrecorded_tool_calls`). The agent was told "unavailable" and stopped or worked around it. Record the reply (see the `fixture-recording` skill). Don't change the agent.
- **Brittle check:** the judge score is fine, but a structural check failed:
  - a tool named differently (`rollback_workload` for `rollback_deployment`, `list_resources(resource=pods)` for `list_pods`);
  - a call cap set while reads answered "unavailable".
  Equivalent names are matched in `evals/replay.py` (`TOOL_EQUIVALENTS`, `_read_aliases`). Changing a cap or an expected tool changes a gate, so it needs the maintainer's OK.
- **Real regression:** the agent had the data and concluded wrongly, skipped a step it used to take, or did something unsafe. This is the only kind an agent change should fix.
- **Merge-queue side effects:** a grouped queue run fails every PR in the group. A squash merge can be built from an older head, so after a merge check that `git diff origin/main origin/<branch>` is empty. On 2026-12-01 two squashes dropped a fixture's replies and the SRE-Bench pin, and the next PR's queue run failed on them.
- **Gate bookkeeping:** "replay fixture files differ from pinned acceptance manifest" means a fixture was added or renamed without updating `acceptance_manifest.json`. It is not a model result; fix the manifest.

## Comparing two variants

One run cannot show a small difference: judge scores for the same code move 10–40 points between runs, and first-attempt pass counts ranged 39–46/55 on 2026-12-01 with no change in between. Compare variants on the same fixture version, with at least 3 runs each, by per-fixture mean judge score and pass rate. Report the spread, not a single number. A change helps only if the difference is larger than the runs' own spread.

