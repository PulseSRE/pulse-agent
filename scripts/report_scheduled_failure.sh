#!/usr/bin/env bash
# Open an issue for a failed scheduled workflow, or comment on the open one.
#
# One issue per outage, not one per night: seven weeks of failures is one
# thread, rather than an issue a night that nobody reads.
# Needs TITLE, WORKFLOW and GH_TOKEN (issues: write), plus GitHub's own variables.
set -euo pipefail

RUN_URL="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
BODY=$(printf '%s\n' \
  "The \`$WORKFLOW\` run failed." \
  "" \
  "Run: $RUN_URL" \
  "Commit: \`${GITHUB_SHA:0:7}\`" \
  "" \
  "Event: $GITHUB_EVENT_NAME. No one is watching these runs by default." \
  "Close this issue once the run is green again; a later failure opens a new one.")

EXISTING=$(gh issue list --repo "$GITHUB_REPOSITORY" --state open \
  --search "\"$TITLE\" in:title" --json number --jq '.[0].number // empty')

if [ -n "$EXISTING" ]; then
  gh issue comment "$EXISTING" --repo "$GITHUB_REPOSITORY" --body "$BODY"
  echo "Commented on existing issue #$EXISTING"
else
  gh issue create --repo "$GITHUB_REPOSITORY" --title "$TITLE" --body "$BODY"
  echo "Opened a new failure issue"
fi
