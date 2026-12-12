"""Small shared helpers for free-text search endpoints. Split out of
routers/products.py (which had its own private copy) so every ILIKE search
across the app - storefront and admin alike - escapes wildcards the same
way, rather than each router re-implementing (or forgetting to)."""

import re
from typing import Optional

from rapidfuzz import fuzz

# Below this score (0-100, see _word_match_score) a candidate is treated as
# unrelated rather than a likely typo. Empirically, real typo matches score
# 80-100 and the worst same-query noise tops out around 65-67 (e.g. "gummys"
# incidentally partial-matching "flower") - 75 sits in the gap between them.
FUZZY_MATCH_THRESHOLD = 75

# Below this length, a query is either too short to type a meaningful typo
# in, or itself a common short word (e.g. "cbd") that partial-matches
# everything - matching on it in fuzzy mode would mostly surface noise, so
# it's left to the exact ILIKE search instead.
FUZZY_MIN_QUERY_LENGTH = 3

_WORD_RE = re.compile(r"[a-z0-9]+")


def escape_like(value: str) -> str:
    """
    Escapes literal %/_ (SQL LIKE/ILIKE wildcards) and the escape character
    itself in free-text search input, so a search for e.g. "100% indica" or
    "pre_roll" matches that literal text instead of it being interpreted as
    a wildcard. Postgres' LIKE/ILIKE already default to backslash as the
    escape character, so no explicit ESCAPE clause is needed - just
    escaping the three characters before building the pattern. Not a
    SQL-injection fix (the value is still a bound parameter either way) -
    purely a search-correctness one.
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _word_match_score(query_words: list[str], candidate_words: list[str]) -> float:
    """
    For every word the user typed, finds its single best-matching word in
    the candidate (via partial_ratio, so "flowr" matches inside "Flower"
    and "cart" matches inside "Cartridge"), then returns the *minimum*
    across query words - every word the user typed has to land somewhere,
    not just one of them, which is what keeps e.g. "vap cart" from matching
    a product that only happens to contain one of those two words.

    Candidate words shorter than `len(query word) - 2` are excluded before
    scoring - confirmed live against the real catalogue that without this,
    partial_ratio trivially scores 100 whenever a short, unrelated
    candidate word (a bare number, unit, or two-letter word like "BC")
    happens to appear as a substring of a longer, unrelated query word
    (e.g. a garbage/mistyped "xyzabcqq" matching "BC" products at 100%).
    """
    if not query_words or not candidate_words:
        return 0.0
    scores = []
    for qw in query_words:
        if len(qw) < 3:
            continue
        viable = [cw for cw in candidate_words if len(cw) >= 3 and len(cw) >= len(qw) - 2]
        if not viable:
            return 0.0
        scores.append(max(fuzz.partial_ratio(qw, cw) for cw in viable))
    return min(scores) if scores else 0.0


def rank_fuzzy_matches(query: str, candidates: list[tuple[int, str, Optional[str]]]) -> list[int]:
    """
    Given (id, product_name, brand) candidates - already narrowed by every
    other active filter (category/price/etc.) by the caller, so a typo in
    a "flower" search can't surface edibles - scores each against `query`
    and returns ids that clear FUZZY_MATCH_THRESHOLD, best match first.

    Scored word-by-word (see _word_match_score) rather than as whole
    strings: a plain whole-string ratio (rapidfuzz's WRatio/token_set_ratio)
    can't tell "the four letters the user typed happen to appear somewhere"
    apart from "the user typed a misspelled version of this specific word",
    which either missed real typos or let through unrelated products
    depending which whole-string metric was tried.

    Scored in Python rather than SQL: this only runs as a fallback when the
    literal ILIKE search in _apply_filters() already returned zero results
    (not on every keystroke), and mk-backend's Azure SQL has no pg_trgm-
    style fuzzy index to push this into the database instead.
    """
    query_words = _WORD_RE.findall(query.lower())
    if not query_words or len(query) < FUZZY_MIN_QUERY_LENGTH:
        return []

    scored: list[tuple[int, float]] = []
    for product_id, product_name, brand in candidates:
        text = product_name + (" " + brand if brand else "")
        candidate_words = _WORD_RE.findall(text.lower())
        score = _word_match_score(query_words, candidate_words)
        if score >= FUZZY_MATCH_THRESHOLD:
            scored.append((product_id, score))
    scored.sort(key=lambda row: row[1], reverse=True)
    return [product_id for product_id, _ in scored]
