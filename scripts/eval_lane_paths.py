"""Which changed files can change what the agent answers (evals.yml, merge queue).

Reads changed paths, one per line, on stdin and prints the ones that CAN
change an answer. An empty output means the merge queue may skip the live
model gates for this change.

The rule is an allowlist of what cannot: anything not matched below counts as
behavior, so a new directory or file type runs the live gates until someone
decides otherwise. Standard library only: the workflow runs this before
installing anything.
"""

from __future__ import annotations

import sys
from fnmatch import fnmatch

# Paths that cannot change the agent's answers or the gates' verdicts.
NO_BEHAVIOR = (
    "*.md",  # documentation (markdown under sre_agent/ is not: see below)
    "docs/*",
    "LICENSE",
    "tests/*",  # unit tests; eval fixtures live under sre_agent/evals/
    ".github/ISSUE_TEMPLATE/*",
    ".github/dependabot.yml",
    ".github/workflows/*",  # except evals.yml, below
    "sre_agent/slack/*",  # Slack chat only; the live gates never run it
    "Dockerfile*",
    ".dockerignore",
    ".gitignore",
)

# Always behavior, even when a pattern above matches.
ALWAYS_BEHAVIOR = (
    ".github/workflows/evals.yml",  # the gates themselves
    "sre_agent/*.md",  # markdown in the package may be loaded as a prompt
    "sre_agent/skills/*",  # skill.md files are prompts
    "sre_agent/evals/*",  # fixtures, baselines, judges
)


def can_change_answers(path: str) -> bool:
    path = path.strip()
    if not path:
        return False
    if any(fnmatch(path, p) for p in ALWAYS_BEHAVIOR):
        return True
    return not any(fnmatch(path, p) for p in NO_BEHAVIOR)


def main() -> int:
    for line in sys.stdin:
        if can_change_answers(line):
            print(line.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
