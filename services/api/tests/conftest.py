"""Keep every test off the developer's real database and the network."""

import os
from collections.abc import Iterator
from typing import Any

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _offline_llm(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test uses the mock provider; building a REAL Gemini client fails the test unless
    it is marked `network` (CI never calls the real API)."""
    from skycheck.config import get_settings
    from skycheck.llm import gemini

    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()
    if request.node.get_closest_marker("network") is None:
        original = gemini.GeminiProvider.generate_structured

        def guarded(self: Any, *args: Any, **kw: Any) -> Any:
            if type(self._client).__module__.startswith("google.genai"):
                pytest.fail("a test called the real Gemini API; mark it @pytest.mark.network")
            return original(self, *args, **kw)

        monkeypatch.setattr(gemini.GeminiProvider, "generate_structured", guarded)
    yield
    get_settings.cache_clear()
