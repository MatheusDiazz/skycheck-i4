"""One-page decision report (PDF) for `GET /api/flights/{id}/report.pdf?decision_id=`.

Everything printed comes from the stored Decision row (who, when, action, reason, the full
snapshot the dispatcher saw), never from today's data, so the page is a faithful record of that
moment (safety rule 7). The page carries the prototype banner and the SIM tag (rule 8) and a
block that says whether the SHA-256 of the stored snapshot, recomputed now, still matches the
hash stored with the decision. A tampered row still renders, with "NO - MISMATCH".

The PDF is written uncompressed (one small page): the text stays searchable and tests can read
it. Core PDF fonts are Latin-1, so other characters are replaced before drawing. It is always
one page. Overflow counts point to the stored snapshot, and long entries are explicitly shortened.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fpdf import FPDF
from fpdf.enums import MethodReturnValue

from skycheck.contracts import Decision, Fact
from skycheck.hashing import sha256_of
from skycheck.store.repo import alternative_consistent

BANNER = "PROTOTYPE - NOT FOR REAL FLIGHT DECISIONS - SIMULATED FLIGHT (SIM)"
MAX_SOURCES = 10
NUMBERED_SOURCES = 5
BRIEFING_BOTTOM = 211
MAX_STATUSES = 6
MAX_SENTENCES = 6
MAX_FACTS = 8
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
    """Render a bounded one-page summary and reserve space for integrity on every report."""
    req = decision.request
    snap = decision.snapshot
    flight = snap.flight
    recomputed = sha256_of(snap)
    consistent = alternative_consistent(req.alternative, snap)
    matches = recomputed == decision.snapshot_sha256 and consistent

    pdf = FPDF(format="A4", unit="mm")
    pdf.set_compression(False)
    pdf.set_auto_page_break(False)
    pdf.set_margins(13, 11, 13)
    pdf.set_title(_t(f"SkyCheck I-4 decision report - {flight.id} [SIM]"))
    pdf.add_page()
    left = pdf.l_margin
    width = pdf.epw

    ink = (21, 39, 55)
    secondary = (62, 81, 99)
    pale = (240, 245, 249)
    advisory = {
        "red": ("NO-GO", (131, 43, 36), (252, 237, 233)),
        "yellow": ("CAUTION", (111, 76, 0), (255, 244, 213)),
        "green": ("GO", (22, 95, 67), (230, 246, 237)),
    }

    def wrap(text: str, w: float, height: float) -> list[str]:
        return cast(
            list[str],
            pdf.multi_cell(w, height, _t(text), dry_run=True, output=MethodReturnValue.LINES),
        )

    def line(
        text: str,
        size: float = 9,
        style: str = "",
        height: float = 4,
        *,
        lines: int = 1,
        x: float = left,
        w: float = width,
        color: tuple[int, int, int] = ink,
    ) -> None:
        pdf.set_font("Helvetica", style, size)
        pdf.set_text_color(*color)
        pdf.set_x(x)
        wrapped = wrap(text, w, height)
        if len(wrapped) > lines:
            last = wrapped[lines - 1].rstrip()
            while pdf.get_string_width(last + "...") > w - 2 * pdf.c_margin:
                last = last[:-1]
            wrapped = [*wrapped[: lines - 1], last + "..."]
        for row in wrapped:
            pdf.set_x(x)
            pdf.cell(w, height, row, new_x="LMARGIN", new_y="NEXT")

    def section(title: str) -> None:
        pdf.ln(2)
        pdf.set_draw_color(214, 224, 233)
        pdf.line(left, pdf.y, left + width, pdf.y)
        pdf.ln(1.5)
        line(title, 10, "B", 5)

    label, status_color, status_bg = advisory[flight.status]
    pdf.set_fill_color(255, 241, 203)
    pdf.set_text_color(89, 59, 0)
    pdf.set_font("Helvetica", "B", 8)
    pdf.cell(width, 6, _t(BANNER), fill=True, align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    line("SKYCHECK I-4", 8, "B", 4, color=secondary)
    line(f"Decision report  |  {flight.id} [SIM]", 19, "B", 9)
    line(
        f"{flight.origin} to {flight.destination}  /  {flight.route_id}  /  "
        f"{flight.cruise_mph:g} mph at {flight.cruise_alt_ft:,} ft",
        color=secondary,
    )
    line(
        f"Scheduled departure: {_local(flight.departure_at)} ({_z(flight.departure_at)})",
        color=secondary,
    )

    pdf.ln(2)
    action = {
        "approve": "Approved",
        "hold": "Held",
        "override_approve": "Approved by override",
    }[req.action]
    y = pdf.y
    pdf.set_fill_color(*pale)
    pdf.rect(left, y, width / 2 - 1, 17, style="F")
    pdf.set_fill_color(*status_bg)
    pdf.rect(left + width / 2 + 1, y, width / 2 - 1, 17, style="F")
    pdf.set_y(y + 2)
    line("DISPATCHER DECISION", 7.5, "B", x=left + 3, w=width / 2 - 7, color=secondary)
    line(action, 13, "B", 6, x=left + 3, w=width / 2 - 7)
    pdf.set_y(y + 2)
    line(
        "ADVISORY SHOWN TO DISPATCHER",
        7.5,
        "B",
        x=left + width / 2 + 4,
        w=width / 2 - 7,
        color=status_color,
    )
    line(
        f"{label} ({flight.status.upper()})",
        13,
        "B",
        6,
        x=left + width / 2 + 4,
        w=width / 2 - 7,
        color=status_color,
    )
    pdf.set_y(y + 19)

    line(f"Recorded by: {req.user} ({req.role})", 9, "B", lines=2)
    if req.confirmed_by:
        line(f"Confirmed by supervisor: {req.confirmed_by}", 9, "B", lines=2)
    line(f"Reason: {req.reason or '(none)'}", lines=3)
    if req.hold_reason_code:
        line(f"Hold reason code: {req.hold_reason_code}", color=secondary)
    line(f"Decided at: {_local(decision.created_at)} ({_z(decision.created_at)})", color=secondary)
    line(f"Decision ID: {decision.id}   |   Data cycle: {snap.cycle_id}", 8, color=secondary)

    ev = snap.alternative
    if req.alternative is not None or ev is not None:
        section("Alternative approved")
        if req.alternative is not None:
            alt = req.alternative
            line(
                f"Chosen: depart {_z(alt.departure_at)} ({_local(alt.departure_at)}) "
                f"to {alt.destination}"
            )
        if ev is not None:
            colors = ", ".join(f"{k} {v.upper()}" for k, v in ev.segment_colors.items())
            line(f"Evaluated by the server at {_z(ev.evaluated_at)} (cycle {ev.cycle_id})", 8)
            line(f"{ev.option.summary}. Segments: {colors}", 8, lines=2)
            if ev.option.timings:
                timing = "   |   ".join(
                    f"{t.segment_id} {t.enter_at.astimezone(UTC):%H:%MZ}-"
                    f"{t.exit_at.astimezone(UTC):%H:%MZ}"
                    for t in ev.option.timings[:MAX_STATUSES]
                )
                line(timing, 8, lines=2)

    section("Segments at the flight's ETAs")
    statuses_shown = 0
    for st in snap.statuses[:MAX_STATUSES]:
        if pdf.y > 155:
            break
        statuses_shown += 1
        _, segment_color, _ = advisory[st.color]
        line(
            f"{st.segment_id}  |  {_local(st.valid_at)} ({st.valid_at.astimezone(UTC):%H:%MZ})  |  "
            f"{st.color.upper()}",
            8.5,
            "B",
            color=segment_color,
        )
        why = next((h.message for h in st.hits if h.color == st.color), None)
        why = why or (st.hits[0].message if st.hits else "No rule fired.")
        line(why, 8.5, height=3.6, lines=2)
        if len(st.hits) > 1:
            line(
                f"{len(st.hits) - 1} additional rule hits in the stored snapshot",
                7.5,
                color=secondary,
            )
    if len(snap.statuses) > statuses_shown:
        line(f"{len(snap.statuses) - statuses_shown} more segments in the stored snapshot", 8)
    if not snap.statuses:
        line("No segment statuses were recorded.", 8, color=secondary)

    briefing = snap.briefing
    srcs = sources_of(decision)
    # Reserve enough page space for every numbered citation. Additional references
    # use their stored fact IDs, which remain meaningful even when their rows do not fit.
    ref_numbers = {fact.id: index for index, fact in enumerate(srcs[:NUMBERED_SOURCES], 1)}
    if briefing is not None and not briefing.fallback and briefing.sentences:
        section("Briefing as shown")
        line(f"Model: {briefing.model}", 8, color=secondary)
        shown = 0
        for sent in briefing.sentences[:MAX_SENTENCES]:
            numbered = [str(ref_numbers[fid]) for fid in sent.fact_ids if fid in ref_numbers]
            stored = [fid for fid in sent.fact_ids if fid not in ref_numbers]
            text = sent.text + (f" [{', '.join(numbered)}]" if numbered else "")
            stored_refs = "Stored fact IDs: " + ", ".join(stored)
            pdf.set_font("Helvetica", "", 8.5)
            body_rows = wrap(text, width, 3.6)
            pdf.set_font("Helvetica", "", 7.5)
            ref_rows = wrap(stored_refs, width, 3.2) if stored else []
            if pdf.y + len(body_rows) * 3.6 + len(ref_rows) * 3.2 > BRIEFING_BOTTOM:
                break
            shown += 1
            line(text, 8.5, height=3.6, lines=len(body_rows))
            if ref_rows:
                line(stored_refs, 7.5, height=3.2, lines=len(ref_rows), color=secondary)
        if len(briefing.sentences) > shown:
            line(f"{len(briefing.sentences) - shown} more sentences in the stored snapshot", 8)
    else:
        section("Fact list as shown")
        reason = briefing.fallback_reason if briefing else None
        line(
            f"Written briefing unavailable: {reason or 'none recorded'}",
            8,
            lines=2,
            color=secondary,
        )
        shown = 0
        for fact in srcs[:MAX_FACTS]:
            if pdf.y + 7.2 > BRIEFING_BOTTOM:
                break
            shown += 1
            sim = " [SIM]" if fact.sim else ""
            line(f"{fact.id}{sim}: {fact.text}", 8.5, height=3.6, lines=2)
        if len(srcs) > shown:
            line(f"{len(srcs) - shown} more facts in the stored snapshot", 8)

    section("Sources")
    shown = 0
    for n, fact in enumerate(srcs[:MAX_SOURCES], 1):
        if n > NUMBERED_SOURCES and pdf.y > 249:
            break
        shown += 1
        sim = " [SIM]" if fact.sim else ""
        line(f"[{n}] {fact.id}{sim}", 7.5, "B", 3.3)
        line(
            f"{fact.source} | observed {_z(fact.observed_at)}"
            f"{f' | raw_ref={fact.raw_ref}' if fact.raw_ref else ''}",
            7.5,
            height=3.3,
            color=secondary,
        )
    if len(srcs) > shown:
        line(f"{len(srcs) - shown} more facts in the stored snapshot", 7.5, color=secondary)
    if not srcs:
        line("No sources recorded.", 8, color=secondary)

    pdf.set_y(263)
    pdf.set_draw_color(185, 200, 214)
    pdf.line(left, pdf.y, left + width, pdf.y)
    pdf.ln(2)
    line(
        "Recomputed hash matches: YES"
        if matches
        else "Recomputed hash matches: NO - MISMATCH"
        + ("" if consistent else " (alternative edited)"),
        9,
        "B",
    )
    line(f"Snapshot SHA-256 (stored): {decision.snapshot_sha256}", 7.5, color=secondary)
    line(f"Snapshot SHA-256 (recomputed): {recomputed}", 7.5, color=secondary)
    line(
        f"Report generated {_z(generated_at)}  |  Prototype record  |  1 / 1", 7.5, color=secondary
    )
    return bytes(pdf.output())
