"""Deterministic extraction of what a question is about: CPT/HCPCS codes, state,
date of service, and whether it asks about prior authorization or about
coverage requirements.

Rules instead of an LLM call: these decide which database query runs, so they
must be predictable, fast and testable. The LLM is only used to write the
answer from retrieved sources.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

# CPT Category I (5 digits), II/III (4 digits + F/T/U), HCPCS Level II (letter + 4 digits).
CODE_RE = re.compile(r"(?<![\w/.-])(\d{4}[0-9FTU]|[A-V]\d{4})(?![\w/.-])")

STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY", "puerto rico": "PR", "guam": "GU",
    "virgin islands": "VI",
}
ABBREVS = set(STATES.values())
# Longest names first so "west virginia" wins over "virginia", "new york" over "york".
_STATE_NAME_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, STATES), key=len, reverse=True)) + r")\b", re.I)
# Two-letter codes only after a preposition ("in OH", "for TX"): "PA", "OR", "IN", "ME" are also words.
_STATE_ABBR_RE = re.compile(r"\b(in|for|from|at|of|state)\s+([A-Z]{2})\b")

_PA_RE = re.compile(r"(?i)\b(prior[- ]?auth\w*|pre-?auth\w*|authoriz\w*|pre-?payment|\bPA\b|wiser|opd program|"
                    r"need(?:s|ed)? (?:an? )?(?:approval|auth))")
# "require(s) prior auth" is the prior-auth question itself, so only "requirement(s)" and "what is required" count.
_REQ_RE = re.compile(r"(?i)\b(document\w*|criteria|criterion|requirements?|what (?:is|are) required|"
                     r"medical(?:ly)? necess\w*|cover(?:ed|age)?|"
                     r"indicat\w*|limit\w*|submit\w*|records?|evidence|eligib\w*|condition\w*|frequency|how many|"
                     r"how often|when is|what (?:is|are) needed|timeframe|days?|"
                     # eligibility thresholds asked without the word "criteria"
                     r"how old|age|qualif\w*|candidates?|score|tests?|results?|threshold|minimum|maximum|must)\b")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\b")


@dataclass
class Entities:
    codes: list[str] = field(default_factory=list)
    state: str | None = None
    date_of_service: str | None = None
    asks_prior_auth: bool = False
    asks_requirements: bool = False
    state_from_question: bool = False


def extract_state(text: str) -> str | None:
    m = _STATE_NAME_RE.search(text)
    if m:
        return STATES[m.group(1).lower()]
    for m in _STATE_ABBR_RE.finditer(text):
        prep, abbr = m.group(1), m.group(2)
        if abbr not in ABBREVS:
            continue
        # "in PA" is Pennsylvania; "approval for PA" may be prior authorization.
        if abbr == "PA" and prep in ("for", "of") and _looks_like_prior_auth_pa(text, m.start(2)):
            continue
        return abbr
    return None


def _looks_like_prior_auth_pa(text: str, pos: int) -> bool:
    """'require PA in OH' -> PA means prior auth; 'located in PA' -> Pennsylvania."""
    before = text[max(0, pos - 25):pos].lower()
    return any(w in before for w in ("need", "require", "get ", "submit", "request"))


def extract_date(text: str) -> str | None:
    m = _DATE_RE.search(text)
    if not m:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(m.group(1), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def extract(question: str, state_override: str | None = None, date_override: str | None = None) -> Entities:
    text_wo_dates = _DATE_RE.sub(" ", question)
    codes = list(dict.fromkeys(c.upper() for c in CODE_RE.findall(text_wo_dates)))
    state = (state_override or "").strip().upper() or None
    from_q = False
    if not state:
        state = extract_state(question)
        from_q = state is not None
    return Entities(
        codes=codes,
        state=state if state in ABBREVS else None,
        date_of_service=date_override or extract_date(question) or None,
        asks_prior_auth=bool(_PA_RE.search(question)),
        asks_requirements=bool(_REQ_RE.search(question)),
        state_from_question=from_q,
    )


def today() -> str:
    return date.today().isoformat()
