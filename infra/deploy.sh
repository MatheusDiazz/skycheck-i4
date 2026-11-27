#!/usr/bin/env bash
# Build and deploy SkyCheck: image -> Cloud Run api/worker -> recorder job -> Scheduler -> Firebase Hosting.
# Idempotent: re-running updates in place.
#
#   GCP_PROJECT=my-proj ./infra/deploy.sh --dry-run
#   GCP_PROJECT=my-proj ./infra/deploy.sh [--only image,services,job,scheduler,web]
#                                         [--image URI] [--judging] [--with-sql]
#
#   --only LIST   comma list of steps (default: all). image, services, job, scheduler, web
#   --image URI   use an existing image instead of building (Cloud Build does this)
#   --judging     api min-instances=1 (costs money while it is on; undo with a normal deploy)
#   --with-sql    attach Cloud SQL skycheck-pg to api, worker and recorder (bootstrap.sh --with-sql first)
#
# Decisions are safety evidence and must survive restarts, so a deploy of the services needs
# --with-sql, and the database-url secret must have a version (otherwise the deploy FAILS).
# ALLOW_EPHEMERAL_DB=1 deploys without SQL (a per-instance SQLite file; decisions are lost on
# restart and differ between instances) for a throwaway demo only; the apps refuse to start
# on Cloud Run with a SQLite DATABASE_URL unless that flag reaches them.
#
# A human must approve the first real run: it deploys services, one of them PUBLIC (skycheck-api).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
ONLY="image,services,job,scheduler,web"
IMAGE=""
JUDGING=0
WITH_SQL=0

usage() { sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --only) ONLY="${2:?--only needs a value}"; shift ;;
    --image) IMAGE="${2:?--image needs a value}"; shift ;;
    --judging) JUDGING=1 ;;
    --with-sql) WITH_SQL=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown flag: $1" >&2; usage; exit 2 ;;
  esac
  shift
done

# shellcheck source=infra/lib.sh
source "$HERE/lib.sh"
[[ "$DRY_RUN" == "1" ]] || require_gcloud
want() { [[ ",$ONLY," == *",$1,"* ]]; }
if want services && [[ "$WITH_SQL" != "1" && "${ALLOW_EPHEMERAL_DB:-0}" != "1" ]]; then
  die "refusing to deploy the services without Cloud SQL: decisions would be lost on restart. Pass --with-sql, or set ALLOW_EPHEMERAL_DB=1 for a throwaway demo."
fi

REGISTRY="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/${AR_REPO}"
SOURCE_MODE="${SKYCHECK_SOURCE:-live}"
say "== SkyCheck deploy: project=$GCP_PROJECT region=$GCP_REGION steps=$ONLY dry_run=$DRY_RUN judging=$JUDGING sql=$WITH_SQL"

# ---------------------------------------------------------------- image
if want image && [[ -z "$IMAGE" ]]; then
  say "-- Artifact Registry repo + Cloud Build"
  if exists gcloud artifacts repositories describe "$AR_REPO" --location="$GCP_REGION" --project="$GCP_PROJECT"; then
    say "repo $AR_REPO exists"
  else
    run gcloud artifacts repositories create "$AR_REPO" --repository-format=docker \
      --location="$GCP_REGION" --project="$GCP_PROJECT" --description="SkyCheck images"
  fi
  TAG="$(date -u +%Y%m%d%H%M%S)-$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo nogit)"
  IMAGE="${REGISTRY}/skycheck:${TAG}"
  # Build context = repo root (the image needs data/corridor); config lives in infra/.
  run gcloud builds submit "$ROOT" --project="$GCP_PROJECT" \
    --config="$HERE/cloudbuild-image.yaml" --substitutions="_IMAGE=${IMAGE}"
fi
if [[ -z "$IMAGE" ]] && { want services || want job; }; then
  die "no image: pass --image URI, or include the 'image' step"
fi

# ---------------------------------------------------------------- shared deploy args
# Pin each secret to its latest version number at deploy time (values are read at instance start).
# The public api only gets the secrets in API_SECRET_IDS; worker and recorder get all of them.
build_secret_args() { # role: api|worker
  local role="$1" out="" pair secret envname ver
  for pair in "${SECRETS[@]}"; do
    secret="${pair%%:*}"
    envname="${pair#*:}"
    if [[ "$role" == "api" ]] && ! api_may_read "$secret"; then continue; fi
    if [[ "$secret" == "database-url" && "$WITH_SQL" != "1" ]]; then
      continue # ephemeral demo: no Cloud SQL attached, so do not mount a URL that cannot connect
    fi
    ver="$(secret_latest_version "$secret")"
    if [[ -z "$ver" && "$secret" == "database-url" ]]; then
      die "secret database-url has no version for $role: decisions need the database (run infra/bootstrap.sh --with-sql)"
    fi
    if [[ -z "$ver" ]]; then
      warn "secret $secret has no version; not mounting $envname for $role"
      continue
    fi
    out+="${out:+,}${envname}=${secret}:${ver}"
  done
  printf '%s' "$out"
}
API_SECRET_ARGS=""
WORKER_SECRET_ARGS=""
if want services || want job; then
  API_SECRET_ARGS="$(build_secret_args api)"
  WORKER_SECRET_ARGS="$(build_secret_args worker)"
fi

COMMON_ENV="GCP_PROJECT=${GCP_PROJECT},GCP_REGION=${GCP_REGION},GCS_BUCKET=${BUCKET},SKYCHECK_SOURCE=${SOURCE_MODE},LLM_PROVIDER=gemini,DATA_DIR=/app/data,SKYCHECK_STORE=gcs"
SQL_ARGS=()
if [[ "$WITH_SQL" != "1" ]]; then
  COMMON_ENV+=",ALLOW_EPHEMERAL_DB=1"
fi
if [[ "$WITH_SQL" == "1" ]]; then
  COMMON_ENV+=",CLOUDSQL_INSTANCE=${GCP_PROJECT}:${GCP_REGION}:${SQL_INSTANCE}"
  SQL_ARGS=(--add-cloudsql-instances="${GCP_PROJECT}:${GCP_REGION}:${SQL_INSTANCE}")
fi
# --set-secrets REPLACES the whole mount list, so the public api can never keep an OPENSKY_*
# secret from an earlier deploy. With nothing to mount, clear instead.
API_SECRET_FLAG=(--clear-secrets)
[[ -n "$API_SECRET_ARGS" ]] && API_SECRET_FLAG=(--set-secrets="$API_SECRET_ARGS")
WORKER_SECRET_FLAG=(--clear-secrets)
[[ -n "$WORKER_SECRET_ARGS" ]] && WORKER_SECRET_FLAG=(--set-secrets="$WORKER_SECRET_ARGS")

service_url() {
  if [[ "$DRY_RUN" == "1" ]]; then printf 'https://%s-HASH-ue.a.run.app' "$1"; return 0; fi
  gcloud run services describe "$1" --region="$GCP_REGION" --project="$GCP_PROJECT" --format='value(status.url)'
}

# ---------------------------------------------------------------- Cloud Run services
if want services; then
  say "-- Cloud Run: $API_SVC (PUBLIC)"
  API_MIN=0
  [[ "$JUDGING" == "1" ]] && API_MIN=1
  run gcloud run deploy "$API_SVC" --image="$IMAGE" --project="$GCP_PROJECT" --region="$GCP_REGION" \
    --service-account="$API_SA" --allow-unauthenticated \
    --memory=512Mi --min-instances="$API_MIN" --max-instances=5 --timeout=60 \
    --update-env-vars="SKYCHECK_ROLE=api,${COMMON_ENV}" \
    ${API_SECRET_FLAG[@]+"${API_SECRET_FLAG[@]}"} ${SQL_ARGS[@]+"${SQL_ARGS[@]}"}

  say "-- Cloud Run: $WORKER_SVC (PRIVATE)"
  run gcloud run deploy "$WORKER_SVC" --image="$IMAGE" --project="$GCP_PROJECT" --region="$GCP_REGION" \
    --service-account="$WORKER_SA" --no-allow-unauthenticated \
    --memory=1Gi --timeout=300 --min-instances=0 --max-instances=1 --concurrency=1 \
    --update-env-vars="SKYCHECK_ROLE=worker,${COMMON_ENV}" \
    ${WORKER_SECRET_FLAG[@]+"${WORKER_SECRET_FLAG[@]}"} ${SQL_ARGS[@]+"${SQL_ARGS[@]}"}

  say "-- invoker: only $SCHEDULER_SA may call $WORKER_SVC"
  run gcloud run services add-iam-policy-binding "$WORKER_SVC" --project="$GCP_PROJECT" \
    --region="$GCP_REGION" --member="serviceAccount:$SCHEDULER_SA" --role=roles/run.invoker
fi

# ---------------------------------------------------------------- recorder job
if want job; then
  say "-- Cloud Run job: $RECORDER_JOB (task timeout 15m)"
  run gcloud run jobs deploy "$RECORDER_JOB" --image="$IMAGE" --project="$GCP_PROJECT" \
    --region="$GCP_REGION" --service-account="$WORKER_SA" --tasks=1 --max-retries=0 \
    --task-timeout=15m --memory=512Mi \
    --command=python \
    --args="-m,skycheck.ingest.recorder,--duration,600,--traffic-interval,60,--weather-interval,300,--out,gs://${BUCKET}/recordings" \
    --update-env-vars="SKYCHECK_ROLE=worker,${COMMON_ENV}" \
    ${WORKER_SECRET_FLAG[@]+"${WORKER_SECRET_FLAG[@]}"}
  run gcloud run jobs add-iam-policy-binding "$RECORDER_JOB" --project="$GCP_PROJECT" \
    --region="$GCP_REGION" --member="serviceAccount:$SCHEDULER_SA" --role=roles/run.invoker
fi

# ---------------------------------------------------------------- Cloud Scheduler
upsert_scheduler() { # name, then the flags shared by create/update
  local name="$1"
  shift
  local verb=create
  if exists gcloud scheduler jobs describe "$name" --location="$GCP_REGION" --project="$GCP_PROJECT"; then
    verb=update
  fi
  run gcloud scheduler jobs "$verb" http "$name" --location="$GCP_REGION" --project="$GCP_PROJECT" "$@"
}

if want scheduler; then
  WORKER_URL="$(service_url "$WORKER_SVC")"
  say "-- Cloud Scheduler skycheck-cycle -> POST ${WORKER_URL}/internal/cycle (OIDC)"
  upsert_scheduler skycheck-cycle --schedule="*/5 * * * *" --time-zone=Etc/UTC \
    --uri="${WORKER_URL}/internal/cycle" --http-method=POST --attempt-deadline=320s \
    --oidc-service-account-email="$SCHEDULER_SA" --oidc-token-audience="$WORKER_URL"

  say "-- Cloud Scheduler skycheck-recorder -> Cloud Run Admin API jobs:run (OAuth)"
  upsert_scheduler skycheck-recorder --schedule="*/10 * * * *" --time-zone=Etc/UTC \
    --uri="https://run.googleapis.com/v2/projects/${GCP_PROJECT}/locations/${GCP_REGION}/jobs/${RECORDER_JOB}:run" \
    --http-method=POST --message-body='{}' --attempt-deadline=60s \
    --oauth-service-account-email="$SCHEDULER_SA"
fi

# ---------------------------------------------------------------- web (Firebase Hosting)
if want web; then
  say "-- web: build apps/web and deploy to Firebase Hosting"
  if [[ "$GCP_REGION" != "us-east1" ]]; then
    warn "firebase.json rewrites to region us-east1; edit it to match GCP_REGION=$GCP_REGION"
  fi
  if [[ ! -f "$ROOT/apps/web/package.json" ]]; then
    warn "apps/web/package.json not found yet; skipping web"
  else
    run pnpm --dir "$ROOT/apps/web" install --frozen-lockfile
    run pnpm --dir "$ROOT/apps/web" build
    (cd "$ROOT" && run firebase deploy --only hosting --project "$GCP_PROJECT")
  fi
fi

# ---------------------------------------------------------------- summary
say ""
say "== done"
if want services || want scheduler; then
  say "api    : $(service_url "$API_SVC")"
  say "worker : $(service_url "$WORKER_SVC")   (private; unauthenticated calls must return 403)"
fi
say "web    : https://${GCP_PROJECT}.web.app"
say "check  : curl -s https://${GCP_PROJECT}.web.app/api/corridor | head -c 300"
say "check  : gcloud scheduler jobs describe skycheck-cycle --location=$GCP_REGION --project=$GCP_PROJECT --format='value(status.lastAttemptTime,status.code)'"
