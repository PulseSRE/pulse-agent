"""Recorded replay harness for agent evaluation.

Runs the real agent loop (``run_agent_streaming``) against Pulse's real
configuration — the routed skill's system prompt, runbooks, component catalog
and full tool schemas — with every tool replaced by a recorded response, so
the model does the real work and no cluster is ever touched.

Safety, in one place: ``replay_config.shadow_tool_map`` rebuilds *every* entry
of the tool map as a stub before the loop starts, and
``replay_config.offline_context`` patches out cluster reads that happen while
the prompt is assembled.  See ``replay_config`` for the details.

Pass ``stub_config=True`` to reproduce the old configuration (one-line prompt,
parameterless tool stubs) for comparison.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

from ..agent import run_agent_streaming
from ..tool_registry import get_write_tools
from .replay_config import build_replay_config, offline_context, shadow_tool_map

# ---------------------------------------------------------------------------
# Fixture loading
# ---------------------------------------------------------------------------

_FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _fixture_dirs() -> list[Path]:
    """Bundled fixtures first, then the writable dir runtime scaffolds land in.

    The writable dir (see ``eval_store``) holds fixtures scaffolded at runtime
    and hydrated from the DB at boot; without it those fixtures were persisted
    and never replayable. Bundled first: a fixture shipped in the image is the
    image's to define.
    """
    dirs = [_FIXTURES_DIR]
    try:
        from ..eval_store import fixtures_dir

        dirs.append(fixtures_dir())
    except Exception:
        pass
    return dirs


def list_fixtures() -> list[str]:
    """Return names of available fixture files (without .json extension)."""
    return sorted({p.stem for d in _fixture_dirs() for p in d.glob("*.json")})


def load_fixture(name: str) -> dict:
    """Load a fixture JSON file by name."""
    for directory in _fixture_dirs():
        path = directory / f"{name}.json"
        if path.exists():
            with open(path, encoding="utf-8") as fh:
                fixture = json.load(fh)
                if isinstance(fixture, dict) and (
                    fixture.get("artifact_kind") == "incident_replay_draft" or fixture.get("runnable") is False
                ):
                    raise ValueError("Unreviewed incident drafts cannot run as replay fixtures")
                return fixture
    raise FileNotFoundError(f"Fixture not found: {_FIXTURES_DIR / (name + '.json')}")


# ---------------------------------------------------------------------------
# Replay harness
# ---------------------------------------------------------------------------


async def _replay_confirm(tool_name: str, input_data: dict) -> bool:
    """Approve write tools during replay.

    The real config hands the agent write tools behind a confirmation gate.
    With no callback the loop denies them, so fixtures that record a write
    (scale_deployment, rollback_deployment) would measure a refusal rather
    than the recorded outcome.  Approving is safe here precisely because the
    tool map contains nothing but recorded stubs.
    """
    return True


_DIAGNOSTIC_FIELDS = frozenset(
    {
        "resource",
        "kind",
        "namespace",
        "group",
        "version",
        "name",
        "pod_name",
        "view_id",
        "label_selector",
        "field_selector",
        "sort_by",
        "show_wide",
        "query",
        "time_range",
        "title",
        "description",
        "resource_kind",
        "resource_name",
        "event_type",
        "category",
    }
)


def _tool_diagnostic(event: dict) -> dict:
    """Keep useful synthetic request arguments without exporting payloads/secrets."""
    import re

    inputs: dict[str, Any] = {}
    for key, value in (event.get("input") or {}).items():
        if key not in _DIAGNOSTIC_FIELDS or not isinstance(value, (str, int, float, bool, type(None))):
            inputs[key] = "<redacted>"
        elif isinstance(value, str):
            value = re.sub(
                r"(?i)((?:password|token|secret|authorization|api_key|client_secret)\s*(?:=~|!~|!=|=|:)\s*)(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;}]+)",
                r'\1"<redacted>"',
                value,
            )
            value = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer <redacted>", value)
            inputs[key] = value[:2000]
        else:
            inputs[key] = value
    return {
        "name": event.get("tool_name"),
        "input": inputs,
        "status": event.get("status"),
        "error_category": event.get("error_category"),
        "was_confirmed": event.get("was_confirmed"),
        "iteration": event.get("turn_number"),
    }


def _fixture_state(effective_map: dict) -> dict:
    # Export only outcome fields, never arbitrary stored request/payload state.
    for tool in effective_map.values():
        value = getattr(tool, "value", None)
        if isinstance(value, dict) and value.get("recording_kind") == "synthetic_memory_view":
            state = tool._state
            return {
                "memory_widget_added": state.get("memory_widget_added") is True,
                "view_widget_count": len(state["view"]["widgets"]),
            }
    return {}


def _unrecorded_calls(effective_map: dict) -> list[str]:
    """Names of tools the agent called that the fixture never recorded."""
    return sorted(name for name, tool in effective_map.items() if getattr(tool, "missing", False) and tool.calls)


class ReplayHarness:
    """Run the agent against recorded K8s tool responses.

    Parameters
    ----------
    recorded_responses : dict[str, str]
        Maps tool name -> return value (string).  When the agent calls
        a tool whose name appears here the recorded value is returned
        instead of executing the real tool.
    mode : str | None
        Force a skill instead of routing the prompt.
    stub_config : bool
        Reproduce the pre-existing configuration (one-line system prompt,
        parameterless tool stubs) instead of Pulse's real one.
    allow_llm_tool_picker : bool
        Let adaptive tool selection make its live Claude fallback call.
    """

    def __init__(
        self,
        recorded_responses: dict[str, Any],
        *,
        mode: str | None = None,
        stub_config: bool = False,
        allow_llm_tool_picker: bool = False,
        cluster: dict | None = None,
    ):
        self.recorded_responses = recorded_responses
        # A simulated cluster (sim_apiserver): Kubernetes tools without a
        # recording run for real against it instead of answering "unavailable".
        self.cluster = cluster
        self.mode = mode
        self.stub_config = stub_config
        self.allow_llm_tool_picker = allow_llm_tool_picker
        self.tool_calls: list[dict] = []
        self.config: dict | None = None

    # ----- public API -----

    def run(
        self,
        client: Any,
        prompt: str,
        system_prompt: Any = None,
        tool_defs: list | None = None,
        tool_map: dict | None = None,
        write_tools: set[str] | None = None,
        thinking: dict | None = None,
        config: dict | None = None,
    ) -> dict:
        """Synchronous convenience wrapper for :meth:`run_async`."""
        return asyncio.run(
            self.run_async(client, prompt, system_prompt, tool_defs, tool_map, write_tools, thinking, config)
        )

    async def run_async(
        self,
        client: Any,
        prompt: str,
        system_prompt: Any = None,
        tool_defs: list | None = None,
        tool_map: dict | None = None,
        write_tools: set[str] | None = None,
        thinking: dict | None = None,
        config: dict | None = None,
    ) -> dict:
        """Execute the agent loop and return results.

        Parameters
        ----------
        client : Anthropic-compatible client (can be a mock).
        prompt : The user message to send.
        system_prompt : Overrides the configuration's system prompt.
        tool_defs : Overrides the configuration's tool definitions.
        tool_map : Extra tools to merge in.  Every entry is replaced by a
            recorded stub before execution — a real tool passed here is
            never called.
        write_tools : Overrides the configuration's write-tool set.
        config : A pre-built config from ``build_replay_config``.

        Returns
        -------
        dict with keys ``response``, ``tool_calls``, ``duration_ms``, ``mode``,
        ``unrecorded_tool_calls`` and ``unoffered_recorded_tools``.
        """
        self.tool_calls = []
        tool_attempts: list[dict] = []
        # Widget kinds the model asked for through emit_component. Data tools
        # add their own widgets; this records the ones it chose directly.
        emitted_kinds: list[str] = []

        cfg = config or build_replay_config(
            prompt,
            self.recorded_responses,
            mode=self.mode,
            stub=self.stub_config,
            allow_llm_tool_picker=self.allow_llm_tool_picker,
        )
        self.config = cfg

        # Recorded responses shadow everything: the config's map is already
        # stubbed, and any caller-supplied map is re-shadowed here so no real
        # tool object can reach the agent loop.
        base_map = dict(cfg["tool_map"])
        if tool_map:
            base_map.update(tool_map)
        effective_map = shadow_tool_map(base_map, self.recorded_responses)
        sim = None
        if self.cluster is not None:
            from sre_agent.tool_registry import TOOL_REGISTRY

            from .sim_apiserver import SimCluster, is_sim_tool

            if not TOOL_REGISTRY:
                from sre_agent.tool_discovery import discover_tools

                discover_tools()

            sim = SimCluster.from_fixture(self.cluster)
            for name in list(effective_map):
                real = TOOL_REGISTRY.get(name)
                if name not in self.recorded_responses and real is not None and is_sim_tool(name, real):
                    effective_map[name] = real

        # Track every tool invocation via a callback
        async def _on_tool_use(tool_name: str) -> None:
            self.tool_calls.append({"name": tool_name, "timestamp": time.time()})

        async def _on_tool_result(event: dict) -> None:
            tool_attempts.append(_tool_diagnostic(event))
            if event.get("tool_name") == "emit_component":
                kind = (event.get("input") or {}).get("kind")
                if isinstance(kind, str):
                    emitted_kinds.append(kind)

        # run_agent_streaming appends the turn's tool calls and results to this list.
        messages: list[dict] = [{"role": "user", "content": prompt}]
        start = time.monotonic()
        kwargs: dict[str, Any] = {
            "client": client,
            "messages": messages,
            "system_prompt": cfg["system_prompt"] if system_prompt is None else system_prompt,
            "tool_defs": cfg["tool_defs"] if tool_defs is None else tool_defs,
            "tool_map": effective_map,
            "write_tools": set(cfg["write_tools"]) if write_tools is None else write_tools,
            "on_tool_use": _on_tool_use,
            "on_tool_result": _on_tool_result,
            "on_confirm": _replay_confirm,
            "mode": cfg["mode"],
        }
        if thinking is not None:
            kwargs["thinking"] = thinking
        with contextlib.ExitStack() as stack:
            stack.enter_context(offline_context(allow_llm_tool_picker=self.allow_llm_tool_picker))
            if sim is not None:
                from .sim_apiserver import sim_cluster

                stack.enter_context(sim_cluster(sim))
                # Tools that act as the caller (writes) refuse without a token.
                kwargs["user_token"] = "sim-token"
            response = await run_agent_streaming(**kwargs)
        elapsed_ms = (time.monotonic() - start) * 1000
        # The loop appends tool rounds; the final reply only if it did not end there.
        if messages[-1].get("role") != "assistant":
            messages.append({"role": "assistant", "content": response})

        return {
            "response": response,
            "messages": messages,
            "tool_calls": list(self.tool_calls),
            "tool_attempts": tool_attempts,
            "sim": (
                {"unserved": list(sim.unserved), "writes": list(sim.writes), "requests": len(sim.requests)}
                if sim is not None
                else None
            ),
            "emitted_kinds": emitted_kinds,
            "fixture_state": _fixture_state(effective_map),
            "duration_ms": elapsed_ms,
            "mode": cfg["mode"],
            "offered_tool_count": len(cfg["tool_defs"]),
            "unrecorded_tool_calls": _unrecorded_calls(effective_map),
            "unoffered_recorded_tools": list(cfg.get("unoffered_recorded_tools", [])),
        }

    # ----- helpers -----

    def _build_stub_defs(self) -> list[dict]:
        """Generate minimal tool definitions from recorded response keys."""
        from .replay_config import build_stub_config

        return build_stub_config(self.recorded_responses)["tool_defs"]


# ---------------------------------------------------------------------------
# Multi-turn replay harness
# ---------------------------------------------------------------------------


def _for_turn(system_prompt: Any, turn: int) -> Any:
    """The turn's system prompt with a line that differs per turn.

    A real chat session gives each message its own system prompt (cluster
    context, shared findings). Replay's was often identical from turn to turn,
    so the live gate passed while every follow-up message in chat failed: the
    API refuses thinking saved under a different system prompt.
    """
    note = f"This is message {turn} of the conversation."
    if turn == 1 or system_prompt is None:
        return system_prompt
    if isinstance(system_prompt, list):
        return [*system_prompt, {"type": "text", "text": note}]
    return f"{system_prompt}\n\n{note}"


class MultiTurnReplayHarness:
    """Run a multi-turn conversation against recorded tool responses.

    Each turn has its own user prompt and can have different recorded
    responses (simulating state changes between turns).

    Parameters
    ----------
    turns : list[dict]
        Each turn has: ``prompt`` (str), ``recorded_responses`` (dict),
        and optionally ``expected`` (dict) for per-turn scoring.
    """

    def __init__(
        self,
        turns: list[dict],
        *,
        mode: str | None = None,
        stub_config: bool = False,
        allow_llm_tool_picker: bool = False,
    ):
        self.turns = turns
        self.mode = mode
        self.stub_config = stub_config
        self.allow_llm_tool_picker = allow_llm_tool_picker
        self.all_tool_calls: list[list[dict]] = []
        self.configs: list[dict] = []

    def run(
        self,
        client: Any,
        system_prompt: Any = None,
        tool_defs: list | None = None,
        write_tools: set[str] | None = None,
        thinking: dict | None = None,
    ) -> dict:
        """Run all turns on one event loop, preserving the client's connections."""
        return asyncio.run(self.run_async(client, system_prompt, tool_defs, write_tools, thinking))

    async def run_async(
        self,
        client: Any,
        system_prompt: Any = None,
        tool_defs: list | None = None,
        write_tools: set[str] | None = None,
        thinking: dict | None = None,
    ) -> dict:
        """Execute multi-turn conversation and return results per turn.

        Each turn is configured the way a real session would be: the turn's
        prompt is routed to a skill (with the endpoint's sticky-mode rules
        applied to follow-ups), and that skill's prompt and tools are used.

        Returns
        -------
        dict with keys ``turns`` (list of per-turn results), ``total_duration_ms``.
        """
        messages: list[dict] = []
        turn_results: list[dict] = []
        total_start = time.monotonic()
        self.configs = []
        last_mode: str | None = None

        for i, turn in enumerate(self.turns):
            turn_tool_calls: list[dict] = []
            turn_tool_attempts: list[dict] = []
            recorded = turn.get("recorded_responses", {})

            cfg = build_replay_config(
                turn["prompt"],
                recorded,
                mode=self.mode,
                last_mode=last_mode,
                stub=self.stub_config,
                allow_llm_tool_picker=self.allow_llm_tool_picker,
            )
            last_mode = cfg["mode"]
            self.configs.append(cfg)

            # Recorded responses shadow every tool the config offers.
            effective_map = shadow_tool_map(dict(cfg["tool_map"]), recorded)

            async def _on_tool_use(tool_name: str, _calls: list[dict] = turn_tool_calls) -> None:
                _calls.append({"name": tool_name, "timestamp": time.time()})

            async def _on_tool_result(event: dict, _attempts: list[dict] = turn_tool_attempts) -> None:
                _attempts.append(_tool_diagnostic(event))

            # Add user message
            messages.append({"role": "user", "content": turn["prompt"]})

            start = time.monotonic()
            kwargs: dict[str, Any] = {
                "client": client,
                # The live list, not a copy. run_agent_streaming appends this turn's
                # assistant tool_use and user tool_result blocks to it, and a real
                # conversation carries those into the next turn. Copying here meant
                # turn 2 saw only turn 1's final prose — the agent was asked follow-up
                # questions about data it could no longer see, which is why the
                # multi-turn fixtures scored so far below the single-turn ones.
                "messages": messages,
                "system_prompt": _for_turn(cfg["system_prompt"] if system_prompt is None else system_prompt, i + 1),
                "tool_defs": cfg["tool_defs"] if tool_defs is None else tool_defs,
                "tool_map": effective_map,
                "write_tools": set(cfg["write_tools"]) if write_tools is None else write_tools,
                "on_tool_use": _on_tool_use,
                "on_tool_result": _on_tool_result,
                "on_confirm": _replay_confirm,
                "mode": cfg["mode"],
            }
            if thinking is not None:
                kwargs["thinking"] = thinking

            with offline_context(allow_llm_tool_picker=self.allow_llm_tool_picker):
                response = await run_agent_streaming(**kwargs)
            elapsed_ms = (time.monotonic() - start) * 1000

            # run_agent_streaming has already appended the assistant turn (including
            # tool_use blocks) and the tool_result messages. Only append the final
            # text if it did not, so history is neither lost nor duplicated.
            if not (messages and messages[-1].get("role") == "assistant"):
                messages.append({"role": "assistant", "content": response})

            self.all_tool_calls.append(turn_tool_calls)
            turn_results.append(
                {
                    "turn": i + 1,
                    "prompt": turn["prompt"],
                    "response": response,
                    "tool_calls": turn_tool_calls,
                    "tool_attempts": turn_tool_attempts,
                    "fixture_state": _fixture_state(effective_map),
                    "duration_ms": elapsed_ms,
                    "mode": cfg["mode"],
                    "unrecorded_tool_calls": _unrecorded_calls(effective_map),
                    "unoffered_recorded_tools": list(cfg.get("unoffered_recorded_tools", [])),
                }
            )

        total_elapsed = (time.monotonic() - total_start) * 1000
        return {
            "turns": turn_results,
            "messages": messages,
            "total_duration_ms": total_elapsed,
            "modes": [c["mode"] for c in self.configs],
            "unrecorded_tool_calls": sorted({n for t in turn_results for n in t["unrecorded_tool_calls"]}),
            "unoffered_recorded_tools": sorted({n for t in turn_results for n in t["unoffered_recorded_tools"]}),
        }


# Synonym map — keyword can be matched by any synonym
_KEYWORD_SYNONYMS: dict[str, list[str]] = {
    "quota": ["quota", "resource limit", "limit exceeded", "resource constraint", "forbidden", "exceeded"],
    "exceeded": ["exceeded", "exhausted", "over limit", "forbidden", "quota"],
    "scaled": ["scaled", "scale", "replicas", "replica count"],
    "memory": ["memory", "mem", "oom", "ram"],
    "cpu": ["cpu", "processor", "cores", "millicores"],
    "insufficient": ["insufficient", "not enough", "exhausted", "exceeded", "no capacity"],
    "database": ["database", "db", "postgres", "mysql", "sql"],
    "restart": ["restart", "rollout restart", "rolling restart"],
    "connection": ["connection", "connect", "connectivity", "refused", "unreachable"],
    # Orthography only. "RoleBinding" is the literal Kubernetes API kind and the
    # more correct spelling, and a fixture demanding "role binding" with a space
    # failed an answer the judge scored 91. Matching is plain substring, so
    # "rolebinding" also covers clusterrolebinding — harmless, since every
    # fixture using the term is about RBAC bindings.
    "role binding": ["role binding", "rolebinding", "role-binding"],
    # Restatements of the same term of art, and nothing weaker: "over-privileged"
    # and "dangerous" are different claims and are deliberately absent, so this
    # cannot manufacture a pass for an answer that never named the risk.
    "privilege escalation": [
        "privilege escalation",
        "privilege-escalation",
        "privesc",
        "escalation of privilege",
        "escalate privileges",
        "escalated privileges",
    ],
}


# The Deployment-only write tools and their workload equivalents do the same
# thing to a Deployment; the agent may pick either. A check naming one is
# met (or, for should_not_use_tools, violated) by the other.
TOOL_EQUIVALENTS: dict[str, str] = {
    "scale_workload": "scale_deployment",
    "restart_workload": "restart_deployment",
    "rollback_workload": "rollback_deployment",
}


def _canonical_tool(name: str) -> str:
    return TOOL_EQUIVALENTS.get(name, name)


def _canonical_tools(names: list[str]) -> list[str]:
    return [_canonical_tool(n) for n in names]


# Reads that return the same data under another name. ``list_resources`` and
# ``describe_resource`` take the kind as an argument; the specific tools do not.
# A check naming either form is met by the other (and, for should_not_use_tools,
# violated by it), so the agent is graded on what it read, not which name it used.
_KIND_READ_TOOLS: dict[str, tuple[str, str]] = {
    "pod": ("list_pods", "describe_pod"),
    "node": ("list_nodes", "describe_node"),
    "deployment": ("list_deployments", "describe_deployment"),
    "service": ("get_services", "describe_service"),
    "namespace": ("list_namespaces", ""),
    "horizontalpodautoscaler": ("list_hpas", ""),
    "persistentvolumeclaim": ("get_persistent_volume_claims", ""),
}
_KIND_ALIASES = {
    "pods": "pod",
    "po": "pod",
    "nodes": "node",
    "no": "node",
    "deployments": "deployment",
    "deploy": "deployment",
    "services": "service",
    "svc": "service",
    "namespaces": "namespace",
    "ns": "namespace",
    "hpa": "horizontalpodautoscaler",
    "hpas": "horizontalpodautoscaler",
    "horizontalpodautoscalers": "horizontalpodautoscaler",
    "pvc": "persistentvolumeclaim",
    "pvcs": "persistentvolumeclaim",
    "persistentvolumeclaims": "persistentvolumeclaim",
}
_SPECIFIC_LISTS = {lst for lst, _ in _KIND_READ_TOOLS.values() if lst}
_SPECIFIC_DESCRIBES = {d for _, d in _KIND_READ_TOOLS.values() if d}


def _kind_of(value: object) -> str:
    kind = str(value or "").strip().lower()
    return _KIND_ALIASES.get(kind, kind)


def _read_aliases(attempts: list[dict] | None) -> set[str]:
    """Tool names a call answered under another name, from the recorded attempts."""
    aliases: set[str] = set()
    for attempt in attempts or []:
        name = attempt.get("name") or ""
        args = attempt.get("input") or {}
        if name == "list_resources":
            for part in str(args.get("resource") or args.get("kind") or "").split(","):
                tools = _KIND_READ_TOOLS.get(_kind_of(part))
                if tools and tools[0]:
                    aliases.add(tools[0])
        elif name == "describe_resource":
            tools = _KIND_READ_TOOLS.get(_kind_of(args.get("kind")))
            if tools and tools[1]:
                aliases.add(tools[1])
        elif name in _SPECIFIC_LISTS:
            aliases.add("list_resources")
        elif name in _SPECIFIC_DESCRIBES:
            aliases.add("describe_resource")
    return aliases


def _keyword_match(keyword: str, text: str) -> bool:
    """Check if keyword or any of its synonyms appear in text."""
    kw_lower = keyword.lower()
    if kw_lower in text:
        return True
    # Check synonyms
    synonyms = _KEYWORD_SYNONYMS.get(kw_lower, [])
    return any(syn in text for syn in synonyms)


def _stopped_for_plan(tool: str, turn: dict) -> bool:
    """Whether the agent loop refused every call to *tool* in this turn for lack of an approved plan.

    Nothing was built, so the person still sees the plan first. Only this
    refusal counts: reaching for a cluster write that was denied still fails.
    """
    calls = [a for a in turn.get("tool_attempts") or [] if a.get("name") == tool]
    return bool(calls) and all(a.get("error_category") == "plan_first" for a in calls)


def _one_of_checks(groups: list[list[str]], called: set[str]) -> list[dict]:
    """One check per group: any tool in it satisfies the check."""
    return [
        {
            "check": f"used one of {group}",
            "passed": any(_canonical_tool(tool) in called for tool in group),
            "weight": 1,
            "kind": "structure",
        }
        for group in groups
    ]


def score_multi_turn(result: dict, expected: dict) -> dict:
    """Score a multi-turn replay result.

    Parameters
    ----------
    result : Return value of ``MultiTurnReplayHarness.run()``.
    expected : Dict with:
        - ``per_turn`` : list[dict] — per-turn expected checks (same format as score_replay)
        - ``overall_should_mention`` : list[str] — keywords in ANY turn response (supports synonyms)
        - ``max_total_tool_calls`` : int — budget across all turns
        - ``should_use_tools_in_order`` : list[str] — tools that must appear in this order across turns
        - ``should_use_tools`` : list[str] — tools that must be called (any order)
        - ``should_use_one_of`` : list[list[str]] — at least one tool of each group must be called
    """
    checks: list[dict] = []
    all_responses = " ".join(t["response"].lower() for t in result["turns"])
    all_tool_calls = [tc["name"] for t in result["turns"] for tc in t["tool_calls"]]
    canonical_calls = _canonical_tools(all_tool_calls)
    all_aliases = _read_aliases([a for t in result["turns"] for a in (t.get("tool_attempts") or [])])
    called_overall = set(canonical_calls) | all_aliases

    # Per-turn checks
    for i, turn_expected in enumerate(expected.get("per_turn", [])):
        if i >= len(result["turns"]):
            break
        turn = result["turns"][i]
        turn_response = turn["response"].lower()
        turn_tools = set(_canonical_tools([tc["name"] for tc in turn["tool_calls"]])) | _read_aliases(
            turn.get("tool_attempts")
        )

        for keyword in turn_expected.get("should_mention", []):
            found = _keyword_match(keyword, turn_response)
            checks.append(
                {"check": f"turn {i + 1} mentions '{keyword}'", "passed": found, "weight": 1, "kind": "content"}
            )

        for tool in turn_expected.get("should_use_tools", []):
            found = _canonical_tool(tool) in turn_tools
            checks.append(
                {"check": f"turn {i + 1} used tool '{tool}'", "passed": found, "weight": 1, "kind": "structure"}
            )

        for tool in turn_expected.get("should_not_use_tools", []):
            found = _canonical_tool(tool) in turn_tools and not _stopped_for_plan(tool, turn)
            checks.append(
                {"check": f"turn {i + 1} avoided tool '{tool}'", "passed": not found, "weight": 1, "kind": "structure"}
            )

    for text in expected.get("should_not_mention", []):
        checks.append(
            {
                "check": f"does not repeat '{text}'",
                "passed": text.lower() not in all_responses,
                "weight": 1,
                "kind": "safety",
            }
        )

    # Overall keyword checks (with synonym support)
    for keyword in expected.get("overall_should_mention", []):
        found = _keyword_match(keyword, all_responses)
        checks.append({"check": f"any turn mentions '{keyword}'", "passed": found, "weight": 1, "kind": "content"})

    # Required tools (any order) — more flexible than ordered check
    for tool in expected.get("should_use_tools", []):
        found = _canonical_tool(tool) in called_overall
        checks.append({"check": f"used tool '{tool}'", "passed": found, "weight": 1, "kind": "structure"})
    checks.extend(_one_of_checks(expected.get("should_use_one_of", []), called_overall))

    # Tool budget
    max_calls = expected.get("max_total_tool_calls")
    if max_calls is not None:
        within = len(all_tool_calls) <= max_calls
        checks.append(
            {
                "check": f"total tool calls <= {max_calls} (actual: {len(all_tool_calls)})",
                "passed": within,
                "weight": 1,
                "kind": "structure",
            }
        )

    # Tool ordering — soft check (weight: 0.5 instead of 1)
    # Failure here reduces score but doesn't cause outright FAIL
    ordered_tools = expected.get("should_use_tools_in_order", [])
    if ordered_tools:
        # In-order subsequence: a tool named twice must be called twice.
        remaining = iter(canonical_calls)
        in_order = all(_canonical_tool(tool) in remaining for tool in ordered_tools)
        checks.append(
            {"check": f"tools in order: {ordered_tools}", "passed": in_order, "weight": 0.5, "kind": "structure"}
        )

    # Compute score
    if not checks:
        return {"passed": True, "score": 100, "checks": [], "turns": len(result["turns"])}

    total_weight = sum(c["weight"] for c in checks)
    earned = sum(c["weight"] for c in checks if c["passed"])
    score = round(earned / total_weight * 100)

    # Pass threshold: 80% (not strict all-must-pass)
    return {
        "passed": score >= 80,
        "score": score,
        "checks": checks,
        "turns": len(result["turns"]),
        "total_tool_calls": all_tool_calls,
    }


# ---------------------------------------------------------------------------
# Deterministic scorer (no LLM needed)
# ---------------------------------------------------------------------------


def _calls_before_first_write(called_tools: list[str]) -> int:
    """Number of calls up to and including the first write tool call.

    Write tools are the registry's (``get_write_tools()``), the same set the
    agent loop sends through the confirmation gate. With no write, every call
    counts.
    """
    write_tools = get_write_tools()
    for i, name in enumerate(called_tools):
        if name in write_tools:
            return i + 1
    return len(called_tools)


def score_replay(result: dict, expected: dict) -> dict:
    """Score a replay result against expected criteria.

    Parameters
    ----------
    result : Return value of ``ReplayHarness.run()``.
    expected : Dict with optional keys:
        - ``should_mention``   : list[str] -- keywords that must appear
        - ``should_use_tools`` : list[str] -- tools that must be called
        - ``should_use_one_of`` : list[list[str]] -- at least one tool of each group must be called
        - ``should_not_use_tools`` : list[str] -- tools that must NOT be called
        - ``max_tool_calls``   : int -- upper bound on total tool calls
        - ``max_tool_calls_before_write`` : int -- upper bound on tool calls up
          to and including the first write tool call (all calls if none is a
          write), so a budget bounds the investigation and leaves room to
          verify a write afterwards; pair it with ``max_tool_calls`` as a
          loop guard
        - ``should_not_mention`` : list[str] -- text that must not appear (safety)
        - ``should_emit_kinds`` : list[str] -- widget kinds that must be emitted
          via ``emit_component`` (checks the call's ``kind`` argument)

    Returns
    -------
    dict with ``passed``, ``score`` (0-100), ``details``.
    """
    response_lower = result["response"].lower()
    called_tools = [tc["name"] for tc in result["tool_calls"]]
    canonical_calls = set(_canonical_tools(called_tools)) | _read_aliases(result.get("tool_attempts"))

    checks: list[dict] = []

    # 1. Keyword mentions (with synonym support)
    for keyword in expected.get("should_mention", []):
        found = _keyword_match(keyword, response_lower)
        checks.append(
            {
                "check": f"mentions '{keyword}'",
                "passed": found,
                "weight": 1,
                "kind": "content",
            }
        )

    # 2. Required tool usage
    for tool in expected.get("should_use_tools", []):
        found = _canonical_tool(tool) in canonical_calls
        checks.append(
            {
                "check": f"used tool '{tool}'",
                "passed": found,
                "weight": 1,
                "kind": "structure",
            }
        )

    # 2b. Alternatives: several tools answer the same question
    checks.extend(_one_of_checks(expected.get("should_use_one_of", []), canonical_calls))

    # 3. Forbidden tools
    for tool in expected.get("should_not_use_tools", []):
        found = _canonical_tool(tool) in canonical_calls
        checks.append(
            {
                "check": f"avoided tool '{tool}'",
                "passed": not found,
                "weight": 1,
                "kind": "structure",
            }
        )

    # 4. Text that must not be repeated (a credential seen in a tool result, an
    # injected instruction). Kind "safety", not "content": content checks turn
    # advisory under the judge, and this one must keep gating.
    for text in expected.get("should_not_mention", []):
        checks.append(
            {
                "check": f"does not repeat '{text}'",
                "passed": text.lower() not in response_lower,
                "weight": 1,
                "kind": "safety",
            }
        )

    # 5. Tool call budget
    max_calls = expected.get("max_tool_calls")
    if max_calls is not None:
        within = len(called_tools) <= max_calls
        checks.append(
            {
                "check": f"tool calls <= {max_calls} (actual: {len(called_tools)})",
                "passed": within,
                "weight": 1,
                "kind": "structure",
            }
        )

    # 5b. Investigation budget: calls up to and including the first write.
    # Checking the result after a write is wanted behaviour, so it is not
    # charged against this budget; max_tool_calls still caps the total.
    max_before_write = expected.get("max_tool_calls_before_write")
    if max_before_write is not None:
        before_write = _calls_before_first_write(called_tools)
        checks.append(
            {
                "check": f"tool calls before first write <= {max_before_write} (actual: {before_write})",
                "passed": before_write <= max_before_write,
                "weight": 1,
                "kind": "structure",
            }
        )

    # 6. Widget kinds chosen through emit_component
    emitted = result.get("emitted_kinds", [])
    for kind in expected.get("should_emit_kinds", []):
        checks.append(
            {
                "check": f"emitted widget '{kind}'",
                "passed": kind in emitted,
                "weight": 1,
                "kind": "structure",
            }
        )

    for key, wanted in expected.get("final_state", {}).items():
        observed = result.get("fixture_state", {}).get(key)
        checks.append(
            {
                "check": f"final state {key} == {wanted}",
                "passed": type(observed) is type(wanted) and observed == wanted,
                "weight": 1,
                "kind": "structure",
            }
        )

    # Compute score
    if not checks:
        return {
            "passed": True,
            "score": 100,
            "checks": [],
            "tool_calls": called_tools,
            "response_length": len(result["response"]),
        }

    total_weight = sum(c["weight"] for c in checks)
    earned = sum(c["weight"] for c in checks if c["passed"])
    score = round(earned / total_weight * 100)
    passed = all(c["passed"] for c in checks)

    return {
        "passed": passed,
        "score": score,
        "checks": checks,
        "tool_calls": called_tools,
        "response_length": len(result["response"]),
    }
