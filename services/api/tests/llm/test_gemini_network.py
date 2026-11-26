"""One real structured call to Gemini. Run with: uv run pytest -m network tests/llm -q"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from skycheck.config import Settings
from skycheck.llm.gemini import GeminiProvider

pytestmark = pytest.mark.network


class CityCount(BaseModel):
    city: str = Field(description="Name of the city")
    airports: int = Field(ge=0, description="Number of airports listed in the text")


def _settings_with_key() -> Settings | None:
    """Settings from env / repo .env; in a git worktree also try the main checkout's .env."""
    s = Settings()
    if s.gemini_api_key and s.gemini_api_key.get_secret_value():
        return s
    try:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path(__file__).parent,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    env = Path(common).parent / ".env"
    if env.is_file():
        s = Settings(_env_file=env)  # type: ignore[call-arg]
        if s.gemini_api_key and s.gemini_api_key.get_secret_value():
            return s
    return None


def test_real_structured_call(caplog: pytest.LogCaptureFixture) -> None:
    settings = _settings_with_key()
    if settings is None or settings.gemini_api_key is None:
        pytest.skip("GEMINI_API_KEY not set")
    caplog.set_level(logging.INFO, logger="skycheck.llm")
    provider = GeminiProvider(api_key=settings.gemini_api_key.get_secret_value())
    r = provider.generate_structured(
        prompt=(
            "Text: 'Lakeland has the airport KLAL.' "
            "Return the city and how many airports the text lists."
        ),
        schema=CityCount,
        model=settings.gemini_model_extract,
        prompt_version="smoke.v1",
    )
    print(
        f"\nmodel={r.model} api={r.api} latency_ms={r.latency_ms} "
        f"in={r.input_tokens} out={r.output_tokens} total={r.total_tokens}"
    )
    assert r.parsed.city.lower().startswith("lakeland")
    assert r.parsed.airports == 1
    assert r.model == settings.gemini_model_extract
    assert r.latency_ms > 0
