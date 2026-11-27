"""One-page decision report (PDF) for `GET /api/flights/{id}/report.pdf?decision_id=`.

Everything printed comes from the stored Decision row (who, when, action, reason, the full
snapshot the dispatcher saw), never from today's data, so the page is a faithful record of that
moment (safety rule 7). The page carries the prototype banner and the SIM tag (rule 8) and a
line that says whether the SHA-256 of the stored snapshot, recomputed now, still matches the
hash stored with the decision. A tampered row still renders, with "NO - MISMATCH".

The PDF is written uncompressed (one small page): the text stays searchable and tests can read
it. Core PDF fonts are Latin-1, so other characters are replaced before drawing. It is always
ONE page: long lists are truncated with "... N more" and nothing flows onto a second page.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fpdf import FPDF

from skycheck.contracts import Decision, Fact
from skycheck.hashing import sha256_of
from skycheck.store.repo import alternative_consistent

BANNER = "PROTOTYPE - NOT FOR REAL FLIGHT DECISIONS - SIMULATED FLIGHT (SIM)"
MAX_SOURCES = 10
MAX_STATUSES = 6
MAX_SENTENCES = 6
MAX_FACTS = 8
MAX_LINE = 230
_REPLACE = {
    "—": "-",
    "–": "-",
    "−": "-",
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "≤": "<=",
    "≥": ">=",
    "→": "->",
    "…": "...",
    " ": " ",
}


def _t(text: str) -> str:
    for old, new in _REPLACE.items():
        text = text.replace(old, new)
    return text.encode("latin-1", "replace").decode("latin-1")


def _cut(text: str, limit: int = MAX_LINE) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _z(t: datetime) -> str:
    return f"{t.astimezone(UTC):%Y-%m-%d %H:%M:%S}Z"


def _local(t: datetime) -> str:
    try:
        return f"{t.astimezone(ZoneInfo('America/New_York')):%Y-%m-%d %H:%M %Z}"
    except ZoneInfoNotFoundError:  # tz database missing: say so rather than guess an offset
        return "local time unavailable"


def sources_of(decision: Decision) -> list[Fact]:
    """Facts the briefing cites (all facts when the briefing fell back or is missing)."""
    snap = decision.snapshot
    facts = {f.id: f for f in snap.facts}
    briefing = snap.briefing
    if briefing is None or briefing.fallback or not briefing.sentences:
        return sorted(facts.values(), key=lambda f: f.id)
    cited = dict.fromkeys(fid for s in briefing.sentences for fid in s.fact_ids)
    return [facts[i] for i in cited if i in facts]


def render_report(decision: Decision, generated_at: datetime) -> bytes:
    """Always one page. The integrity block comes right after the decision so it can never be
    the part that is cut; anything that would overflow is clipped, not moved to a new page."""
    req = decision.request
    snap = decision.snapshot
    flight = snap.flight
    recomputed = sha256_of(snap)
    matches = recomputed == decision.snapshot_sha256
    consistent = alternative_consistent(req.alternative, snap)

    pdf = FPDF(format="A4", unit="mm")
    pdf.set_compression(False)
    pdf.set_auto_page_break(False)
    pdf.set_margins(12, 10, 12)
    pdf.add_page()
    width = pdf.w - pdf.l_margin - pdf.r_margin

    def line(text: str, size: float = 9, style: str = "", gap: float = 4.2) -> None:
        pdf.set_font("Helvetica", style, size)
        pdf.multi_cell(width, gap, _t(text), align="L", new_x="LMARGIN", new_y="NEXT")

    pdf.set_fill_color(255, 224, 130)
    pdf.set_font("Helvetica", "B", 9)
    pdf.cell(width, 7, _t(BANNER), fill=True, align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    line(f"SkyCheck I-4 decision report - {flight.id} [SIM]", 14, "B", 6.5)
    line(
        f"Route {flight.route_id}: {flight.origin} to {flight.destination}, departs "
        f"{_z(flight.departure_at)} ({_local(flight.departure_at)}), "
        f"{flight.cruise_mph:g} mph at {flight.cruise_alt_ft} ft. "
        f"Color shown to the dispatcher: {flight.status.upper()} (cycle {snap.cycle_id})."
    )
    pdf.ln(1)

    line("Decision", 11, "B", 5.5)
    line(f"Decision id: {decision.id}")
    line(f"Action: {req.action}    By: {req.user} ({req.role})")
    if req.confirmed_by:
        line(f"Confirmed by supervisor: {req.confirmed_by}")
    line(_cut(f"Reason: {req.reason or '(none)'}"))
    if req.hold_reason_code:
        line(f"Hold reason code: {req.hold_reason_code}")
    line(f"Decided at: {_z(decision.created_at)} ({_local(decision.created_at)})")
    pdf.ln(1)

    line("Integrity", 11, "B", 5.5)
    line(f"Snapshot SHA-256 (stored): {decision.snapshot_sha256}", 8, "", 4)
    line(f"Snapshot SHA-256 (recomputed): {recomputed}", 8, "", 4)
    line(
        "Recomputed hash matches: YES"
        if matches and consistent
        else "Recomputed hash matches: NO - MISMATCH"
        + ("" if consistent else " (alternative edited)"),
        9,
        "B",
    )
    pdf.ln(1)

    ev = snap.alternative
    if req.alternative is not None or ev is not None:
        line("Alternative approved", 11, "B", 5.5)
        if req.alternative is not None:
            alt = req.alternative
            line(
                f"Chosen: depart {_z(alt.departure_at)} ({_local(alt.departure_at)}) "
                f"to {alt.destination}"
            )
        if ev is not None:
            colors = ", ".join(f"{k} {v.upper()}" for k, v in ev.segment_colors.items())
            line(
                _cut(
                    f"Evaluated by the server at {_z(ev.evaluated_at)} (cycle {ev.cycle_id}): "
                    f"{ev.option.summary}. Segments: {colors}"
                ),
                8.5,
                "",
                4,
            )
            for t in ev.option.timings[:4]:
                line(f"  {t.segment_id}: {_z(t.enter_at)} to {_z(t.exit_at)}", 8, "", 3.8)
        pdf.ln(1)

    line("Segments at the flight's ETAs", 11, "B", 5.5)
    for st in snap.statuses[:MAX_STATUSES]:
        why = "; ".join(h.message for h in st.hits) or "no rule fired"
        line(
            _cut(f"{st.segment_id} {_z(st.valid_at)}: {st.color.upper()} - {why}", 160), 8.5, "", 4
        )
    if len(snap.statuses) > MAX_STATUSES:
        line(f"... {len(snap.statuses) - MAX_STATUSES} more segments in the stored snapshot", 8)
    pdf.ln(1)

    briefing = snap.briefing
    srcs = sources_of(decision)
    if briefing is not None and not briefing.fallback and briefing.sentences:
        line(f"Briefing as shown (model {briefing.model})", 11, "B", 5.5)
        for sent in briefing.sentences[:MAX_SENTENCES]:
            line(_cut(f"{sent.text} [{', '.join(sent.fact_ids)}]", 200), 8.5, "", 4)
        if len(briefing.sentences) > MAX_SENTENCES:
            line(f"... {len(briefing.sentences) - MAX_SENTENCES} more sentences", 8)
    else:
        reason = briefing.fallback_reason if briefing is not None else "no briefing"
        line(f"Fact list as shown (no written briefing: {reason})", 11, "B", 5.5)
        for f in srcs[:MAX_FACTS]:
            line(_cut(f"{f.id}: {f.text}", 160), 8.5, "", 4)
        if len(srcs) > MAX_FACTS:
            line(f"... {len(srcs) - MAX_FACTS} more facts", 8)
    pdf.ln(1)

    line("Sources", 11, "B", 5.5)
    for f in srcs[:MAX_SOURCES]:
        sim = " [SIM]" if f.sim else ""
        raw = f" raw_ref={f.raw_ref}" if f.raw_ref else ""
        line(_cut(f"{f.id}{sim} - {f.source}, observed {_z(f.observed_at)}{raw}", 170), 8, "", 3.8)
    if len(srcs) > MAX_SOURCES:
        line(f"... {len(srcs) - MAX_SOURCES} more facts in the stored snapshot", 8, "", 3.8)
    line(f"Report generated {_z(generated_at)}. Prototype; times UTC with local in brackets.", 7.5)
    return bytes(pdf.output())
