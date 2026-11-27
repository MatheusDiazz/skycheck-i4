"""Server-side demo roster (AGENTS.md §9: a name + role picker, no real auth).

The server, not the client, decides who is a supervisor. A name is matched after Unicode
normalisation, case folding and whitespace collapsing; unknown names are rejected. Safety
rule 6 needs a *second person*, so a confirmer whose name is equal, a prefix, or within two
edits of the requester's is rejected too (typing "ana ruiz" and "Ana  Ruiz " is one person).
"""

from __future__ import annotations

import unicodedata

from skycheck.contracts import Role, RosterUser

DEMO_ROSTER: tuple[RosterUser, ...] = (
    RosterUser(name="Ana Ruiz", role="dispatcher"),
    RosterUser(name="Ben Carter", role="dispatcher"),
    RosterUser(name="Dana Lee", role="supervisor"),
    RosterUser(name="Sam Patel", role="supervisor"),
)

MAX_EDIT_DISTANCE = 2


def normalize_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance (two-row dynamic programming)."""
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def same_person(a: str, b: str) -> bool:
    """True when two typed names must be treated as one person."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return True  # an empty name can never be a second person
    return (
        na == nb
        or na.startswith(nb)
        or nb.startswith(na)
        or edit_distance(na, nb) <= MAX_EDIT_DISTANCE
    )


class Roster:
    def __init__(self, users: tuple[RosterUser, ...] = DEMO_ROSTER) -> None:
        self.users = users
        self._by_name = {normalize_name(u.name): u for u in users}

    def lookup(self, name: str) -> RosterUser | None:
        return self._by_name.get(normalize_name(name))

    def role_of(self, name: str) -> Role | None:
        user = self.lookup(name)
        return user.role if user else None
