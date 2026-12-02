"""Tools a request names are offered whatever adaptive selection predicts."""

from unittest.mock import patch

from sre_agent import tool_predictor
from sre_agent.tool_predictor import _tools_named_by, select_tools_adaptive


class _Tool:
    def __init__(self, name):
        self.name = name

    def to_dict(self):
        return {"name": self.name}


NAMES = [
    "scan_rbac_risks",
    "get_rbac_changes",
    "record_audit_entry",
    "list_pods",
    "get_events",
    "namespace_summary",
    "get_cluster_operators",
    "delete_pod",
    "describe_pod",
]


def test_rbac_request_names_the_rbac_reads():
    assert _tools_named_by("Audit RBAC in this cluster and report high-risk findings.", NAMES) == [
        "get_rbac_changes",
        "scan_rbac_risks",
    ]


def test_generic_words_name_nothing():
    assert _tools_named_by("audit the cluster and report status", NAMES) == []


def test_writes_are_never_added_by_name():
    assert "delete_pod" not in _tools_named_by("delete the pod", NAMES)


def test_capped_and_ordered():
    many = [f"get_widget_{i}" for i in range(20)]
    picked = _tools_named_by("widget health", many)
    assert picked == sorted(many)[: tool_predictor._MAX_NAMED_TOOLS]


def test_model_pick_without_rbac_tools_still_offers_them():
    tool_map = {n: _Tool(n) for n in NAMES}
    low = tool_predictor.PredictionResult(tools=[], confidence="low")
    with (
        patch.object(tool_predictor, "predict_tools", return_value=low),
        patch.object(tool_predictor, "llm_pick_tools", return_value=["get_events", "namespace_summary"]),
    ):
        _defs, picked, _offered = select_tools_adaptive(
            "Audit RBAC in this cluster and report high-risk findings.",
            all_tool_map=tool_map,
            fallback_categories=[],
        )
    assert {"scan_rbac_risks", "get_rbac_changes"} <= set(picked)
    assert "record_audit_entry" not in picked

