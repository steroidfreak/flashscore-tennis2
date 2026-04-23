"""
flashscore-tennis2 — Dafabet tennis stale-market anomaly monitor.

Watches every live tennis match on Dafabet. For each one, checks whether
the page still exposes per-game markets for games that have already been
played (e.g. live is "Game 13 / Set 2" but the market "12th Game / 2nd Set"
is still listed). Sends the Dafabet match link via Telegram when that happens.

Run:
    pip install -r requirements.txt
    python -m playwright install chromium
    cp .env.example .env      # then fill in TELEGRAM_* + API keys
    python monitor.py

Design notes:
- Completely independent of the `flashscore` multi-sport project. No imports
  from it, no shared state files.
- Debounced alerts (CONFIRM_CYCLES, default 2) to skip the tiny window
  around a game transition when stale markets are briefly still present.
- Per-match alert keyed by (url, stale-tag-set) so we only alert once per
  distinct anomaly signature; re-alerts when the set of stale markets grows.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from playwright.async_api import async_playwright

from anomaly import Anomaly, detect_stale_markets

# ── Windows console UTF-8 ────────────────────────────────────────────
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

load_dotenv()

# ── Config ───────────────────────────────────────────────────────────
TENNIS_URL         = "https://sports.dafabet.com/en/live/sport/239-TENN"
CHECK_INTERVAL     = int(os.getenv("CHECK_INTERVAL", "90"))
CONFIRM_CYCLES     = max(1, int(os.getenv("CONFIRM_CYCLES", "2")))
MAX_CONCURRENT     = max(1, int(os.getenv("MAX_CONCURRENT", "2")))
HEADLESS           = os.getenv("HEADLESS", "true").lower() in ("1", "true", "yes")
HEARTBEAT_INTERVAL = int(os.getenv("HEARTBEAT_INTERVAL", "43200"))
DEBUG              = os.getenv("DEBUG", "false").lower() in ("1", "true", "yes")

# Two independent (bot-token, chat-id) pairs. Either can be blank to disable.
TG_PAIRS: list[tuple[str, str]] = []
for tok_var, chat_var in (
    ("TELEGRAM_BOT_TOKEN",   "TELEGRAM_CHAT_ID"),
    ("TELEGRAM_BOT_TOKEN_2", "TELEGRAM_CHAT_ID_2"),
):
    tok  = os.getenv(tok_var,  "").strip()
    chat = os.getenv(chat_var, "").strip()
    if tok and chat:
        TG_PAIRS.append((tok, chat))

ALERT_STATE_FILE = Path(".alerted_anomalies.json")

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# ── Telegram ─────────────────────────────────────────────────────────
async def send_telegram(html_msg: str) -> None:
    """Send the message to every configured (bot, chat) pair."""
    if not TG_PAIRS:
        print("[tg] no TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID pairs set — skipping send.")
        return
    async with httpx.AsyncClient(timeout=15) as client:
        for idx, (token, chat) in enumerate(TG_PAIRS, start=1):
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            try:
                resp = await client.post(url, json={
                    "chat_id":    chat,
                    "text":       html_msg,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                })
                if resp.status_code != 200:
                    print(f"[tg] pair#{idx} chat={chat} -> "
                          f"{resp.status_code}: {resp.text[:200]}")
            except Exception as exc:
                print(f"[tg] pair#{idx} chat={chat} send failed: {exc}")


# ── Alert-state persistence ──────────────────────────────────────────
def load_alerted() -> dict[str, list[list[int]]]:
    """
    Returns {match_url: [[set, game], ...]} — stale-tag signatures we've
    already alerted on, so we don't re-spam the same anomaly. If a NEW
    stale tag appears later, the signature changes and we alert again.
    """
    try:
        return json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_alerted(state: dict[str, list[list[int]]]) -> None:
    try:
        ALERT_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except Exception as exc:
        print(f"[state] save failed: {exc}")


def signature(a: Anomaly) -> list[list[int]]:
    return sorted([m.set_, m.game] for m in a.stale_markets)


# ── Dafabet listing scrape ───────────────────────────────────────────
async def get_live_match_urls(page) -> list[dict]:
    """Navigate the listing page and return [{url, title}, ...] for live matches."""
    await page.goto(TENNIS_URL, wait_until="domcontentloaded", timeout=45_000)
    await page.wait_for_timeout(3_000)

    # Expand any collapsed tournament sections (listing hides matches otherwise).
    try:
        collapsed = await page.query_selector_all(
            'div[data-state="closed"][class*="bg-th-card-container"]'
        )
        for node in collapsed:
            try:
                await node.click(timeout=1_500)
            except Exception:
                pass
        if collapsed:
            await page.wait_for_timeout(1_000)
    except Exception as exc:
        print(f"[listing] expand-collapsed warning: {exc}")

    data = await page.evaluate("""
        () => {
            const out = [];
            const anchors = document.querySelectorAll('a[href]');
            for (const a of anchors) {
                const href = a.getAttribute('href') || '';
                if (!/\\/en\\/live\\/\\d+-.+-vs-/.test(href)) continue;

                // Title from the two player-name divs inside the card container
                const card = a.parentElement;
                let title = a.textContent.trim();
                if (card) {
                    const names = card.querySelectorAll(
                        'div[class*="truncate"][class*="text-th-primary-text"]'
                    );
                    if (names.length >= 2) {
                        title = names[0].textContent.trim() +
                                ' vs ' +
                                names[1].textContent.trim();
                    }
                }
                out.push({
                    url:   new URL(href, location.origin).href,
                    title: title,
                });
            }
            // Dedup by URL (listing often repeats)
            const seen = new Set();
            return out.filter(m => {
                if (seen.has(m.url)) return false;
                seen.add(m.url);
                return true;
            });
        }
    """)
    return data


# ── Match-page scrape + anomaly check ────────────────────────────────
async def inspect_match(context, match: dict) -> Anomaly | None:
    url, title = match["url"], match["title"]
    if DEBUG:
        print(f"  [inspect] -> {title}")
        print(f"    [debug]   url: {url}")
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        # Dafabet hydrates markets client-side; give it a moment
        await page.wait_for_timeout(3_000)

        # ── Click the "All" tab ───────────────────────────────────────
        # The match page defaults to the "Main(N)" tab which hides per-game
        # markets. We need the "All(N)" tab so tags like
        # "Head To Head - 12th Game / 2nd Set" are actually in the DOM.
        all_clicked = await page.evaluate("""
            () => {
                // Walk the page for any clickable element whose text starts
                // with "All(" followed by a digit — case-insensitive match.
                const nodes = document.querySelectorAll(
                    'button, a, span, div, li, [role="tab"], [role="button"]'
                );
                for (const n of nodes) {
                    const txt = (n.innerText || n.textContent || '').trim();
                    if (/^All\\s*\\(\\s*\\d+\\s*\\)/i.test(txt) && txt.length < 20) {
                        n.click();
                        return txt;
                    }
                }
                return null;
            }
        """)
        if all_clicked:
            await page.wait_for_timeout(1_500)  # let markets render
            if DEBUG:
                print(f"    [debug]   clicked tab: '{all_clicked}'")
        elif DEBUG:
            print("    [debug]   'All' tab not found — continuing with default view")

        # Expand collapsed market sections so their headers are in innerText
        try:
            collapsed = await page.query_selector_all('div[data-state="closed"]')
            for node in collapsed[:60]:       # cap to be safe
                try:
                    await node.click(timeout=800)
                except Exception:
                    pass
            if collapsed:
                await page.wait_for_timeout(700)
                if DEBUG:
                    print(f"    [debug]   expanded {len(collapsed)} collapsed section(s)")
        except Exception:
            pass

        page_text = await page.evaluate("() => document.body.innerText || ''")
        if DEBUG:
            print(f"    [debug]   page body: {len(page_text)} chars")
        return detect_stale_markets(url, title, page_text, debug=DEBUG)

    except Exception as exc:
        print(f"[inspect] {title}: {exc}")
        return None
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def inspect_all(context, matches: list[dict]) -> list[Anomaly]:
    """Open match pages in limited-concurrency batches."""
    results: list[Anomaly] = []
    sem = asyncio.Semaphore(MAX_CONCURRENT)

    async def worker(m):
        async with sem:
            a = await inspect_match(context, m)
            if a:
                results.append(a)

    await asyncio.gather(*(worker(m) for m in matches))
    return results


# ── Main loop ────────────────────────────────────────────────────────
async def heartbeat_loop(state: dict):
    if HEARTBEAT_INTERVAL <= 0:
        return
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        msg = (
            "💓 <b>flashscore-tennis2 heartbeat</b>\n"
            f"Uptime tick: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}\n"
            f"Live matches tracked last cycle: {state.get('last_live', 0)}\n"
            f"Anomalies alerted total:         {state.get('alerts_total', 0)}\n"
            f"Poll every: {CHECK_INTERVAL}s · Confirm cycles: {CONFIRM_CYCLES}"
        )
        await send_telegram(msg)


async def main():
    print("═" * 60)
    print("  flashscore-tennis2 — Dafabet stale-market anomaly monitor")
    print(f"  Poll: {CHECK_INTERVAL}s · Confirm: {CONFIRM_CYCLES} cycle(s) · "
          f"Concurrency: {MAX_CONCURRENT}")
    print(f"  Headless: {HEADLESS} · Heartbeat: "
          f"{HEARTBEAT_INTERVAL}s" if HEARTBEAT_INTERVAL else "disabled")
    print(f"  Telegram: {len(TG_PAIRS)} bot→chat pair(s) "
          f"{'configured' if TG_PAIRS else '(none — alerts will not send)'}")
    print("═" * 60)

    alerted = load_alerted()          # {url: [[set,game], ...]}
    # pending[url] = {"sig": [[s,g],...], "count": int}
    pending: dict[str, dict] = {}
    state = {"last_live": 0, "alerts_total": 0}

    # ── Startup notification ──────────────────────────────────────────
    # Tell Telegram what we're about to do, so the user can confirm the
    # monitor came up cleanly (and remembers what it's for).
    startup_msg = (
        "🟢 <b>flashscore-tennis2 started</b>\n\n"
        "<b>What I'm checking:</b>\n"
        "For every live tennis match on Dafabet, I compare the scoreboard "
        "<i>\"Game X / Set Y\"</i> against every <i>\"Nth Game / Mth Set\"</i> "
        "market still listed on the page.\n\n"
        "If a market is tagged with a game that has already been played "
        "(e.g. live is Game 13 / Set 2 but \"12th Game / 2nd Set\" is still "
        "listed), that's a stale-market anomaly and I'll send you the "
        "match link.\n\n"
        "<b>Settings:</b>\n"
        f"  • Source: Dafabet only ({TENNIS_URL})\n"
        f"  • Poll every {CHECK_INTERVAL}s\n"
        f"  • Confirm across {CONFIRM_CYCLES} cycle(s) before alerting\n"
        f"  • Concurrency: {MAX_CONCURRENT} match page(s) at a time\n"
        f"  • Headless: {HEADLESS}\n"
        f"  • Heartbeat: "
        f"{'every ' + str(HEARTBEAT_INTERVAL) + 's' if HEARTBEAT_INTERVAL else 'disabled'}\n"
        f"  • Debug logging: {'on' if DEBUG else 'off'}\n\n"
        "I'll only message again when I either detect a stale market, "
        "send a heartbeat, or crash."
    )
    await send_telegram(startup_msg)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=HEADLESS,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(user_agent=UA, locale="en-US")
        listing_page = await context.new_page()

        # Start heartbeat
        asyncio.create_task(heartbeat_loop(state))

        cycle = 0
        try:
            while True:
                cycle += 1
                t0 = time.monotonic()
                print(f"\n[cycle {cycle}] fetching live match list…")
                try:
                    matches = await get_live_match_urls(listing_page)
                except Exception as exc:
                    print(f"[cycle {cycle}] listing fetch failed: {exc}")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                state["last_live"] = len(matches)
                print(f"[cycle {cycle}] {len(matches)} live match(es)")

                # Prune state for matches no longer live
                current_urls = {m["url"] for m in matches}
                for gone in list(alerted):
                    if gone not in current_urls:
                        alerted.pop(gone, None)
                for gone in list(pending):
                    if gone not in current_urls:
                        pending.pop(gone, None)

                # Open match pages (bounded concurrency) + detect
                if not DEBUG:
                    print(f"[cycle {cycle}] inspecting {len(matches)} match "
                          f"page(s) with concurrency={MAX_CONCURRENT}…")
                anomalies = await inspect_all(context, matches)
                print(f"[cycle {cycle}] candidate anomalies this sweep: "
                      f"{len(anomalies)}")
                if anomalies and not DEBUG:
                    for a in anomalies:
                        tags = ", ".join(
                            f"g{m.game}/s{m.set_}" for m in a.stale_markets
                        )
                        print(f"    - {a.match_title}  "
                              f"(live G{a.current_game}/S{a.current_set}, "
                              f"stale={tags})")

                # Debounce + alert
                fresh_urls = {a.match_url for a in anomalies}
                for a in anomalies:
                    sig = signature(a)
                    prev = pending.get(a.match_url)
                    if prev is None or prev["sig"] != sig:
                        pending[a.match_url] = {"sig": sig, "count": 1, "anom": a}
                        print(f"[confirm 1/{CONFIRM_CYCLES}] {a.match_title}  "
                              f"stale={sig}")
                        continue

                    prev["count"] += 1
                    prev["anom"] = a
                    print(f"[confirm {prev['count']}/{CONFIRM_CYCLES}] "
                          f"{a.match_title}  stale={sig}")

                    if prev["count"] < CONFIRM_CYCLES:
                        continue

                    # Confirmed — send (if new or signature grew)
                    prev_sig = alerted.get(a.match_url)
                    if prev_sig == sig:
                        continue  # already alerted at this exact signature

                    await send_telegram(a.alert_message())
                    alerted[a.match_url] = sig
                    save_alerted(alerted)
                    state["alerts_total"] += 1
                    print(f"[ALERT] {a.match_title}  -> sent to Telegram")

                # Drop pending entries for matches where anomaly disappeared
                for u in list(pending):
                    if u not in fresh_urls:
                        pending.pop(u, None)

                elapsed = time.monotonic() - t0
                sleep_for = max(5, CHECK_INTERVAL - elapsed)
                print(f"[cycle {cycle}] done in {elapsed:.1f}s. "
                      f"sleeping {sleep_for:.0f}s.")
                await asyncio.sleep(sleep_for)

        finally:
            try:
                await listing_page.close()
            except Exception:
                pass
            await context.close()
            await browser.close()
            print("[*] Cleanup done.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Interrupted — exiting.")
