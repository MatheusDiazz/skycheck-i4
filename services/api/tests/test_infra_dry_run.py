"""infra/deploy.sh --dry-run: the plan must keep OpenSky secrets off the public API."""

from __future__ import annotations

import shlex
import shutil
import subprocess

import pytest

from skycheck.config import REPO_ROOT

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def deploy(*extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [
            "bash",
            str(REPO_ROOT / "infra" / "deploy.sh"),
            "--dry-run",
            "--only",
            "services,scheduler",
            "--image",
            "img:test",
            *extra,
        ],
        env={"GCP_PROJECT": "demo-proj", "PATH": "/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
    )


def plan() -> list[list[str]]:
    r = deploy("--with-sql")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    return [shlex.split(line[2:]) for line in out.splitlines() if line.startswith("+ ")]


def cmd(plan_: list[list[str]], *needles: str) -> list[str]:
    hits = [c for c in plan_ if all(n in c for n in needles)]
    assert len(hits) == 1, (needles, hits)
    return hits[0]


def flag(command: list[str], name: str) -> str:
    return next(a.split("=", 1)[1] for a in command if a.startswith(f"{name}="))


def test_api_mounts_only_gemini_and_database_secrets() -> None:
    api = cmd(plan(), "deploy", "skycheck-api")
    secrets = flag(api, "--set-secrets")
    assert {s.split("=")[0] for s in secrets.split(",")} == {"GEMINI_API_KEY", "DATABASE_URL"}
    assert "OPENSKY" not in " ".join(api)
    assert not any(a.startswith("--update-secrets") for a in api)


def test_worker_gets_opensky_secrets() -> None:
    worker = cmd(plan(), "deploy", "skycheck-worker")
    assert "OPENSKY_CLIENT_ID" in flag(worker, "--set-secrets")


def test_both_services_use_the_gcs_cycle_store() -> None:
    for svc in ("skycheck-api", "skycheck-worker"):
        assert "SKYCHECK_STORE=gcs" in flag(cmd(plan(), "deploy", svc), "--update-env-vars").split(
            ","
        )


def test_scheduler_calls_worker_cycle_with_oidc_and_only_it_is_invokable() -> None:
    p = plan()
    job = cmd(p, "scheduler", "skycheck-cycle")
    assert flag(job, "--schedule") == "*/5 * * * *"
    assert flag(job, "--uri").endswith("/internal/cycle") and "skycheck-worker" in flag(
        job, "--uri"
    )
    assert flag(job, "--oidc-token-audience") == flag(job, "--uri").removesuffix("/internal/cycle")
    assert flag(job, "--oidc-service-account-email").startswith("skycheck-scheduler@")
    bindings = [c for c in p if "add-iam-policy-binding" in c and "--role=roles/run.invoker" in c]
    assert [b[b.index("add-iam-policy-binding") + 1] for b in bindings] == ["skycheck-worker"]


def test_bootstrap_writes_database_url_secret_with_the_sql_user() -> None:
    out = subprocess.run(  # noqa: S603
        ["bash", str(REPO_ROOT / "infra" / "bootstrap.sh"), "--dry-run", "--with-sql"],
        env={"GCP_PROJECT": "demo-proj", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    lines = [ln for ln in out.splitlines() if ln.startswith("+ ")]
    user = next(i for i, ln in enumerate(lines) if "sqladmin v1" in ln and "/users" in ln)
    version = max(i for i, ln in enumerate(lines) if "versions add database-url" in ln)
    assert user < version  # the secret version is written after the user's password is set
    assert "postgresql" not in out  # the URL (with the password) is never printed


def test_api_bucket_writes_are_limited_to_the_replay_selection() -> None:
    out = subprocess.run(  # noqa: S603
        ["bash", str(REPO_ROOT / "infra" / "bootstrap.sh"), "--dry-run"],
        env={"GCP_PROJECT": "demo-proj", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    commands = [shlex.split(line[2:]) for line in out.splitlines() if line.startswith("+ ")]
    binding = cmd(
        commands,
        "gs://demo-proj-skycheck",
        "--member=serviceAccount:skycheck-api@demo-proj.iam.gserviceaccount.com",
        "--role=roles/storage.objectUser",
    )
    assert flag(binding, "--condition") == (
        "title=skycheck-api-replay-settings,"
        "expression=resource.name == 'projects/_/buckets/demo-proj-skycheck/"
        "objects/cycles/replay.json'"
    )


def test_image_ships_weather_model_and_demo_day_pack() -> None:
    api = REPO_ROOT / "services" / "api"
    dockerfile = (api / "Dockerfile").read_text()
    assert "COPY models/artifacts /app/models/artifacts" in dockerfile
    assert "COPY data/fixtures /app/data/fixtures" in dockerfile  # includes demo-day
    for name in (".dockerignore", "Dockerfile.dockerignore"):
        assert "!models/artifacts/weather-v1*" in (api / name).read_text()
    assert "!models/artifacts/weather-v1*" in (REPO_ROOT / ".gcloudignore").read_text()


def test_deploy_fails_when_database_url_secret_has_no_version() -> None:
    r = deploy("--with-sql", env={"DRY_RUN_MISSING_SECRETS": "database-url"})
    assert r.returncode != 0
    assert "database-url has no version" in r.stderr
    assert "gcloud run deploy" not in r.stdout.replace("'", "")  # nothing was deployed


def test_deploy_without_sql_needs_an_explicit_flag() -> None:
    r = deploy()
    assert r.returncode != 0 and "without Cloud SQL" in r.stderr
    ok = deploy(env={"ALLOW_EPHEMERAL_DB": "1"})
    assert ok.returncode == 0, ok.stderr
    lines = [shlex.split(ln[2:]) for ln in ok.stdout.splitlines() if ln.startswith("+ ")]
    api = cmd(lines, "deploy", "skycheck-api")
    assert "ALLOW_EPHEMERAL_DB=1" in flag(api, "--update-env-vars").split(",")
    assert "DATABASE_URL" not in flag(api, "--set-secrets")
    sql_plan = plan()
    assert "ALLOW_EPHEMERAL_DB=1" not in " ".join(cmd(sql_plan, "deploy", "skycheck-api"))
