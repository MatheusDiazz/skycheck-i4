#!/usr/bin/env bash
# Shared helpers for infra/*.sh. Source it; do not run it.
# shellcheck shell=bash disable=SC2034

DRY_RUN="${DRY_RUN:-0}"

: "${GCP_PROJECT:?Set GCP_PROJECT (the Google Cloud project id)}"
GCP_REGION="${GCP_REGION:-us-east1}"

# Resource names (single source of truth for all scripts).
BUCKET="${GCP_PROJECT}-skycheck"
AR_REPO="skycheck"
API_SVC="skycheck-api"
WORKER_SVC="skycheck-worker"
RECORDER_JOB="skycheck-recorder"
SQL_INSTANCE="skycheck-pg"
RUNTIME_SA_NAME="skycheck-runtime"
SCHEDULER_SA_NAME="skycheck-scheduler"
BUILD_SA_NAME="skycheck-build"
RUNTIME_SA="${RUNTIME_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
BUILD_SA="${BUILD_SA_NAME}@${GCP_PROJECT}.iam.gserviceaccount.com"
# secret id -> env var name inside the container
SECRETS=(
  "gemini-api-key:GEMINI_API_KEY"
  "opensky-client-id:OPENSKY_CLIENT_ID"
  "opensky-client-secret:OPENSKY_CLIENT_SECRET"
  "database-url:DATABASE_URL"
)

say() { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# Print a command, then run it unless --dry-run.
run() {
  printf '+ %s\n' "$(printf '%q ' "$@")"
  if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
  "$@"
}

# Like run, but prints DISPLAY instead of the real argv (for commands whose args hold a secret).
run_masked() {
  local display="$1"
  shift
  printf '+ %s\n' "$display"
  if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
  "$@"
}

# Run a read-only check quietly. In --dry-run nothing is queried: report "does not exist"
# so the plan shows every create step. Returns the command's exit status.
exists() {
  if [[ "$DRY_RUN" == "1" ]]; then return 1; fi
  "$@" >/dev/null 2>&1
}

# Latest enabled version number of a secret (empty if none). Read-only.
secret_latest_version() {
  if [[ "$DRY_RUN" == "1" ]]; then printf '1'; return 0; fi
  local name
  name="$(gcloud secrets versions describe latest --secret="$1" --project="$GCP_PROJECT" \
    --format='value(name)' 2>/dev/null || true)"
  printf '%s' "${name##*/}"
}

require_gcloud() {
  command -v gcloud >/dev/null 2>&1 || die "gcloud not found (add /opt/homebrew/share/google-cloud-sdk/bin to PATH)"
}

parse_common_flag() {
  # usage: parse_common_flag "$arg" ; returns 0 if consumed
  case "$1" in
    --dry-run) DRY_RUN=1; return 0 ;;
  esac
  return 1
}
