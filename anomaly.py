"""
Stale-market anomaly detector for Dafabet tennis match pages.

Rule (confirmed with user against a real screenshot)
----------------------------------------------------
On a live Dafabet tennis match page, the scoreboard shows the current
"Game X / Set Y".  The page below lists betting markets, many of which are
tied to a specific game of a specific set, e.g.

    Head To Head - 12th Game / 2nd Set
    Asian Handicap Games - Match
    Head To Head - 2nd Set

When the live game progresses, per-game markets for games already played
should be removed.  If the live game is **Game 13 / Set 2** but the page
still exposes **"12th Game / 2nd Set"** (or any earlier game of set 2, or
any game of set 1), that is an anomaly — the book is leaving stale markets
open on a resolved event.

Anomaly classes
---------------
Given live = (game_now, set_now), a market tagged (g, s) is ANOMALOUS when:
    * s < set_now  (any game of an already-completed set)     -> STALE_SET
    * s == set_now and g < game_now (past game of current set)-> STALE_GAME

Markets tagged with the CURRENT game (g == game_now, s == set_now) are OK.
Future markets (s > set_now, or s == set_now and g > game_now) are OK.
Markets without a (g, s) tag are ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


# ── Regexes ─────────────────────────────────────────────────────────
# "Game 13 / Set 2"  (live indicator near the scoreboard)
CURRENT_GAME_RE = re.compile(r"Game\s+(\d+)\s*/\s*Set\s+(\d+)", re.IGNORECASE)

# "12th Game / 2nd Set" inside a market section header
#  - Accepts  1st / 2nd / 3rd / 4th ... or bare numbers
#  - Captures (game_number, set_number)
MARKET_TAG_RE = re.compile(
    r"(\d+)\s*(?:st|nd|rd|th)?\s*Game\s*/\s*(\d+)\s*(?:st|nd|rd|th)?\s*Set",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MarketTag:
    game: int
    set_: int
    label: str          # original text snippet, for the alert message

    @property
    def key(self) -> tuple[int, int]:
        return (self.set_, self.game)


@dataclass
class Anomaly:
    match_url:   str
    match_title: str                 # "Sonego, Lorenzo vs Lajovic, Dusan"
    current_game: int
    current_set:  int
    stale_markets: list[MarketTag]   # all tags found that violate the rule

    def alert_message(self) -> str:
        stale_lines = "\n".join(
            f"  • {m.label}" for m in self.stale_markets
        )
        return (
            "🚨 <b>STALE MARKET ANOMALY</b>\n\n"
            f"<b>Match:</b> {self.match_title}\n"
            f"<b>Live at:</b> Game {self.current_game} / Set {self.current_set}\n\n"
            f"<b>Stale markets still listed:</b>\n{stale_lines}\n\n"
            f"<a href='{self.match_url}'>🔗 Open Dafabet match</a>"
        )


def parse_current_game(page_text: str) -> tuple[int, int] | None:
    """Extract (game, set) from the scoreboard text. None if not found."""
    m = CURRENT_GAME_RE.search(page_text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def find_market_tags(page_text: str) -> list[MarketTag]:
    """Return every (game, set) tag found in the page text, with its label line."""
    tags: list[MarketTag] = []
    seen_on_line: set[tuple[str, int, int]] = set()

    for line in page_text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        for m in MARKET_TAG_RE.finditer(stripped):
            g, s = int(m.group(1)), int(m.group(2))
            key = (stripped, g, s)
            if key in seen_on_line:
                continue
            seen_on_line.add(key)
            tags.append(MarketTag(game=g, set_=s, label=stripped))
    return tags


def classify_tags(
    tags: list[MarketTag],
    game_now: int,
    set_now: int,
) -> dict[str, list[MarketTag]]:
    """
    Bucket each (game, set) tag relative to the live game into three lists:
        stale   — already played (the anomaly we care about)
        current — tied to the currently-live game
        future  — tied to a later game or set
    Used for verbose debug output.
    """
    stale, current, future = [], [], []
    for t in tags:
        if t.set_ < set_now or (t.set_ == set_now and t.game < game_now):
            stale.append(t)
        elif t.set_ == set_now and t.game == game_now:
            current.append(t)
        else:
            future.append(t)
    return {"stale": stale, "current": current, "future": future}


def detect_stale_markets(
    match_url:    str,
    match_title:  str,
    page_text:    str,
    debug:        bool = False,
) -> Anomaly | None:
    """
    Inspect a single match page's text and return an Anomaly when any
    market is tagged with a game/set that has already been played.
    """
    current = parse_current_game(page_text)
    if current is None:
        if debug:
            print(f"    [debug]   scoreboard 'Game X / Set Y' NOT FOUND "
                  f"— skipping match")
        return None

    game_now, set_now = current
    tags = find_market_tags(page_text)

    if debug:
        print(f"    [debug]   live: Game {game_now} / Set {set_now}  "
              f"| {len(tags)} game-tagged market(s) found")
        if not tags:
            print("    [debug]   no per-game markets on the page — nothing to check")
        else:
            buckets = classify_tags(tags, game_now, set_now)
            for label, bucket in (("STALE ❌", buckets["stale"]),
                                  ("CURRENT ✓", buckets["current"]),
                                  ("FUTURE →", buckets["future"])):
                for t in bucket:
                    print(f"    [debug]     {label}  (g={t.game}, s={t.set_})  "
                          f"{t.label[:80]}")

    if not tags:
        return None

    stale: list[MarketTag] = []
    seen_keys: set[tuple[int, int]] = set()
    for tag in tags:
        if tag.set_ < set_now or (tag.set_ == set_now and tag.game < game_now):
            if tag.key in seen_keys:
                continue
            seen_keys.add(tag.key)
            stale.append(tag)

    if not stale:
        return None

    return Anomaly(
        match_url=match_url,
        match_title=match_title,
        current_game=game_now,
        current_set=set_now,
        stale_markets=stale,
    )


# ── Self-test ───────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    # Reproduces the screenshot the user sent:
    #   Sonego vs Lajovic, currently Game 13 / Set 2, but page still lists
    #   "Head To Head - 12th Game / 2nd Set" → STALE_GAME anomaly.
    sample = """
    ATP Madrid
    Sonego, Lorenzo
    Lajovic, Dusan
    Game 13 / Set 2
    All(28)  Main(10)  Player(11)  Set(5)  Game(2)
    Head To Head - Match
    Head To Head - 2nd Set
    Head To Head - 12th Game / 2nd Set
    Asian Handicap Games - Match
    """

    a = detect_stale_markets(
        "https://sports.dafabet.com/en/live/42999999-sonego-vs-lajovic",
        "Sonego, Lorenzo vs Lajovic, Dusan",
        sample,
    )
    assert a is not None, "expected anomaly"
    assert a.current_game == 13 and a.current_set == 2
    assert any("12th Game" in m.label for m in a.stale_markets)
    print("[selftest] anomaly correctly detected:")
    print(a.alert_message())

    # No anomaly case: current Game 2 / Set 1, market is "3rd Game / 1st Set"
    # (future) — should NOT alert.
    clean = """
    Game 2 / Set 1
    Head To Head - 3rd Game / 1st Set
    Head To Head - Match
    """
    assert detect_stale_markets("u", "t", clean) is None
    print("[selftest] future market correctly ignored.")

    # No scoreboard → return None.
    assert detect_stale_markets("u", "t", "no scoreboard info here") is None
    print("[selftest] missing scoreboard correctly ignored.")

    print("\nAll self-tests passed.")
