"""infra/deploy.sh --dry-run: the plan must keep OpenSky secrets off the public API."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from skycheck.config import REPO_ROOT

# Windows' System32 bash is a WSL launcher and cannot run a native Windows
# script path. Prefer Git for Windows' Bash when that distribution is installed.
BASH = shutil.which("bash")
if os.name == "nt" and (git := shutil.which("git")):
    git_bash = Path(git).resolve().parents[1] / "bin" / "bash.exe"
    if git_bash.is_file():
        BASH = str(git_bash)
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def plan(*extra: str, env: dict[str, str] | None = None) -> list[list[str]]:
    out = subprocess.run(  # noqa: S603
        [
            BASH or "bash",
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
        check=True,
    ).stdout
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


def envs(command: list[str]) -> dict[str, str]:
    return dict(kv.split("=", 1) for kv in flag(command, "--update-env-vars").split(","))


def test_pinned_secret_versions_and_adsblol_is_worker_only() -> None:
    p = plan()
    api = flag(cmd(p, "deploy", "skycheck-api"), "--set-secrets")
    worker = flag(cmd(p, "deploy", "skycheck-worker"), "--set-secrets")
    assert "GEMINI_API_KEY=gemini-api-key:1" in api.split(",")
    for pair in (api + "," + worker).split(","):
        assert pair.rsplit(":", 1)[1].isdigit(), pair  # never ":latest"
    assert "ADSBLOL_API_KEY" in worker
    assert "ADSBLOL" not in api


def test_deploys_default_to_replay_and_pass_replay_date() -> None:
    for svc in ("skycheck-api", "skycheck-worker"):
        assert envs(cmd(plan(), "deploy", svc))["SKYCHECK_SOURCE"] == "replay"
    pinned = plan(env={"SKYCHECK_REPLAY_DATE": "2026-06-14"})
    for svc in ("skycheck-api", "skycheck-worker"):
        assert envs(cmd(pinned, "deploy", svc))["SKYCHECK_REPLAY_DATE"] == "2026-06-14"
    live = plan(env={"SKYCHECK_SOURCE": "live"})
    assert envs(cmd(live, "deploy", "skycheck-worker"))["SKYCHECK_SOURCE"] == "live"


def test_worker_is_private_with_timeout_and_api_is_public() -> None:
    p = plan()
    worker = cmd(p, "deploy", "skycheck-worker")
    assert "--no-allow-unauthenticated" in worker and "--allow-unauthenticated" not in worker
    assert "--timeout=300" in worker and "--memory=1Gi" in worker
    assert "--allow-unauthenticated" in cmd(p, "deploy", "skycheck-api")


def test_min_instances_only_when_judging() -> None:
    assert "--min-instances=0" in cmd(plan(), "deploy", "skycheck-api")
    assert "--min-instances=1" in cmd(plan("--judging"), "deploy", "skycheck-api")
    assert "--min-instances=0" in cmd(plan("--judging"), "deploy", "skycheck-worker")


def test_with_sql_attaches_cloudsql_and_sets_connector_env() -> None:
    p = plan("--with-sql")
    for svc in ("skycheck-api", "skycheck-worker"):
        c = cmd(p, "deploy", svc)
        assert "--add-cloudsql-instances=demo-proj:us-east1:skycheck-pg" in c
        assert envs(c)["CLOUDSQL_INSTANCE"] == "demo-proj:us-east1:skycheck-pg"
    assert not any(a.startswith("--add-cloudsql") for a in cmd(plan(), "deploy", "skycheck-api"))


def test_firebase_rewrites_api_to_cloud_run_then_spa_fallback() -> None:
    import json

    rewrites = json.loads((REPO_ROOT / "firebase.json").read_text())["hosting"]["rewrites"]
    assert rewrites[0] == {
        "source": "/api/**",
        "run": {"serviceId": "skycheck-api", "region": "us-east1"},
    }
    assert rewrites[-1] == {"source": "**", "destination": "/index.html"}


def test_bootstrap_syncs_sql_user_and_database_url() -> None:
    out = subprocess.run(  # noqa: S603
        [BASH or "bash", str(REPO_ROOT / "infra" / "bootstrap.sh"), "--dry-run", "--with-sql"],
        env={"GCP_PROJECT": "demo-proj", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    lines = out.splitlines()
    user = next(i for i, ln in enumerate(lines) if "curl -K - POST" in ln)
    assert "add_secret_version" not in out and "demo-proj" in out
    assert "gcloud secrets versions add database-url" in lines[user + 1]
    assert "pg8000://" not in out  # the URL (and password) is never printed
