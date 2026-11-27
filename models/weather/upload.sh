#!/usr/bin/env bash
# Upload the weather model artifact and its eval to GCS (AGENTS.md section 10).
# Not run automatically: the orchestrator runs it once the artifact is accepted.
#
#   models/weather/upload.sh [VERSION]        # default VERSION=1
#
# Layout:  gs://${GCP_PROJECT:-skycheck-i4-4311}-skycheck/models/weather-vN/<files>
#          gs://${GCP_PROJECT:-skycheck-i4-4311}-skycheck/evals/weather.json
# Objects are never overwritten (-n): a new model gets a new version number.
set -euo pipefail

VERSION="${1:-1}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BUCKET="gs://${GCP_PROJECT:-skycheck-i4-4311}-skycheck"
STEM="weather-v${VERSION}"
ART="${ROOT}/models/artifacts"

shopt -s nullglob
files=("${ART}/${STEM}".*)
if [[ ${#files[@]} -eq 0 || ! -f "${ART}/${STEM}.meta.json" ]]; then
  echo "no artifact ${ART}/${STEM}.* (run: uv run --project services/api python -m models.weather.train)" >&2
  exit 1
fi

gcloud storage cp -n "${files[@]}" "${BUCKET}/models/${STEM}/"
gcloud storage cp "${ROOT}/evals/results/weather.json" "${BUCKET}/evals/weather.json"
echo "uploaded ${#files[@]} files to ${BUCKET}/models/${STEM}/"
