#!/usr/bin/env bash
# Delete everything SkyCheck created (run after the hackathon). DESTRUCTIVE.
#
#   GCP_PROJECT=my-proj ./infra/teardown.sh --dry-run
#   GCP_PROJECT=my-proj ./infra/teardown.sh [--keep-bucket]
#
# Asks you to type the project id before deleting anything. --keep-bucket keeps
# gs://PROJECT-skycheck (recordings, models) so you can download them first.
# Does not delete the project itself: for that run `gcloud projects delete PROJECT`.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KEEP_BUCKET=0

usage() { sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --keep-bucket) KEEP_BUCKET=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown flag: $arg" >&2; usage; exit 2 ;;
  esac
done

# shellcheck source=infra/lib.sh
source "$HERE/lib.sh"
[[ "$DRY_RUN" == "1" ]] || require_gcloud

say "== SkyCheck TEARDOWN: project=$GCP_PROJECT region=$GCP_REGION dry_run=$DRY_RUN keep_bucket=$KEEP_BUCKET"
if [[ "$DRY_RUN" != "1" ]]; then
  say "This permanently deletes the services, jobs, schedules, secrets, Cloud SQL instance, service accounts"
  [[ "$KEEP_BUCKET" == "1" ]] || say "and the bucket gs://$BUCKET with all recordings."
  read -rp "Type the project id ($GCP_PROJECT) to continue: " answer
  [[ "$answer" == "$GCP_PROJECT" ]] || die "confirmation did not match; nothing deleted"
fi

# Each step tolerates "not found" so the script can be re-run after a partial teardown.
del() {
  if ! run "$@"; then warn "failed or already gone (continuing): $1 $2 $3 $4"; fi
}

say "-- Cloud Scheduler"
for job in skycheck-cycle skycheck-recorder; do
  del gcloud scheduler jobs delete "$job" --location="$GCP_REGION" --project="$GCP_PROJECT" --quiet
done
say "-- Cloud Run"
for svc in "$API_SVC" "$WORKER_SVC"; do
  del gcloud run services delete "$svc" --region="$GCP_REGION" --project="$GCP_PROJECT" --quiet
done
del gcloud run jobs delete "$RECORDER_JOB" --region="$GCP_REGION" --project="$GCP_PROJECT" --quiet
say "-- Artifact Registry"
del gcloud artifacts repositories delete "$AR_REPO" --location="$GCP_REGION" --project="$GCP_PROJECT" --quiet
say "-- Cloud SQL (also stops its monthly cost)"
del gcloud sql instances delete "$SQL_INSTANCE" --project="$GCP_PROJECT" --quiet
say "-- secrets"
for pair in "${SECRETS[@]}"; do
  del gcloud secrets delete "${pair%%:*}" --project="$GCP_PROJECT" --quiet
done
if [[ "$KEEP_BUCKET" == "1" ]]; then
  say "-- bucket kept: gs://$BUCKET"
else
  say "-- bucket"
  del gcloud storage rm --recursive "gs://$BUCKET" --project="$GCP_PROJECT"
fi
say "-- IAM"
for sa in "$API_SA" "$WORKER_SA"; do
  del gcloud projects remove-iam-policy-binding "$GCP_PROJECT" \
    --member="serviceAccount:$sa" --role=roles/cloudsql.client --condition=None --quiet
done
for sa in "$API_SA" "$WORKER_SA" "$SCHEDULER_SA" "$BUILD_SA"; do
  del gcloud iam service-accounts delete "$sa" --project="$GCP_PROJECT" --quiet
done
say "-- Firebase Hosting (takes the site offline)"
del firebase hosting:disable --project "$GCP_PROJECT" --force

say "== teardown done. Also delete the Cloud Build trigger and 2nd-gen GitHub connection if you created them:"
say "   gcloud builds triggers delete skycheck-main --region=$GCP_REGION --project=$GCP_PROJECT"
say "   gcloud builds connections delete CONNECTION --region=$GCP_REGION --project=$GCP_PROJECT"
