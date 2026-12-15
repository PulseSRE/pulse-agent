"""Which merge-queue changes skip the live model gates (scripts/eval_lane_paths.py)."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from eval_lane_paths import can_change_answers


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/SLACK.md",
        "CHANGELOG.md",
        "tests/test_slack_chat.py",
        "sre_agent/slack/chat.py",
        ".github/workflows/build-push.yml",
        "Dockerfile",
    ],
)
def test_cannot_change_answers(path):
    assert not can_change_answers(path)


@pytest.mark.parametrize(
    "path",
    [
        "sre_agent/agent.py",
        "sre_agent/k8s_tools/pods.py",
        "sre_agent/skills/sre/skill.md",  # a .md file that is a prompt
        "sre_agent/skills/view-designer/references/layouts.md",
        "sre_agent/evals/fixtures/view_incident_triage.json",
        "sre_agent/evals/judge.py",
        ".github/workflows/evals.yml",  # the gates themselves
        "scripts/ci_model_credentials.sh",  # used by the gates
        "pyproject.toml",  # dependency changes can change the SDK
        "sre_agent/brand_new_module.py",  # unknown means behavior
        "sre_agent/runbooks/new_runbook.md",  # markdown in the package may be a prompt
    ],
)
def test_can_change_answers(path):
    assert can_change_answers(path)


def test_cli_prints_only_behavior_paths():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts/eval_lane_paths.py")],
        input="docs/SLACK.md\nsre_agent/agent.py\n\ntests/test_x.py\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.split() == ["sre_agent/agent.py"]


def test_docs_only_change_prints_nothing():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts/eval_lane_paths.py")],
        input="README.md\ndocs/SLACK.md\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == ""
