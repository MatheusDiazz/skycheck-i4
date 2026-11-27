"""PIREPs in the cycle (M8): feed records -> reader -> code-decided hits, views and facts.

``assess`` never raises: any failure is returned as ``PirepLayer.error`` and the cycle then
counts the ``pirep`` feed as failed, which is red NO_DATA on every segment (rule 2, ADR 0006).
It never returns "no hits" for a failure.

A PIREP observed at ``t0`` is judged once, at the cycle time ``now``. Its hits apply to a status
at time ``t`` only while ``t - t0 <= PIREP_MAX_AGE`` (:meth:`PirepLayer.hits_at`), so a report
ages out of the later horizons and ETAs instead of colouring them forever (ADR 0011). A hit can
only raise a status (rule 3).

The optional staged injection PIREP (``SKYCHECK_DEMO_INJECTION=1``) is built from
``data/fixtures/demo-injection/pirep.json`` and labelled staged/SIM in its raw payload and in its
view reason; it is never mixed into recorded data silently.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from skycheck.contracts import Fact, PirepView, RuleHit
from skycheck.core import thresholds as th
from skycheck.ingest.source import RawRecord
from skycheck.llm.pireps import (
    Reader,
    assess_pireps_with_facts,
    load_ident_coords,
    pirep_inputs_from_records,
)

LOG = logging.getLogger(__name__)
STAGED_PREFIX = "staged demo PIREP (SIM, not recorded data): "
STAGED_ID = "STAGED-DEMO-INJECTION"


@dataclass(frozen=True)
class PirepLayer:
    views: list[PirepView] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    hits: dict[str, list[RuleHit]] = field(default_factory=dict)
    observed_at: dict[str, datetime] = field(default_factory=dict)  # fact id -> observed_at
    error: str | None = None

    def hits_at(self, segment_id: str, t: datetime) -> list[RuleHit]:
        """Hits still in force at ``t`` (never older than PIREP_MAX_AGE at ``t``)."""
        limit = timedelta(minutes=th.PIREP_MAX_AGE.value)
        out: list[RuleHit] = []
        for h in self.hits.get(segment_id, []):
            obs = [self.observed_at[f] for f in h.fact_ids if f in self.observed_at]
            if not obs or len(obs) != len(h.fact_ids):
                # unknown evidence time: keep the hit (it can only raise; dropping would lower)
                out.append(h)
            elif t - max(obs) <= limit:
                out.append(h)
        return out


def staged_record(data_dir: Path, now: datetime) -> RawRecord:
    """The staged injection PIREP as a RawRecord, marked staged and SIM in its payload."""
    doc = json.loads((data_dir / "fixtures" / "demo-injection" / "pirep.json").read_text())
    observed = now - timedelta(minutes=int(doc["age_min"]))
    feature = {
        "type": "Feature",
        "properties": {
            "icaoId": "",
            "rawOb": doc["text"].format(hhmm=f"{observed:%H%M}"),
            "airepType": "PIREP",
            "obsTime": observed.isoformat(),
            "sim": True,
            "staged": True,
            "note": "STAGED DEMO PIREP - not recorded data",
        },
        "geometry": {"type": "Point", "coordinates": [doc["lon"], doc["lat"]]},
    }
    return RawRecord(
        feed="pirep",
        ref=f"pirep:{STAGED_ID}",
        observed_at=observed,
        payload=json.dumps(feature),
    )


def assess(
    records: list[RawRecord],
    lines: dict[str, list[tuple[float, float]]],
    now: datetime,
    reader: Reader,
    data_dir: Path,
) -> PirepLayer:
    """Never raises. ``error`` is set on any failure (the caller makes the feed red)."""
    try:
        inputs = pirep_inputs_from_records(records)
        a = assess_pireps_with_facts(
            inputs,
            lines,
            now,
            reader=reader,
            ident_coords=load_ident_coords(data_dir),
        )
        if a.reader_errors:
            # a fresh, nearby report could not be read (timeout, connection, quota ...): it may
            # have been a moderate-or-worse hazard. Unknown is red (rule 2): fail the feed.
            return PirepLayer(
                error=f"pirep: reader failed on {len(a.reader_errors)} relevant report(s)"
            )
        views = [
            v.model_copy(update={"reason": STAGED_PREFIX + v.reason, "sim": True})
            if v.id == STAGED_ID
            else v
            for v in a.views
        ]
        return PirepLayer(
            views=views,
            facts=a.facts,
            hits=a.hits,
            observed_at={f.id: f.observed_at for f in a.facts},
        )
    except Exception as exc:  # noqa: BLE001 - unknown PIREP state must not become "no PIREPs"
        LOG.exception("PIREP assessment failed")
        return PirepLayer(error=f"pirep: assessment failed ({type(exc).__name__})")
