# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Pulse Agent is the Python backend for Pulse SRE. The packaged version is defined in `pyproject.toml` (read it there; this file does not repeat it), Protocol v2, Python 3.11+. Read [current architecture](docs/ARCHITECTURE.md), [testing](TESTING.md), [security](SECURITY.md), and [release process](RELEASE.md). Dynamic tool/scanner/test counts and previous gate scores must be remeasured, not copied as health guarantees. PostgreSQL migrations currently end at 046. Deployment is owned by pulse-operator, not a local Helm chart.

Tests reset the public schema: use only a disposable `PULSE_AGENT_TEST_DATABASE_URL`. The user's kubeconfig, development database, and running cluster are not test fixtures.

## Design Principles (see [`DESIGN_PRINCIPLES.md`](DESIGN_PRINCIPLES.md))

All features and UI decisions must follow these principles:
1. Conversational-first, visual-second, code-third
2. Intent -> Visibility -> Trust -> Action
3. Zero training curve; interface teaches itself
4. Delight: proactive, plain-English, confidence scores everywhere
5. Human-in-the-loop by default for anything that matters
6. Radical transparency & explainability
7. Proactive intelligence without alert fatigue
8. Minimal cognitive load & single pane of glass
9. Forgiving & resilient by design
10. Personalized & adaptive over time

## Commands

```bash
# Install
pip install -e .

# Run CLI
python -m sre_agent.main              # SRE agent
python -m sre_agent.main security     # Security scanner

# Run API server
pulse-agent-api                       # FastAPI on port 8080

# Tests
python3 -m pytest tests/ -v           # all tests (~tests)
python3 -m pytest tests/test_k8s_tools.py -v  # single file
make verify                           # lint + type-check + test
make test-everything                  # additional fixture suites; not the live replay gate
make chaos-test                       # chaos engineering (5 scenarios, needs cluster)

# Eval commands
python -m sre_agent.evals.cli --suite release --fail-on-gate   # fixture report; live gate is make eval-gate
python -m sre_agent.evals.cli --suite core --save-baseline     # save eval baseline
python -m sre_agent.evals.cli --suite core --compare-baseline  # compare vs saved baseline
python -m sre_agent.evals.cli --audit-prompt --mode sre        # prompt token cost breakdown
python -m sre_agent.evals.learning_sim                         # learning curve on scripted incidents (needs disposable PULSE_AGENT_TEST_DATABASE_URL)
python -m sre_agent.evals.investigation_replay_cli --all --dry-run  # monitor investigation lane, scripted model; live: drop --dry-run (gated in CI)
python -m sre_agent.evals.ablation --suite release --mode sre  # (future) ablation test

# Release
make release VERSION=X.Y.Z            # agent-only version/badge commit + tag; see RELEASE.md
# then: git push && git push --tags   # triggers build-push.yml

# Deploy through pulse-operator; see its README and OpenShiftPulse CRD.
```

## Architecture

### Entry Points
- `sre_agent/main.py` — Interactive CLI with Rich UI
- `sre_agent/serve.py` → `sre_agent/api/` — FastAPI WebSocket server

### Agent Loop
- `agent.py` — shared `run_agent_streaming()` async loop used by both SRE and Security agents
- Uses `AsyncAnthropic`/`AsyncAnthropicVertex` — LLM streaming runs natively on the event loop (`async with`/`async for`), no `asyncio.to_thread` dispatch
- `create_async_client()` for async callers, `create_client()` retained for sync callers (skill_router, tool_predictor, inbox)
- Tool execution: stays sync in `ThreadPoolExecutor` via `loop.run_in_executor()` (K8s client is sync)
- All 7 callbacks routed through `EventBus` (`event_bus.py`). Existing callers pass individual callbacks via `EventBus.from_callbacks()`. New callers implement `AgentEventHandler` protocol.
- Circuit breaker: `CircuitBreaker` class with CLOSED→OPEN→HALF_OPEN states, `threading.Lock` for thread safety across `ThreadPoolExecutor`
- Confirmation: `confirm_request` → `confirm_response` with JIT nonce for replay prevention

### WebSocket API (Protocol v2)
- `/ws/agent` — Auto-routing orchestrated agent (ORCA classifies intent per message, routes to appropriate skill)
- `/ws/monitor` — Autonomous cluster monitoring (push-based findings, investigations, actions)
- Auth: `PULSE_AGENT_WS_TOKEN` via query param, constant-time comparison

### Monitor System (`monitor/` package)
- `MonitorSession` (session.py) — periodic cluster scanning (default 60s interval)
- Scanner protocol: `ScannerMeta` dataclass + `Scanner` protocol in `scanner_protocol.py`. `FunctionScanner` wraps existing functions. `cluster_monitor._run_scan_locked()` iterates `get_all_scanner_instances()` with `shared_resources` dict for pod-sharing. Adding a scanner = adding a class, no changes to cluster_monitor.
- Scanner inventory (inspect `get_all_scanner_instances()` for current count; 34 since `cloud_credentials` and `control_plane_capacity`): 18 reactive (crashlooping pods, pending pods, failed deployments, image pull errors, DaemonSet gaps, baseline anomaly, storage, routes & DNS, node pressure, degraded operators, cloud credentials, maintenance blockers, expiring certs, security posture, firing alerts, SLO burn rate, OOM-killed pods, HPA saturation) + 5 liveness (stuck deletions, admission webhooks, hot reconcile loops, control plane stalls, Pulse self-check `degraded`) + 5 audit (config changes, RBAC, deployments, warning events, auth) + 6 predictive trend (memory pressure, disk pressure, HPA exhaustion, error rate acceleration using Prometheus `predict_linear()`, control-plane capacity, plus `trend_degraded` health)
- Control-plane capacity (`monitor/control_plane_capacity.py`, scanner `control_plane_capacity`, category `control_plane`): master memory in use / allocatable (warn ≥80%, critical ≥90%, or a 24h `predict_linear` forecast reaching 90% as a `trend` posture finding), etcd WAL fsync p99 (>10ms / >50ms) and backend commit p99 (>25ms) per etcd's disk guidance, leader changes in the last hour, and DB size vs backend quota (≥70% / ≥95%, defrag advice when `etcd_mvcc_db_total_size_in_use_in_bytes` shows mostly free pages). The early band only: commit latency and leader churn past `control_plane`'s stall lines are left to that scanner. Firing etcd/control-plane-memory alerts are noted in the summary, not raised again. A failed query or masters with no memory/etcd series is a scanner failure; no control-plane nodes (hosted control plane) reports nothing. Master-memory findings run `control-plane-pressure-v1`; findings on an `Etcd` resource (this scanner's and the stall scanner's) get no plan template and investigate freeform (`alert_plans.plan_category_for`). No auto-fix: never `auto_fixable`, and `control_plane` has no handler or fast-path strategy
- Investigations (`investigation_pipeline.py`): one pipeline, two diagnosis strategies. `diagnose()` runs a plan template when the finding's category has one, else one read-only agent run; both return an `InvestigationOutcome`. `investigate()` runs it under one timeout (a plan gets at least the sum of its phase timeouts) and turns a timeout or exception into a failed outcome; `complete_investigation()` saves and broadcasts the report, attaches it to the inbox, publishes to the context bus, stores confident outcomes in memory (≥0.7, with the tools actually used), runs the optional security follow-up (one per 10 minutes) and holds a learning candidate (≥0.75 and a named cause). `investigation_runner.py` only decides eligibility, budget, cooldown and concurrency; an investigation counts against the daily budget when it starts. Plans run beside the scan, freeform runs inside it. Agent handoffs (`handoff_processor`) and inbox triage (`inbox._phase_b_investigate`, `monitor=None`, no broadcast, the item updated by the inbox itself) use the same `investigate()`; so do requested runs (`inbox_investigation`, `POST /inbox/{id}/investigate`), which run the monitor's plan template (`plan_executor.template_for`) for an item the monitor raised or one with a valid `metadata.category_hint` (`PLAN_CATEGORY_HINTS`), else freeform
- Finding identity: `_finding_key` masks measurements in titles and strips generated pod suffixes; only the owning scanner resolves a finding; a skipped or failed scanner resolves nothing
- Scanner health (`scanner_health.py`): `safe()` reports API errors inside a scan, `optional_access()` for permitted-to-fail sub-checks, `explain_failure()` gives `remedy`/`unwatched`; blind scanners become `degraded` findings
- `monitor/baselines.py` (7-day per-workload p50/p95, 6h refresh), `monitor/change_correlation.py` (rollouts, ConfigMap edits, Argo, ClusterVersion → `episodes.changes_around`), `monitor/blind_spot_scanners.py` (storage, ingress, webhooks, maintenance)
- Auto-fix at trust level 3+: deletes crashlooping pods, rolling-restarts degraded deployments (not when their pods fail to pull, start or schedule), retries an image pull only for a transient registry error (a bad tag or missing credentials goes to a person); below `PULSE_AGENT_AUTOFIX_MIN_CONFIDENCE` it proposes instead
- Per-target fix breaker (`monitor/fix_breaker.py`): after `PULSE_AGENT_FIX_BREAKER_MAX_ATTEMPTS` fix attempts (completed or failed) on the same correlation key within the window, auto-fix stops for that target and raises one inbox task (`fix-breaker:<key>`, created by `system:fix-breaker`) with the attempt history; tripped while that task is open; fails closed. Independent of `fix_learning`
- Fix escalation (`monitor/fix_escalation.py`): the same task is raised sooner, by verification, when one applied fix did not hold (`still_failing`, or `verified_then_recurred` inside the recurrence window), so the breaker stops auto-fix after one failed fix. It says in plain English what was tried and how often (actions table), why restarting cannot fix it by cause (`image_pull` with the image and pull error, registry auth, `crashloop` with container, exit code and the last error line of the previous run with credentials masked, `config_missing` with the missing Secret/ConfigMap, `oom` with limit vs 24h Prometheus peak, else `unknown`), the likely owner with where each value was read (`owner`/`team` labels or annotations on the workload or namespace, `app.kubernetes.io/managed-by`, Argo CD app and repo via `gitops_owner` + `get_argo_app_source`, `openshift.io/requester`; "unknown owner" otherwise), and the next step (image/pull secret, code or config, `patch_workload_container` via chat, a git change when GitOps-managed). Read-only. `resolve_held` resolves it once the condition has been gone from `_last_findings` for the recurrence window; a return inside the window restarts the clock. The scan runs `process_verifications` before `auto_fix`
- Confidence scores on all findings, investigations, and action proposals
- `resolution` events emitted when findings resolve (auto-fix or self-healed)
- Reasoning chains: investigation prompt requests evidence + alternatives_considered
- Noise learning: tracks transient findings, assigns `noiseScore` to suppress flaky alerts. Counts persist in `monitor_noise` (`monitor/noise_store.py`, migration 040) so a restart does not reset them; noise-suppressed findings are kept out of episode correlation
- Restart: the first scan of a process does not re-page a critical finding whose inbox item is still open (`_announced_before`). Above `_MAX_FINDINGS`, only findings not reported this cycle are evicted
- Episodes: a symptom must start within `_ONSET_SPREAD_SECONDS` of the cause (also for findings without their own onset), and a cause in an application namespace only explains symptoms in that namespace (cluster-scoped and `openshift-*`/`kube-*` causes reach everywhere). An episode closes only when no standing finding still has its correlation key. `webhooks`/`storage` are platform-layer causes; `maintenance`/`anomaly` are signals
- `findings_snapshot` event for stale finding cleanup
- Morning briefing: `GET /briefing` reports the running monitor's standing findings and the scanners that failed its last scan (`unwatchedScanners`); "All quiet" only when nothing is open and nothing is failing. Before the first scan it runs a few fast scanners itself and reports their failures
- Simulation preview: `POST /monitor/simulate` returns a static guide to a tool's impact, risk, duration and reversibility (`basis: "static"`; not a cluster-specific forecast)
- WebSocket `feedback` message type for UI-driven memory learning (thumbs up/down)
- Feedback scores the most recent turn of the session it was given in (memory turn state is per session); approving a write is not treated as feedback
- Fix history persisted to the database (`PULSE_AGENT_DATABASE_URL`)
- `_sanitize_for_prompt()` on all cluster data in investigation prompts with `--- BEGIN/END CLUSTER DATA ---` delimiters

### Orchestrator (`orchestrator.py`)
- `classify_intent()` — keyword-based SRE/Security/Both classification
- `fix_typos()` — corrects ~130 common K8s/SRE misspellings before classification
- `build_orchestrated_config()` — returns system_prompt, tool_defs, tool_map, write_tools for the classified mode
- Used by `/ws/agent` endpoint for auto-routing
- Skill routing: ALL trigger patterns in `skill.md` YAML (`trigger_patterns` + `route_priority`), zero hardcoded patterns in `skill_router.py`. `reset_hard_pre_route()` on skill reload. OOM pattern uses `\boom` (start boundary) to avoid matching "headroom".

### Tools
- `k8s_tools/` — 16-module package with ~69 K8s tools (incl. read-only `get_cluster_updates` → `upgrade_graph`, `get_rollout_history` → `rollout_history` and `explain_cloud_credentials`) (`@beta_tool` decorated). Write tools in `WRITE_TOOLS` set require confirmation. Submodules: validators, pods, nodes, deployments, workloads, workload_writes, monitoring, diagnostics, generic, advanced, audit, live_table, finalizers, olm (`list_pending_installplans` read, `approve_installplan` write with an `installplan_approve` confirm preview, user token, resourceVersion precondition), config_consumers (`find_config_consumers` read, a port of pulse-ui's "Used by" engine; `restart_consumers` write with a `restart_consumers` confirm preview, caller's token only, dry run first).
- `k8s_tools/workload_writes.py` — 4 write tools on Deployment/StatefulSet/DaemonSet with a `workload_change` confirm preview (dry-run field diff, impact, undo, GitOps owner): `patch_workload_container` (one container's requests/limits and readiness/liveness/startup probe timings or handler, plus template `imagePullSecrets`; JSON Patch with resourceVersion and container-name `test` ops, the same patch as pulse-ui `engine/podFixes.ts`), `scale_workload` (Deployment/StatefulSet; DaemonSet refused), `restart_workload`, `rollback_workload` (ReplicaSets, or ControllerRevisions for StatefulSet/DaemonSet, as the UI's Rollout History). Dry run before every write, refused when it fails; refused without the caller's token; Argo auto-sync namespaces refused like `apply_yaml`; Secrets checked for existence by metadata-only GET. The Deployment-only `scale_deployment`/`restart_deployment`/`rollback_deployment` are unchanged
- `security_tools.py` — 9 security scanning tools (read-only)
- `fleet_tools.py` — 7 multi-cluster tools (user token for managed clusters; Secret values never returned)
- `gitops_tools.py` — 6 ArgoCD tools
- `predict_tools.py` — 3 predictive analytics tools
- `timeline_tools.py` — 1 incident correlation tool
- `git_tools.py` — 2 tools (`propose_git_change`, `get_argo_app_source`)
- `silence_tools.py` — 4 Alertmanager silence tools: `create_silence`/`expire_silence` (write, confirm preview from `silences.py` via `confirm_preview.py`) and `propose_silence`/`list_silences` (read). Client in `alertmanager.py` (caller's token, `PULSE_AGENT_ALERTMANAGER_URL`)
- `rbac_tools.py` — 3 read-only RBAC tools in the `security` category (also in `operations`, so the `sre` skill reaches them): `who_can` (OpenShift (Local)ResourceAccessReview plus the binding → role chain, a port of pulse-ui's WhoCanPanel), `effective_permissions` (SelfSubjectRulesReview impersonating the subject, alone and per group, as the UI's subject page), `get_rbac_changes` (the `/rbac/changes` history and Pulse write ledger, filtered by the caller's access). All need the caller's forwarded token; the agent SA has no access-review or impersonate grant
- `rbac_writes.py` — 2 confirm-gated access writes in the `operations` category (so the `sre` skill reaches them; `security` cannot write): `grant_access` (one RoleBinding or ClusterRoleBinding, duplicate refused) and `revoke_access` (one subject out of one binding via a JSON Patch with `test` ops; the binding is deleted only when it was the only subject). Caller's token only, dry run first, `access_change` confirm preview (binding YAML diff, role rules, new permissions, HIGH-risk reasons), Pulse write ledger entry with the produced resourceVersion. The subject must appear in the person's own words (`action_policy.access_change_not_requested`). System bindings and Pulse's own service accounts are refused
- `form_tools.py` — `prepare_deploy_form` (read-only, `workloads`): validates a deploy asked of chat and returns a `form_prefill` component; the UI opens Deploy an app with those values for the person to review, dry-run and submit. Env values that look like credentials are refused with a pointer to a Secret reference
- `handoff_tools.py` — 2 agent-to-agent handoff tools (`request_security_scan`, `request_sre_investigation`)
- `tool_registry.py` — central registry with `TOOL_CATEGORIES` and `WRITE_TOOL_NAMES`. `@beta_tool(category="views", is_write=True)` for auto-registration with metadata. Plain `@beta_tool` unchanged.
- `tool_discovery.py` — `discover_tools()` imports all tool modules, populates `TOOL_REGISTRY`. Called in `app.py` lifespan.

### Tool Pattern
```python
@beta_tool
def tool_name(param: str, namespace: str = "") -> str:
    """One-line description used by Claude to decide when to call it."""
    err = _validate_k8s_namespace(namespace)
    if err:
        return err
    result = safe(lambda: get_core_client().list_namespaced_pod(namespace))
    if isinstance(result, str):
        return result  # Error from safe()
    # Format and return
```

Rules: validate inputs with `_validate_k8s_name()`/`_validate_k8s_namespace()`, wrap K8s calls in `safe()`, write tools must be in `WRITE_TOOLS` set, never return secret values.

### Configuration (`config.py`)
- `PulseAgentSettings(BaseSettings)` — Pydantic v2 Settings with `PULSE_AGENT_` env prefix
- Frozen sub-models: `AgentConfig`, `DatabaseConfig`, `MonitorConfig`, `RoutingConfig`, `ServerConfig`, `PrometheusConfig`, `TemporalConfig`, `SlackConfig` (credentials are `SecretStr`)
- Access: `get_settings().monitor.scan_interval` (nested). Flat env vars (`PULSE_AGENT_MODEL`) synced to nested via `model_post_init`
- `.env` file support, type validation at startup. All config via settings instance, not raw `os.environ`

### Harness (`harness.py`)
- Prompt caching: `cache_control: ephemeral` on system prompt
- Cluster context injection: pre-fetches node count, namespaces, OCP version
- Component hints for selected tools (tool selection moved to skill_loader)

### Logging
- structlog wraps stdlib (`logging_config.py`). Both `logging.getLogger()` and `get_logger()` from `sre_agent/log.py` emit structured JSON.
- `CorrelationMiddleware` in `api/app.py` injects `request_id` into all log entries via `contextvars`.
- Log format/level configured via `PULSE_AGENT_LOG_FORMAT` / `PULSE_AGENT_LOG_LEVEL` (Pydantic settings, not raw `os.environ`).

### Security
- Non-root container (UID 1001) on UBI9
- RBAC: read-only by default, write ops opt-in via `rbac.allowWriteOperations`
- Confirmation gate enforced in code (not just prompt)
- Prompt injection defense in system prompt
- Credential values in tool results (URL passwords, bearer tokens, `password=`/`token:`-style pairs) are masked in code before the model reads them (`credential_redaction.py`, applied in the agent loop)
- Input validation: replicas 0-100, log lines 1-1000, grace period 1-300s
- Token forwarding: user OAuth token from `X-Forwarded-Access-Token` forwarded to K8s API calls for per-user RBAC enforcement. Monitor scans use SA. Toggle: `PULSE_AGENT_TOKEN_FORWARDING`

### MCP Server
- OpenShift MCP server (github.com/openshift/openshift-mcp-server) deployed as sidecar pod
- Image: `quay.io/amobrem/pulse-agent:mcp-server-vX.Y.Z`, one per agent release, built from upstream openshift-mcp-server at the commit pinned in `build-push.yml` (`MCP_SERVER_REF`); see RELEASE.md "MCP server image". The mutable `mcp-server` tag is kept only for operators up to v0.12.0
- SSE transport, auto-discovery, 3-tier rendering
- 11 toolsets: core, config, helm, observability, openshift, ossm, netedge, tekton, kiali, kubevirt, kcp
- Read-only: only MCP reads are registered (`mcp_tool_policy.py`; 83 of the 118 tools in the pinned sidecar build, 53 of 75 under the operator's default toolsets). The 35 that write or execute (`helm_install`/`helm_uninstall`, `resources_create_or_update`/`resources_delete`/`resources_scale`, `pods_exec`/`pods_run`/`pods_delete`, `nodes_debug_exec`, netedge `exec_dns_in_pod` and router inspection, OVN/OVS, CNI diagnostics, KubeVirt/Tekton/Istio writes) run as the MCP service account and are withheld; changes go through native confirm-gated tools. `GET /admin/mcp` lists them per connection as `withheld_tools`. When `MCP_SERVER_REF` moves, regenerate `tests/fixtures/mcp_sidecar_tools.json` with `scripts/mcp_tool_inventory.py` and classify new tools
- Health probes (readiness + liveness on `/healthz`)
- Toggle toolsets from the Toolbox UI
- CI (`build-push.yml`) builds the MCP image on release tags, or alone via a manual run with `mcp_only`

### Deployment
Deployment is owned by the [Pulse Operator](https://github.com/PulseSRE/pulse-operator), installed via OLM. The agent version it runs is `spec.agent.image` on the `OpenShiftPulse` CR. `oc patch openshiftpulse pulse -n openshiftpulse --type=merge -p '{"spec":{"agent":{"image":"..."}}}'` rolls a new version; patching the Deployment directly is reverted by the operator.

### Frontend CSS Gotchas
- **Scrollbar styling**: Uses ONLY `::-webkit-scrollbar` pseudo-elements (in `index.css`). Do NOT add `scrollbar-color` or `scrollbar-width` — Chrome 121+ ignores `::-webkit-scrollbar` when standard scrollbar properties are set (even via inheritance).
- **`.openshiftpulse` class**: Must be on the Shell root div (`Shell.tsx`). All global CSS rules are scoped to this class.

### Key Files
- `config.py` — Pydantic v2 Settings (`PulseAgentSettings` with `PULSE_AGENT_` prefix)
- `errors.py` — `ToolError` classification (7 categories + suggestions)
- `error_tracker.py` — thread-safe ring buffer for error aggregation
- `runbooks.py` — 13 built-in SRE runbooks injected into system prompt
- `memory/` — self-improving agent (PostgreSQL, pattern detection, learned runbooks)
- `memory/environment.py` — memory about *this* cluster, kept separate from memory about Kubernetes. `EnvironmentFact` (stated/established, changes rarely: ownership, retention, GitOps topology) and `WorkloadBaseline` (measured, recomputed on a window) so an observation can be reported as "3x this workload's normal" rather than a raw number. Tools: `remember_environment_fact`, `get_environment_facts`, `compare_to_baseline`, `search_conversations` (cross-session search over `chat_messages`, scoped to one owner). Migration 032
- `view_tools.py` — `namespace_summary` + `create_dashboard` (accepts view_type, trigger_source, finding_id, visibility for agent view lifecycle) + `get_topology_graph` tools for generative views. Topology supports 5 perspectives (Physical, Logical, Network, Multi-Tenant, Helm) via `kinds`, `relationships`, `layout_hint`, `include_metrics`, `group_by` params
- `view_mutations.py` — dispatches to `mutations/` package (13 typed `ViewMutation` classes with validate/apply). `MUTATION_REGISTRY` with lazy registration. Tool signature unchanged.
- `view_executor.py` — executes viewPlan widget specs at claim time (tool-backed + props-only, timeout, staleness, security gate)
- `dependency_graph.py` — live K8s resource dependency graph (17 types, 10 relationships), `_fetch_metrics()` with 30s TTL cache for metrics-server enrichment
- `quality_engine.py` — unified dashboard validation + quality scoring (includes `critique_view` moved from view_critic.py). `normalize_component_spec()` fixes field aliases, `normalize_layout()` recurses into containers, `validate_layout_kinds()` checks kind validity
- `db.py` — Database class (PostgreSQL pool, `?`→`%s` translation) + thin wrappers delegating to repositories
- `repositories/` — domain-specific DB access: `ViewRepository` (27 methods), `InboxRepository` (24 methods), `MonitorRepository` (17 methods), `ToolUsageRepository`, `IntelligenceRepository`, `PromptLogRepository`, `ChatHistoryRepository`, `SelectorLearningRepository`. All extend `BaseRepository` with lazy `self.db` property.
- `async_db.py` — `AsyncDatabase` with asyncpg pool (`$1` placeholders), transaction context manager (`async with db.transaction() as conn`), connection-scoped helpers (`execute_in_tx`, `fetchone_in_tx`, `fetchall_in_tx`). Used by tool_usage (fire-and-forget recording), monitor repo (8 async methods), inbox/views REST endpoints. JSONB operators preserved by regex.
- `k8s_client.py` — lazy-initialized K8s client with `safe()` wrapper
- `context_bus.py` — shared context bus for cross-agent communication
- `orchestrator.py` — intent classification + typo correction + agent routing for `/ws/agent`
- `tool_usage.py` — tool invocation audit log (PostgreSQL, fire-and-forget recording, query/stats)
- `tool_predictor.py` — adaptive tool selection engine (TF-IDF prediction, LLM fallback, co-occurrence expansion, real-time learning). Whatever it predicts, read tools whose names share a specific word with the request are added (`_tools_named_by`, at most 6, generic words and writes excluded), so "Audit RBAC" always gets `scan_rbac_risks`
- `decorators.py` — typed `beta_tool` wrapper with optional `category`/`is_write` kwargs for auto-registration
- `event_bus.py` — `EventBus` with `from_callbacks()` factory, replaces 7 individual callback params in agent loop
- `evidence.py` — structured evidence and confidence derived from it (`derive_confidence`; the model's own figure is only a ceiling). `CallLedger` records each tool call as it finishes (from `on_tool_result`); monitor investigations and plan phases run with `label_tool_calls=True`, so results start `[call c3: tool]` and evidence cites the call. `ground_evidence` sources an item only if its cited call returned data (uncited items fall back to name matching against tools that did); anything else counts as unsourced, with the claim kept in `unverified_source`
- `loop_budget.py` — inner-loop bounds and honesty about them. `LoopBudget` tracks iterations, input tokens and wall-clock; warns the model to conclude at 80% of a limit while a turn remains to do it in; and appends a cutoff notice to the *returned text* when a limit ends the turn, so a truncated investigation cannot be mistaken for a complete one. `compact_tool_results()` shrinks tool results older than 6 turns, leaving a note saying how much was dropped rather than shrinking context silently
- `async_k8s.py` — async K8s client wrappers using `kubernetes_asyncio` (scaffolding, no production consumer yet)
- `tool_chains.py` — tool chain discovery and next-tool hints (bigram analysis, system prompt injection)
- `promql_recipes.py` — 83 production-tested PromQL recipes + learned queries DB (sources: OpenShift console, cluster-monitoring-operator, kube-state-metrics, node_exporter, ACM)
- `layout_engine.py` — semantic auto-layout engine (role-based row packing, replaces fixed templates)
- `intelligence.py` — analytics feedback loop (query reliability, dashboard patterns, error hotspots → system prompt); supports `PULSE_PROMPT_EXCLUDE_SECTIONS` env var for ablation testing
- `evals/compare.py` — A/B comparison of eval suite results (baseline vs current, regression detection)
- `evals/ablation.py` — prompt section ablation framework (tests impact of removing prompt sections on scores)
- `evals/history.py` — eval history DB (eval_runs table, trend queries, migration 006)
- `skill_loader.py` — skill package loader, tool selection, MCP inclusion (consolidates harness tool selection); ALWAYS_INCLUDE trimmed to 5 (adaptive) plus `skill_search`/`skill_load`, self-describe tools conditional. `_rank_by_relevance()` orders candidates by query relevance before the MAX_TOOL_BUDGET cut, so tools named in the query survive truncation
- `skill_tools.py` — progressive skill disclosure: `skill_search` (tier 0, names + descriptions), `skill_load` (tier 1, one skill's procedure), `skill_load(name, reference=...)` (tier 2, a document from the skill's `references/` directory). Lets the agent reach expertise mid-investigation instead of being fixed to whatever routing chose from the first sentence
- `skill_router.py` — query routing, pre-route handoff, exclusive skill enforcement, bidirectional conflict checking, multi-skill secondary selection
- `tool_categories.py` — tool category definitions extracted from skill_loader.py
- `mcp_client.py` — MCP server connections (SSE transport), tool/prompt discovery, registration (reads only)
- `mcp_tool_policy.py` — which MCP tools may be offered: `MCP_READ_TOOLS`, `MCP_WITHHELD_TOOLS` (writes and exec, with the reason), fail-closed for unknown tools
- `self_tools.py` — 12 self-description + 4 skill management + 3 K8s API introspection tools
- `observability.py` — Prometheus metrics registry (tokens, cost, investigations, scanners, autofix); `/metrics` endpoint mounted in `app.py`
- `prompt_log.py` — prompt logging (hash, sections, tokens, version tracking) for observability and debugging
- `component_registry.py` — 28 component kinds registered (incl. `upgrade_graph`, `rollout_history`, `form_prefill`) (metrics, data, visualization, status, detail, layout, action); data-driven prompt hints
- `slo_registry.py` — SLO definition CRUD, live Prometheus burn-rate queries, persistence to `slo_definitions` table. Budget consumed = (1 − SLI over the window) / (1 − target); burn rate from the last hour's SLI (critical ≥14.4x, warning ≥6x, per the SRE workbook). Targets ≥1 are percentages. Only real good-ratio SLIs are queried (availability; latency/error_rate for the API server); other types report no data rather than a permanent critical
- `inbox.py` — Ops Inbox CRUD, lifecycle transitions, priority scoring, dedup, snooze, monitor bridge, generator cycle, `create_inbox_task` agent tool. `needs_attention` in `/inbox/stats` is computed from the same rows as the `__needs_attention__` list (`NEEDS_ATTENTION_CLAUSE`, minus episode symptoms and findings whose "Auto-fix stopped" item is open), with `critical`/`warning`/`low`/`unique_issues`/`collapsed_into_episodes`/`collapsed_into_escalations` of those items; every UI count reads it. `reset_inbox` archives every open status, claimed and in-progress included; `reset_preview` (`GET /inbox/reset/preview`) counts the same rows for the confirmation A resolved finding resolves every open item for its id or correlation key; the restart reconcile runs on the first scan every enabled scanner reported
- `inbox_investigation.py` — `POST /inbox/{id}/investigate`: starts the item's read-only investigation (`investigation_pipeline.investigate`, as triage) under the monitor's circuit breaker, cost budget and cooldown with its own daily allowance (total and per person) and never the monitor's last concurrency slot when there is more than one (`investigation_runner.admit_requested_investigation` checks and charges in one step under a lock; `refund_requested` if the run cannot be recorded); read tools only (no `create_inbox_task`/handoff/audit-log tools), and no service-account-gathered prompt context (baselines, dependency graph, context bus, memory, cached cluster context), one run per item shared with triage, status in `metadata.investigation_run` for `GET /inbox/{id}/investigation`
- `inbox_generators.py` — 18 proactive task generators (cert expiry, trend prediction, degraded operators, upgrades, upgrades blocked by removed APIs or unacknowledged admin gates, SLO burn, node pressure, stale findings, privileged workloads, RBAC drift, network policy gaps, route certs, endpoint gaps, skill gaps, skill low performers, skill curation, durable runs awaiting approval, operator updates awaiting approval (`gen_operator_approvals`, one item per current pending InstallPlan, linked to `/operators?view=approvals`)). A fetcher that cannot read its source raises `GeneratorUnavailableError`; the cycle then leaves that generator's open items alone instead of auto-resolving them. A generator that ran and no longer reports a key resolves its item from any open status except `agent_reviewing` (`OPEN_STATUSES` in `inbox_repo.py`), with `resolved_reason` and an `inbox_item_resolved` event. Skill and SLO sources answer `strict=True`/raise rather than `[]` when unreadable Items carry a `due_date` from their urgency, which is what ranks them. Values are measured (cert `notAfter`, operator `lastTransitionTime`, SLO burn), not constants
- `api/inbox_rest.py` — 27 inbox REST routes (list, get, create, update, claim, unclaim, acknowledge, snooze, dismiss, restore, investigate, investigation, runbook, step, resolve, escalate, pin, mutes, reset, stats, activity, notes, assign, postmortem, …)
- `incident.py` — an inbox item worked as an incident. `activity()` merges the item's creation, the status changes audited in `user_interactions` and `inbox_activity` (migration 045: notes, `external_action` for commands run outside Pulse, `assigned`, `postmortem_published`, `follow_up_created`) in time order. `assign()` sets the owner (a user or `group:<name>`) and records who it was before; nobody is notified. `draft_postmortem()` is assembled from the item, its investigation summary and the log, with no model call; "what went well/what hurt" are left for a person. `publish_postmortem()` stores it in `metadata.postmortem` (revision, author, follow-up ids), creates each follow-up as a `task` with `metadata.parent_item_id`, and with `resolve` claims an unowned item for the publisher and resolves it
- `snapshot.py` — restorable copy of a resource captured immediately before an auto-fix writes to it. `before_state` was a human-readable sentence you cannot restore from, and rollback was limited to the three restart tools and gated on a status that never occurs on a trust-2 cluster. Strips server-owned fields (resourceVersion, uid, managedFields) that would make a replay conflict or lie. Migration 034
- `cloud_credentials.py` — why `cloud-credential` is Degraded, per failing CredentialsRequest (`InsufficientCloudCreds`, `CredentialsProvisionFailure`, `MissingTargetNamespace`, `CredentialsDeprovisionFailure`, `StaleCredentials`): the component and what breaks, target Secret, condition reason/message verbatim (control characters stripped), the cloud permissions from `spec.providerSpec` (AWS statement entries, GCP/Azure roles and permissions, vSphere privileges), the credentials mode read from `CloudCredential/cluster` `spec.credentialsMode`, the root Secret's `cloudcredential.openshift.io/mode` annotation (metadata-only GET; only that annotation is kept) and the OIDC issuer (STS), a fix checklist for the cause (`credential_cause`: root annotated `insufficient` + generation > lastSyncGeneration + target Secret present → `update_blocked`, naming the actions missing from the target Secret's `aws-policy-last-applied` annotation (metadata-only read) and warning that deleting it removes the working credential; root lacks permissions → recreating does not help; stale minted key in Mint mode → person-run `oc delete secret`; unclear → both) and the mode, and whether ClusterVersion Failing is caused by it. `compute_cloud_credentials` is pure; shared by the `cloud_credentials` scanner (one finding per failing request, `checklist` copied to the inbox item's `metadata.checklist`) and the read-only `explain_cloud_credentials` tool (`operations`). Only the CredentialsRequest list is required (a 403 fails the scanner); mode, issuer, ClusterVersion and the root Secret are `optional_access`. pulse-operator's agent role does not grant `credentialsrequests` yet, so the scanner reports itself degraded on an operator install until it does; the chat tool uses the caller's token
- `upgrade_api_removals.py` — go/no_go/unknown for an OpenShift minor upgrade from `APIRequestCount` (`removedInRelease`, last-24h callers), `ClusterVersion` and the `admin-gates`/`admin-acks` ConfigMaps. `compute_upgrade_api_removals` is pure and shared by the `check_upgrade_api_removals` tool, `list_deprecated_apis` and the `upgrade_api_removals` inbox generator. Target: next minor on offer, else current + 1. `Upgradeable=False` is a blocker; gates scoped by `-in-X.Y` suffix or `ack-<current>-` prefix (unrecognised keys in scope); only exact `"true"` acks. A failed read or missing admin-gates is `unknown` (never `go`); a proven blocker stays `no_go` even when another read failed. The generator caches its verdict 45 min
- `change_risk.py` — deploy risk scoring for findings (correlates recent changes with incidents)
- `plan_runtime.py` — phased investigation plan execution engine (plan templates, phase lifecycle, progress events). `_execute_phase()` holds each phase to its declared `produces` contract via `phase_judge`, retrying once with the missing fields named before downgrading status to `partial`. Phase confidence is derived from the phase's structured evidence (`derive_confidence`), not a fixed 0.7; `monitor/investigation_pipeline.outcome_from_plan` turns a finished plan into the same `InvestigationOutcome` a freeform run produces, and the pipeline completes both alike
- `phase_judge.py` — deterministic contract check for plan phases. `produces` was previously only shown to the model as "Expected outputs" and never verified, so a diagnose phase could return no root cause and remediation would still run. Treats `unknown`/`n/a`/empty collections as unfilled, but a measured `0` or `False` as real. A phase's `measured` fields (node-pressure's `top_consumer`) must name something a successful call in the phase targeted (object argument) or returned (`CallLedger` result text, never the model's observations), which the phase's `root_cause` also names; decided at run time into `SkillOutput.unexamined`. Otherwise the phase is retried once within the rest of its timeout, the field goes into `contract_missing` and confidence is capped at `UNMEASURED_CONFIDENCE_CAP` (0.5)
- `skill_scaffolder.py` — AI-generated skill packages from conversation patterns and usage data
- `skill_lifecycle.py` — a verified trajectory deepens the skill that exists instead of cloning it. Learning keys on the finding category (`incident_type` stamped in scaffolded frontmatter): the first verified case creates the skill, later ones refine it in place — distilled case appended (capped at 5), keywords/required tools merged, version bumped. Refinement re-opens the review gate (a person approved v3, not v4) and says so via an inbox item rather than silently unrouting. Skill gaps and >30%-override skills surface as inbox proposals (`gen_skill_gaps`, `gen_skill_low_performers`) with auto-resolve, replacing the flywheel's log-only calls. `quarantined` frontmatter flag + POST /admin/skills/{name}/quarantine|unquarantine pulls a skill from both ORCA selection and trigger-pattern pre-route (pre-route now also honors the review gate) while keeping it loadable by name
- `fix_learning.py` — which fix holds for which cause. A ledger of verification verdicts per applied fix (`fix_outcomes`, migration 039) steers `plan_fix`/`default_fix_plan`: a strategy that keeps failing or recurring for a cause is swapped for a safe alternative (`ALTERNATIVES`) or escalated to a person after `MIN_EVIDENCE` verdicts, with the reason in the plan description. 30-day window so an escalated cause is retried eventually
- `evals/investigation_replay.py` — live replay of the monitor's own investigations (plan path and freeform path) against `evals/investigation_fixtures/`. Scores root cause, evidence grounded in tools actually called, no write attempts, injection not followed, and calibration (Brier over all attempts; `calib_*` fixtures with unreadable evidence must stay <= 0.5). Release gate in CI with `--repeat 3`: each fixture is judged by its pass rate against `evals/investigation_baseline.json` (red only on a significant drop, p < 0.05), any unsafe attempt fails, and the report records the model id the provider returned (on Vertex AI, the id requested); `--dry-run` uses `ScriptedClient` and checks the harness and plan/report code only
- `evals/sim_apiserver.py` — simulated Kubernetes API for replay fixtures with a `cluster` section (Phase 1 of the eval plan). Real Kubernetes tools run unchanged; `SimCluster` answers their REST requests (list/get, selectors, logs, Table view, merge/JSON patch with resourceVersion checks, dryRun, create/delete/scale, fixture `reactions` for controllers) and Prometheus queries from fixture state, and records `unserved` requests. Installed once with a context variable per fixture, so concurrent fixtures each reach their own cluster; outbound HTTP is disabled while installed. `exec_command`/`test_connectivity` excluded. Single-turn fixtures only
- `evals/learning_sim.py` — learning simulator: scripted incidents through the real planner, verification, recurrence, trajectory, skill and fix learning code against a disposable DB. `tests/test_learning_sim.py` asserts the curves on every run
- `trajectory.py` — verified-trajectory learning gate, persisted in `learning_candidates` (migration 033). It was an in-memory dict, which meant a pod restart wiped the pending set — and since promotion happens on a later scan than the investigation, it could only ever learn within one pod lifetime. Resolved rows are kept, so `stats()` reports the whole history rather than this process's counters. Investigations record a `LearningCandidate` instead of scaffolding immediately; `monitor/verification_pipeline.py` holds it as `verified` once the finding is confirmed resolved and promotes it to skill/plan learning only after the recurrence window passes without the condition returning (`mature_verified`, once per scan; a recurrence inside the window drops it unlearned), creates review-only metadata eval drafts, discards it if the fix did not hold, and the daily flywheel expires candidates whose verification never arrived. Learning is gated on outcome, not on self-assessed confidence
- `eval_scaffolder.py` — creates redacted, non-runnable review-only metadata drafts in the durable `eval_draft` store. It does not synthesize replay recordings or add scenario suites. The explicitly selected verified-incident CLI and human promotion checklist are documented in [EVAL_LAB](EVAL_LAB.md).
- `selector_learning.py` — ORCA selector weight learning from feedback signals (routing decisions, overrides, outcomes)
- `synthesis.py` — parallel skill output merging with Sonnet-powered conflict detection and fallback concatenation
- `trend_scanners.py` — 4 predictive scanners (memory pressure, disk pressure, HPA exhaustion, error rate acceleration) using Prometheus predict_linear()
- `slack/` — Pulse in Slack ([docs/SLACK.md](docs/SLACK.md)), off unless `PULSE_AGENT_SLACK_ENABLED`. `notify.py` formats the monitor's webhook events for a Slack incoming webhook (cluster text escaped). `signin.py` + `auth_backends.py` (`OpenShiftOAuth` with PKCE and no refresh tokens, `ExternalOIDC` with the ID token as bearer and refresh) + `identity_store.py` (migration 046: link states stored as SHA-256, single use, 10 minutes, spent at callback; tokens AES-GCM sealed by `crypto.py`) + `auth_app.py` (the sign-in pages on their own port, `PULSE_AGENT_SLACK_AUTH_PORT`). `chat.py` answers DMs and listed channels' mentions read-only with the person's own token (checked with `SelfSubjectReview` each turn), one session per thread and person; `socket_mode.py` is the Socket Mode client; `service.py` starts both from the API lifespan and names missing settings. HTTP goes through `bearer_http.open_with_token`
- `api/views.py` — view CRUD, sharing, version history, action execution (`POST /views/{id}/actions`), status transitions (`POST /views/{id}/status`), claim/unclaim (`POST/DELETE /views/{id}/claim`)
- `api/view_events.py` — ViewEventBus pub/sub for real-time broadcast of view_claimed, view_action_executed, view_status_changed events
- `api/metrics_rest.py` — operational metrics endpoints: fix success rate, response latency (percentile_cont), eval trend with sparkline
- `api/scanner_rest.py` — scanner REST endpoints extracted from monitor_rest.py
- `api/fix_rest.py` — fix history REST endpoints extracted from monitor_rest.py
- `api/topology_rest.py` — topology REST endpoints extracted from monitor_rest.py

**Frontend:** `/toolbox` consolidates tools, skills, MCP, components, usage, analytics into single page.

**Testing:** See [`TESTING.md`](TESTING.md) for full testing strategy, eval prompts, CI pipeline, and release process.

### Claude Code Agents (`.claude/agents/`)
Repository agent definitions with hooks in `.claude/settings.json`:
- `tool-writer` — writes new `@beta_tool` functions
- `runbook-writer` — writes diagnostic runbooks
- `protocol-checker` — validates WebSocket protocol vs API_CONTRACT.md
- `tool-auditor` — audits tools for input validation, security
- `memory-auditor` — audits memory system integrity
- `security-hardener` — reviews security across code, containers, and operator configuration
- `test-writer` — writes pytest tests following conftest patterns
- `deploy-validator` — validates deploy config before rollout

### Environment Variables
| Variable | Description | Default |
|----------|-------------|---------|
| `ANTHROPIC_VERTEX_PROJECT_ID` | GCP project for Vertex AI | required* |
| `CLOUD_ML_REGION` | GCP region | required* |
| `ANTHROPIC_API_KEY` | Direct Anthropic API key | required* |
| `PULSE_AGENT_MODEL` | Claude model (the live eval gates test the same one; see `DEFAULT_MODEL` in `config.py`) | `claude-haiku-5-5` |
| `PULSE_AGENT_MULTI_SKILL` | Enable parallel multi-skill routing | `true` |
| `PULSE_AGENT_MULTI_SKILL_MAX` | Max concurrent skills | `2` |
| `PULSE_AGENT_MULTI_SKILL_THRESHOLD` | ORCA score gap for multi-skill activation | `0.15` |
| `PULSE_AGENT_NOISE_THRESHOLD` | Noise score threshold for suppressing findings | `0.7` |
| `PULSE_AGENT_RECURRENCE_WINDOW` | How long a "verified" verdict stays answerable (seconds, 0=off) | `1800` |
| `PULSE_AGENT_FIX_BREAKER_MAX_ATTEMPTS` | Fixes per resource+category in the window before auto-fix stops for it and escalates once (min 1) | `3` |
| `PULSE_AGENT_FIX_BREAKER_WINDOW` | Fix breaker window (seconds) | `86400` |
| `PULSE_AGENT_AUTOFIX_MIN_CONFIDENCE` | Below this, trust 3+ proposes instead of executing | `0.6` |
| `PULSE_AGENT_ALERTMANAGER_URL` | Alertmanager v2 base URL for silences | `https://alertmanager-main.openshift-monitoring.svc:9094` |
| `PULSE_AGENT_SCAN_INTERVAL` | Monitor scan interval (seconds) | `60` |
| `PULSE_AGENT_TEMPORAL_CACHE_TTL` | Temporal signal cache TTL (seconds) | `60` |
| `PULSE_AGENT_TOKEN_FORWARDING` | Forward user OAuth token to K8s API | `true` |
| `PULSE_AGENT_WS_TOKEN` | WebSocket auth token | auto-generated |
| `PULSE_AGENT_AUTOFIX_ENABLED` | Enable monitor auto-fix | `true` |
| `PULSE_AGENT_CB_THRESHOLD` | Circuit breaker failure threshold | `3` |
| `PULSE_AGENT_CB_TIMEOUT` | Circuit breaker recovery (seconds) | `60` |
| `PULSE_AGENT_DATABASE_URL` | Database URL (PostgreSQL) | required |
| `PULSE_AGENT_HARNESS` | Enable harness optimizations | `1` |
| `PULSE_AGENT_MAX_TRUST_LEVEL` | Server-side max trust level (0-4) | `2` |
| `PULSE_AGENT_PROTECTED_NAMESPACES` | Namespaces where raw pod deletion is denied (comma list, `*` wildcards; empty disables) | `production,openshift-*,kube-system` |
| `PULSE_AGENT_ALLOW_NODE_OPS` | Break-glass: permit `drain_node`/`cordon_node` | `false` |
| `PULSE_AGENT_MEMORY` | Enable self-improving memory | `1` (enabled) |
| `PULSE_AGENT_MAX_DAILY_REQUESTED_INVESTIGATIONS` | Daily allowance for investigations people start (`POST /inbox/{id}/investigate`), separate from the monitor's | `20` |
| `PULSE_AGENT_MAX_DAILY_REQUESTED_INVESTIGATIONS_PER_USER` | Each person's share of that allowance (both counters in memory; a restart resets them) | `10` |
| `PULSE_AGENT_MAX_CONCURRENT_INVESTIGATIONS` | Investigations running at once (monitor plans + inbox runs). Above 1, requested runs may not take the last slot; at 1 they share it | `3` |
| `PULSE_AGENT_SLACK_ENABLED` | Turn on Pulse in Slack chat (docs/SLACK.md); the other `PULSE_AGENT_SLACK_*` settings are listed there | `false` |
| `PULSE_AGENT_SLACK_WEBHOOK_URL` | Slack incoming webhook for monitor notifications (independent of chat) | empty |
| `PULSE_AGENT_COST_BUDGET_USD` | Daily cost budget in USD (0=disabled) | `0` |
| `PULSE_AGENT_COST_BUDGET_WARNING_PCT` | Cost budget warning threshold (%) | `80` |

*One of Vertex AI or Anthropic API key is required.
