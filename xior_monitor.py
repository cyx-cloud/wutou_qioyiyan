"""Xior monitor: phone call + Telegram when a watched Xior building is no longer
"fully booked": Kronehoefstraat (Eindhoven) and Tramsingel 27 (Breda).

Xior doesn't list single rooms on the building page. When nothing is free it says
"<building> is fully booked at the moment". So this monitor watches that sentence:
  - sentence gone (page otherwise normal)  -> call + message: rooms may be available
  - sentence back                          -> short message, no call
  - page looks completely different        -> one ⚠️ (and ✅ when it works again)

Completely separate from the Codomo and Magis monitors:
  - its own workflow (.github/workflows/xior.yml), its own concurrency group
  - its own state file, xior_state.json, saved on the branch "xior-state", never on main
  - it only borrows send(), call() and the router address from rental_monitor.py
So if anything here breaks, Codomo and Magis keep running exactly as before.

Env: same secrets as the other monitors, plus
  TEST=true            send the current status (state not changed)
  DRY_RUN=1            print instead of sending
  LOCAL_HTML=path      read this saved page instead of xiorstudenthousing.eu (testing)
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import requests

from rental_monitor import GEO_USER_AGENT, ROUTER, call, send   # rental_monitor is unchanged

BASE = "https://www.xiorstudenthousing.eu/netherlands/"
# name: as written on the page ("<name> is fully booked at the moment")
# home: (lat, lon) from the map on Xior's page; travel: where the travel times go to
BUILDINGS = [
    {"name": "Kronehoefstraat", "city": "Eindhoven",
     "url": BASE + "eindhoven/kronehoefstraat-student-accommodation/",
     "home": (51.4524, 5.4708),
     # bus 305 (to Veghel / Vanderlande): its two Eindhoven stops, same as the Magis monitor
     "travel": [("🚉", "CS", (51.4438, 5.4787)), ("🏫", "TU/e", (51.4512, 5.4837))]},
    {"name": "Tramsingel 27", "city": "Breda",
     "url": BASE + "breda/tramsingel-27-student-accommodation/",
     "home": (51.5910, 4.7661),
     "travel": [("🚉", "Breda station", (51.5955, 4.7797))]},
]
STATE_FILE = Path(__file__).with_name("xior_state.json")
DEBUG_FILE = Path(__file__).with_name("xior_debug_page.html")
FULL = re.compile(r"fully\s+booked\s+at\s+the\s+moment", re.I)
# Room types on the page, e.g. "Comfy (Balcony) ... From € 877 per month"
ROOM = re.compile(r"(Comfy(?:\s*\([A-Za-z ]+\))?)[^€]{0,200}?from\s*€\s?(\d[\d.,]*)", re.I)


class Problem(Exception):
    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind
        self.text = text


def is_cf_challenge(html: str) -> bool:
    head = html[:8000].lower()
    return ("just a moment" in head
            or "cf-turnstile" in head
            or "verify you are human" in head
            or "challenges.cloudflare.com" in head)


def get_page(b: dict, sb) -> str:
    local = os.environ.get("LOCAL_HTML")         # testing: "Kronehoefstraat=a.html,Tramsingel 27=b.html"
    if local:
        files = dict(x.split("=", 1) for x in local.split(","))
        return Path(files[b["name"]]).read_text(encoding="utf-8")
    try:
        sb.cdp.open(b["url"])
        sb.sleep(3)
        html = sb.cdp.get_page_source()
        for _ in range(2):
            if not is_cf_challenge(html):
                break
            sb.solve_captcha()
            sb.sleep(5)
            html = sb.cdp.get_page_source()
    except Exception as e:
        raise Problem("unreachable", f"Browser failed on Xior ({type(e).__name__}: {e})")
    if is_cf_challenge(html):
        DEBUG_FILE.write_text(html, encoding="utf-8")
        raise Problem("blocked", "Cloudflare is blocking the GitHub server")
    return html


def read_status(b: dict, sb) -> dict:
    """{"full": True/False, "rooms": [(type, price), ...]}. Raises Problem("changed") when the
    page doesn't look like that building's page any more."""
    html = get_page(b, sb)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text.replace("&nbsp;", " ").replace("&euro;", "€"))
    if b["name"].lower() not in text.lower() or "Comfy" not in text:
        DEBUG_FILE.write_text(html, encoding="utf-8")    # the workflow uploads it, to see what changed
        raise Problem("changed", "Xior page looks different, I can't read it")
    rooms, seen = [], set()
    for kind, price in ROOM.findall(text):
        kind = re.sub(r"\s+", " ", kind).strip()
        if kind.lower() not in seen:
            seen.add(kind.lower())
            rooms.append((kind, price))
    return {"full": bool(FULL.search(text)), "rooms": rooms}


def minutes(home: tuple[float, float], to: tuple[float, float], mode: str) -> int:
    url = ROUTER.format(mode=mode, a=f"{home[1]},{home[0]}", b=f"{to[1]},{to[0]}")
    r = requests.get(url, params={"overview": "false"},
                     headers={"User-Agent": GEO_USER_AGENT}, timeout=20)
    r.raise_for_status()
    data = r.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ValueError(f"router answered {data.get('code')}")
    return max(1, round(data["routes"][0]["duration"] / 60))


def travel_lines(b: dict) -> list[str]:
    try:
        lines = []
        for icon, short, at in b["travel"]:
            bike, walk = minutes(b["home"], at, "bike"), minutes(b["home"], at, "foot")
            lines.append(f"{icon} {short}: 🚲 {bike} min · 🚶 {walk} min")
        return lines
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"Travel time failed: {type(e).__name__}")
        return ["⚠️ Travel times unknown"]


def open_text(b: dict, status: dict) -> str:
    lines = [f"🆕 Xior {b['name']} · {b['city']}", "No longer 'fully booked': rooms may be available!"]
    for kind, price in status["rooms"]:
        lines.append(f"💶 {kind}: from €{price} basic rent")
    if not status["rooms"]:
        lines.append("⚠️ Room prices not found")
    lines += travel_lines(b)
    lines += ["🎓 Students only · min 12 months", b["url"]]
    return "\n".join(lines)


# ---------------------------------------------------------------- state + outbox

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"status": {}, "problem": {}, "started": {}}


def upgrade(state: dict) -> dict:
    """Old state (Kronehoefstraat only) had single values: turn them into per-building ones."""
    first = BUILDINGS[0]["name"]
    for key in ("status", "problem", "started"):
        if not isinstance(state.get(key), dict):
            state[key] = {first: state[key]} if state.get(key) else {}
    return state


OUTBOX: list = []   # messages that could not be sent; kept in xior_state.json, retried next run


def save_state(state: dict) -> None:
    state["outbox"] = ((state.get("outbox") or []) + OUTBOX)[-20:]
    OUTBOX.clear()
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


def safe_send(text: str) -> None:
    try:
        send(text)
    except RuntimeError as e:
        print(f"Message failed, will retry next run: {e}")
        OUTBOX.append(text)


def resend_outbox(state: dict) -> None:
    waiting = state.get("outbox") or []
    state["outbox"] = []
    mark = "⏰ Delayed (sending failed earlier)\n"
    for text in waiting:
        safe_send(mark + text.removeprefix(mark))


# ---------------------------------------------------------------- main

def check(b: dict, sb, state: dict, test: bool, opened: list) -> None:
    """One building. Any problem stays inside this building: the others are still checked."""
    name, label = b["name"], f"Xior {b['name']} ({b['city']})"
    try:
        status = read_status(b, sb)
    except Problem as p:
        print(f"{name}: PROBLEM [{p.kind}]: {p.text}")
        if test:
            safe_send(f"🧪 {label} test failed\n⚠️ {p.text}")
        elif state["problem"].get(name) != p.kind:
            safe_send(f"⚠️ {label}\n{p.text}\nI keep trying. Codomo and Magis are not affected.")
            state["problem"][name] = p.kind
        return
    now = "full" if status["full"] else "open"
    print(f"{name}: {'fully booked' if status['full'] else 'NOT fully booked'}, rooms {status['rooms']}")
    if test:
        safe_send("\n".join([f"🧪 {label}, real data",
                             "fully booked" if status["full"] else "NOT fully booked",
                             *[f"💶 {k}: from €{p}" for k, p in status["rooms"]],
                             *travel_lines(b), b["url"]]))
        return
    if state["problem"].get(name):
        safe_send(f"✅ {label} works again")
        state["problem"][name] = None
    before = state["status"].get(name)
    if not state["started"].get(name):
        safe_send(f"✅ Xior monitor now watches {name} ({b['city']})\n"
                  + ("Fully booked right now" if status["full"] else "NOT fully booked right now!")
                  + f"\n{b['url']}")
    elif now == "open" and before != "open":
        opened.append((b, status))
    elif now == "full" and before == "open":
        safe_send(f"ℹ️ {label} is fully booked again")
    state["status"][name] = now
    state["started"][name] = True


def browser_context():
    if os.environ.get("LOCAL_HTML"):
        return nullcontext(None)
    from seleniumbase import SB
    return SB(uc=True, test=True, locale="en", xvfb=True, xvfb_metrics="1920,1080")


def main() -> int:
    test = os.environ.get("TEST") == "true"
    state = upgrade(load_state())
    if not test:
        resend_outbox(state)
    opened: list = []
    with browser_context() as sb:
        if sb is not None:
            sb.activate_cdp_mode()
        for i, b in enumerate(BUILDINGS):
            if i and not os.environ.get("LOCAL_HTML"):
                time.sleep(2)                 # be polite: one page every 2 s
            check(b, sb, state, test, opened)
    if test:
        return 0

    if opened:
        # 1) call first, in the background; 2) messages right after
        names = " and ".join(f"{b['name']} in {b['city']}" for b, _ in opened)
        result: dict = {}
        caller = threading.Thread(target=lambda: result.update(
            problem=call(f"Xior {names} may have rooms. Check Telegram.")))
        caller.start()
        for b, status in opened:
            safe_send(open_text(b, status))
        caller.join(timeout=240)
        problem = result.get("problem", "no answer from Twilio in time")
        if problem:
            print("Phone call failed")    # details only in the message
            safe_send(f"⚠️ Xior phone call failed\n{problem}")

    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
