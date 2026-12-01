# Sourced by the CI steps that call a live model: picks the provider and sets
# up its credentials, or fails the step saying what is missing.
#
#   ANTHROPIC_API_KEY set  -> the Anthropic API. The Vertex variables are
#                             unset, because the agent picks Vertex whenever
#                             ANTHROPIC_VERTEX_PROJECT_ID is set.
#   else Vertex secrets    -> Vertex AI with the GCP_SA_KEY service account.
#   neither                -> the step fails: a live gate never passes without
#                             a model.
#
# Usage in a step:  . scripts/ci_model_credentials.sh "Live judged replay"
# shellcheck shell=bash

_gate="${1:-This step}"
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  unset ANTHROPIC_VERTEX_PROJECT_ID CLOUD_ML_REGION GCP_SA_KEY GOOGLE_APPLICATION_CREDENTIALS
  echo "Model provider: Anthropic API"
elif [ -n "${ANTHROPIC_VERTEX_PROJECT_ID:-}" ] && [ -n "${GCP_SA_KEY:-}" ]; then
  _sa_key="${RUNNER_TEMP:-/tmp}/gcp-sa-key.json"
  ( umask 077 && printf '%s' "$GCP_SA_KEY" > "$_sa_key" )
  # The step's EXIT trap (if any) runs after this one is replaced, so chain it.
  trap "rm -f '$_sa_key'; $(trap -p EXIT | sed -E "s/^trap -- '(.*)' EXIT$/\1/")" EXIT
  export GOOGLE_APPLICATION_CREDENTIALS="$_sa_key"
  unset GCP_SA_KEY
  echo "Model provider: Vertex AI"
else
  echo "::error::$_gate needs a live model, but no model credentials are configured."
  echo "Set the ANTHROPIC_API_KEY repository secret, or VERTEX_PROJECT_ID, VERTEX_REGION and GCP_SA_KEY."
  exit 1
fi
unset _gate _sa_key
