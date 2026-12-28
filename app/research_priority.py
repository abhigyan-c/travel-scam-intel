"""Ordering hints only. Search context never supplies evidence or a claim location."""

import re

_RISK = re.compile(
    r"\b(?:scams?|fraud(?:ulent)?|rip[ -]?offs?|overcharg\w*|fake|rigged|"
    r"inflated fares?|bait and switch|tourist traps?|pickpocket\w*)\b",
    re.I,
)
_MECHANISM = re.compile(
    r"\b(?:taxis?|drivers?|meters?|fares?|rentals?|tickets?|payments?|"
    r"cards?|cash|money|charges?|fees?|distraction|theft|stolen|tuk[ -]?tuks?)\b",
    re.I,
)


def evidence_priority(location: str, text: str) -> int:
    """Prefer a concrete local risk, then a local risk, preserving ties."""
    place = location.partition(",")[0].strip()
    if not place:
        return 2
    best = 2
    for match in re.finditer(r"(?<!\w)" + re.escape(place) + r"(?!\w)", text, re.I):
        window = text[max(0, match.start() - 180) : match.end() + 180]
        if _RISK.search(window):
            if _MECHANISM.search(window):
                return 0
            best = 1
    return best
