"""A failed nightly opens one issue, then comments on it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(("open_issue", "verb"), [("", "create"), ("41", "comment 41")])
def test_opens_one_issue_then_comments(tmp_path, open_issue, verb):
    gh = tmp_path / "gh"
    log = tmp_path / "calls"
    gh.write_text(f'#!/bin/sh\necho "$*" >> {log}\n[ "$2" = list ] && echo "{open_issue}"\nexit 0\n')
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TITLE": "The View Render Eval is failing",
        "WORKFLOW": "View Render Eval",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "PulseSRE/pulse-agent",
        "GITHUB_RUN_ID": "7",
        "GITHUB_SHA": "0123456789",
        "GITHUB_EVENT_NAME": "schedule",
    }
    subprocess.run(["bash", str(ROOT / "scripts/report_scheduled_failure.sh")], env=env, check=True)
    calls = log.read_text()
    assert f"issue {verb}" in calls
    assert "actions/runs/7" in calls
    assert "`View Render Eval` run failed" in calls


@pytest.mark.parametrize("workflow", ["evals.yml", "view-render-eval.yml"])
def test_scheduled_evals_report_their_failures(workflow):
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())["jobs"]
    job = jobs["notify-on-scheduled-failure"]
    assert "schedule" in job["if"]
    assert job["permissions"]["issues"] == "write"
    assert any("report_scheduled_failure.sh" in step.get("run", "") for step in job["steps"])
