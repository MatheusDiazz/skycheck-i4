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


def plan() -> list[list[str]]:
    out = subprocess.run(  # noqa: S603
        [
            BASH or "bash",
            str(REPO_ROOT / "infra" / "deploy.sh"),
            "--dry-run",
            "--only",
            "services,scheduler",
            "--image",
            "img:test",
        ],
        env={"GCP_PROJECT": "demo-proj", "PATH": "/usr/bin:/bin"},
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
