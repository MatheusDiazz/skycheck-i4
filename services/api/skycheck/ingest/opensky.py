"""OpenSky Network states/all for the corridor bbox (docs/data-sources.md, Traffic).

Auth: OAuth2 client credentials when OPENSKY_CLIENT_ID/SECRET are set (about 4,000 credits/day,
30-minute tokens, cached and refreshed), otherwise anonymous (about 400 credits/day). This bbox
costs 1 credit per call. The remaining credits come back in `X-Rate-Limit-Remaining`; below
`CREDIT_RESERVE` we pause calling rather than burn the budget; the pause lasts Retry-After if
the response had one, else 1 h, then we try again. A 429 gates all calls until
Retry-After has passed.

Never returns an empty success: `states: null` (no aircraft at all in a busy Florida bbox) is
treated as a feed failure so traffic goes red NO_DATA instead of looking like "empty sky".
HTTP 429 gives `rate limited, retry after N s` (N from Retry-After or
X-Rate-Limit-Retry-After-Seconds); calls stay paused until then.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

import httpx

from skycheck.clock import Clock
from skycheck.ingest.aviationweather import BBOX, to_dt
from skycheck.ingest.http import HttpFetcher
from skycheck.ingest.raw import RawFetch, failed
from skycheck.ingest.source import FeedResult, RawRecord

LOG = logging.getLogger(__name__)

STATES_URL = "https://opensky-network.org/api/states/all"
AUTH_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
)
CREDIT_RESERVE = 5
CREDIT_BLOCK_DEFAULT = timedelta(hours=1)  # pause when low on credits and no Retry-After given
TOKEN_MARGIN = timedelta(minutes=2)
ANON_DAILY_CREDITS = 400
REGISTERED_DAILY_CREDITS = 4000


class OpenSkyClient:
    def __init__(
        self,
        client: httpx.Client,
        clock: Clock,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self._client = client
        self._clock = clock
        self._id = client_id or None
        self._secret = client_secret or None
        self._http = HttpFetcher(client, clock, name="opensky")
        self._token: str | None = None
        self._token_expires: datetime | None = None
        self.credits_remaining: int | None = None
        self._credit_blocked_until: datetime | None = None

    def _credit_wait(self) -> timedelta:
        """Retry-After from the last response if the server sent one, else CREDIT_BLOCK_DEFAULT."""
        for name in ("retry-after", "x-rate-limit-retry-after-seconds"):
            value = self._http.last_headers.get(name)
            if value is None:
                continue
            try:
                return timedelta(seconds=max(0.0, float(value)))
            except ValueError:
                continue
        return CREDIT_BLOCK_DEFAULT

    @property
    def authenticated(self) -> bool:
        return bool(self._id and self._secret)

    @property
    def daily_credits(self) -> int:
        return REGISTERED_DAILY_CREDITS if self.authenticated else ANON_DAILY_CREDITS

    def _bearer(self) -> tuple[str | None, str | None]:
        """(token, error). Cached until shortly before expiry."""
        if not self.authenticated:
            return None, None
        now = self._clock.now()
        if self._token and self._token_expires and now < self._token_expires - TOKEN_MARGIN:
            return self._token, None
        try:
            r = self._client.post(
                AUTH_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._id or "",
                    "client_secret": self._secret or "",
                },
            )
        except httpx.HTTPError as exc:
            return None, f"opensky: token request failed: {type(exc).__name__}"
        if r.status_code != 200:
            return None, f"opensky: token request HTTP {r.status_code}"
        try:
            body = r.json()
            self._token = str(body["access_token"])
            self._token_expires = now + timedelta(seconds=float(body.get("expires_in", 1800)))
        except (ValueError, KeyError, TypeError):
            return None, "opensky: token response malformed"
        return self._token, None

    def _rate_limited(self, raw: RawFetch, now: datetime) -> RawFetch:
        """A 429 (or the gate after one) is reported as "rate limited, retry after N s": never a
        crash, never an empty success (traffic then goes red NO_DATA downstream)."""
        until = self._http.blocked_until
        if raw.ok or until is None or until <= now:
            return raw
        if raw.http_status != 429 and "backing off after 429" not in (raw.error or ""):
            return raw
        wait = round((until - now).total_seconds())
        return failed("traffic", raw.url, now, f"rate limited, retry after {wait} s", 429)

    def fetch(self) -> RawFetch:
        now = self._clock.now()
        south, west, north, east = BBOX
        params: dict[str, str | int] = {
            "lamin": str(south),
            "lomin": str(west),
            "lamax": str(north),
            "lomax": str(east),
        }
        full = str(httpx.URL(STATES_URL, params=params))
        if self._credit_blocked_until is not None and now >= self._credit_blocked_until:
            LOG.info("opensky: credit block expired, trying again")
            self._credit_blocked_until = None
            self.credits_remaining = None
        if self._credit_blocked_until is not None:
            return failed(
                "traffic",
                full,
                now,
                f"opensky: credit budget exhausted ({self.credits_remaining} left)",
            )
        token, err = self._bearer()
        if err:
            return failed("traffic", full, now, err)
        headers = {"Authorization": f"Bearer {token}"} if token else None
        raw = self._http.get("traffic", STATES_URL, params, headers)
        if raw.http_status == 401 and token:
            self._token = None  # expired early: refresh once
            token, err = self._bearer()
            if err:
                return failed("traffic", full, now, err)
            raw = self._http.get(
                "traffic", STATES_URL, params, {"Authorization": f"Bearer {token}"}
            )
        raw = self._rate_limited(raw, now)
        remaining = self._http.last_headers.get("x-rate-limit-remaining")
        if remaining is not None:
            try:
                self.credits_remaining = int(remaining)
            except ValueError:
                LOG.warning("opensky: unreadable credit header %r", remaining)
            else:
                if self.credits_remaining <= CREDIT_RESERVE:
                    wait = self._credit_wait()
                    self._credit_blocked_until = now + wait
                    LOG.warning(
                        "opensky: %d credits left, pausing requests for %.0fs",
                        self.credits_remaining,
                        wait.total_seconds(),
                    )
        return raw


def parse_states(raw: RawFetch) -> FeedResult:
    def fail(msg: str) -> FeedResult:
        return FeedResult(feed="traffic", ok=False, fetched_at=raw.fetched_at, error=msg)

    if not raw.ok:
        return fail(raw.error or "fetch failed")
    try:
        data: Any = json.loads(raw.payload or "")
    except json.JSONDecodeError as exc:
        return fail(f"traffic: response is not JSON ({exc.msg})")
    if not isinstance(data, dict):
        return fail("traffic: expected a JSON object")
    snapshot = to_dt(data.get("time"))
    states = data.get("states")
    if snapshot is None:
        return fail("traffic: response has no valid snapshot time")
    if not isinstance(states, list) or not states:
        return fail("traffic: no aircraft returned for the corridor bbox (treated as a feed gap)")
    records: dict[str, RawRecord] = {}
    for s in states:
        if not isinstance(s, list) or len(s) < 17 or not isinstance(s[0], str):
            continue
        observed = to_dt(s[4]) or to_dt(s[3]) or snapshot
        ref = f"traffic:{s[0]}:{int(snapshot.timestamp())}"
        records.setdefault(
            ref, RawRecord("traffic", ref, observed, json.dumps(s, separators=(",", ":")))
        )
    if not records:
        return fail(f"traffic: {len(states)} state vectors, none parseable")
    if len(records) < len(states):
        LOG.warning("traffic: skipped %d malformed state vectors", len(states) - len(records))
    return FeedResult(
        feed="traffic", ok=True, fetched_at=raw.fetched_at, records=list(records.values())
    )
