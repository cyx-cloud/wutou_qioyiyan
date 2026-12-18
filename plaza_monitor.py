"""Plaza monitor: Telegram + phone call when a Plaza home in Noord-Brabant or Utrecht appears.

Runs inside the Codomo workflow (main.yml), right after the Codomo check, so one cron job
does both. It never stops the Codomo part: every error is caught here, and the workflow
step has continue-on-error.

How it reads Plaza:
  The Plaza page (plaza.newnewnew.space/en/availables-places/living-place) loads its homes
  from Plaza's own JSON feed, mosaic-plaza-aanbodapi.zig365.nl/api/v1/actueel-aanbod.
  This script asks that same feed for all rental homes (a few requests per run) and then
  keeps the ones that match your search link:
    - province Noord-Brabant or Utrecht   (locatie=... in your link)
    - woningsoort 1                        (woningsoort=1 in your link)
    - basic rent <= MAX_RENT               (alerts and the call; others get one ➕ line)

State: plaza_state.json, committed to main next to state.json.
It only keeps the homes listed right now, so a home that disappears and comes back alerts again.

Env: same secrets as the Codomo monitor, plus
  DRY_RUN=1              print instead of sending
  TEST=true              send what is listed now, state not changed
  LOCAL_JSON=path        read this saved answer instead of asking Plaza (testing)
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import requests

from rental_monitor import GEO_USER_AGENT, ROUTER, call, geocode, send

SITE = "https://plaza.newnewnew.space"
SEARCH_URL = (SITE + "/en/availables-places/living-place#?gesorteerd-op=zoekprofiel&land=524"
              "&locatie=Nederland%2B-%2BNoord-Brabant&locatie=Nederland%2B-%2BUtrecht&woningsoort=1")
API = "https://mosaic-plaza-aanbodapi.zig365.nl/api/v1/actueel-aanbod"
PAGE_SIZE = 60
MAX_PAGES = 5
MAX_RENT = 1200            # basic rent (netRent), same as Codomo and Magis
MAX_HOME_MESSAGES = 5
PROVINCES = ("Noord-Brabant", "Utrecht")
WONINGSOORT = "1"
STATE_FILE = Path(__file__).with_name("plaza_state.json")
DEBUG_FILE = Path(__file__).with_name("plaza_debug.json")
USER_AGENT = "personal-rental-monitor/1.0 (a few requests per run)"

# the same request the Plaza page sends: rental homes only, no home swaps
PAYLOAD = {
    "filters": {"$and": [{"$and": [{"land.id": {"$eq": "524"}}]}]},
    "hidden-filters": {"$and": [
        {"dwellingType.categorie": {"$eq": "woning"}},
        {"rentBuy": {"$eq": "Huur"}},
        {"isExtraAanbod": {"$eq": ""}},
        {"isWoningruil": {"$eq": ""}},
    ]},
}

# travel times: to the station that matters in each city (lat, lon)
STATIONS = {
    "Eindhoven": [("🚉", "CS", (51.4438, 5.4787)), ("🏫", "TU/e", (51.4512, 5.4837))],  # bus 305 stops
    "Den Bosch": [("🚉", "Den Bosch CS", (51.6905, 5.2936))],
    "Tilburg": [("🚉", "Tilburg station", (51.5603, 5.0836))],
    "Helmond": [("🚉", "Helmond station", (51.4758, 5.6614))],
    "Breda": [("🚉", "Breda station", (51.5955, 4.7797))],
    "Utrecht": [("🚉", "Utrecht Centraal", (52.0894, 5.1101))],
}
GEO_CITY = {"Den Bosch": "'s-Hertogenbosch"}


class Problem(Exception):
    def __init__(self, kind: str, text: str):
        super().__init__(text)
        self.kind = kind
        self.text = text


# ---------- reading Plaza ----------

def ask_plaza(page: int) -> dict:
    try:
        r = requests.post(API, params={"limit": PAGE_SIZE, "locale": "en_GB", "page": page,
                                       "sort": "-publicationDate"},
                          json=PAYLOAD, timeout=30,
                          headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                   "Content-Type": "application/json", "Origin": SITE,
                                   "Referer": SITE + "/en/availables-places/living-place"})
    except requests.RequestException as e:
        raise Problem("unreachable", f"Can't reach Plaza ({type(e).__name__})")
    if r.status_code in (403, 429):
        raise Problem("blocked", f"Plaza refused the request (HTTP {r.status_code})")
    if r.status_code != 200:
        raise Problem("unreachable", f"Plaza answered HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        DEBUG_FILE.write_text(r.text[:200000], encoding="utf-8")
        raise Problem("changed", "Plaza's answer is not JSON any more, I can't read it")
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        DEBUG_FILE.write_text(json.dumps(data, indent=1)[:200000], encoding="utf-8")
        raise Problem("changed", "Plaza's answer looks different, I can't read it")
    return data


def read_all() -> tuple[list[dict], bool]:
    """All rental homes Plaza lists now. Second value: True if I may have missed some."""
    local = os.environ.get("LOCAL_JSON")
    if local:
        return json.loads(Path(local).read_text(encoding="utf-8"))["data"], False
    items: list[dict] = []
    for page in range(MAX_PAGES):
        batch = ask_plaza(page)["data"]
        items += batch
        if len(batch) < PAGE_SIZE:
            return items, False
    return items, True     # still full pages after MAX_PAGES


# ---------- reading one home ----------

def name_of(x) -> str:
    """Plaza fields are often {"id": .., "name": .., "localizedName": ..}."""
    if isinstance(x, dict):
        for k in ("localizedName", "localizedNaam", "name", "naam", "code"):
            if x.get(k):
                return str(x[k])
        return ""
    return str(x or "")


def city_of(item: dict) -> str:
    c = name_of(item.get("city")) or item.get("gemeenteGeoLocatieNaam") or name_of(item.get("municipality"))
    return "Den Bosch" if c in ("'s-Hertogenbosch", "s-Hertogenbosch", "Den Bosch") else c


def province_of(item: dict) -> str | None:
    for key in ("regio", "region", "province", "provincie"):
        if n := name_of(item.get(key)):
            return n
    return None


def woningsoort_id(item: dict) -> str | None:
    w = item.get("woningsoort")
    if isinstance(w, dict) and w.get("id") is not None:
        return str(w["id"])
    return None


def number(x) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def address(item: dict) -> str:
    parts = [str(item.get(k) or "").strip() for k in ("street", "houseNumber", "houseNumberAddition")]
    return " ".join(p for p in parts if p)


def link(item: dict) -> str:
    key = item.get("urlKey")
    if not key:
        slug = re.sub(r"[^a-z0-9]+", "-", f"{address(item)} {city_of(item)}".lower()).strip("-")
        key = f"{item.get('id')}-{slug}"
    return f"{SITE}/en/availables-places/living-place/details/{key}"


def matches_search(item: dict) -> tuple[bool, list[str]]:
    """Does the home fit your search link? Unknown fields don't hide a home; they add a ⚠️."""
    warn = []
    prov = province_of(item)
    if prov is None:
        warn.append("⚠️ Province not in Plaza's data")
    elif not any(p.lower() in prov.lower() for p in PROVINCES):
        return False, []
    w = woningsoort_id(item)
    if w is None:
        warn.append("⚠️ Home type not in Plaza's data")
    elif w != WONINGSOORT:
        return False, []
    return True, warn


# ---------- travel time ----------

PLACES: dict = {}    # "street, city" -> [lat, lon, rough]; kept in plaza_state.json


def route_minutes(lat: float, lon: float, to: tuple[float, float], mode: str) -> int:
    url = ROUTER.format(mode=mode, a=f"{lon},{lat}", b=f"{to[1]},{to[0]}")
    r = requests.get(url, params={"overview": "false"}, headers={"User-Agent": GEO_USER_AGENT}, timeout=20)
    r.raise_for_status()
    data = r.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise ValueError(f"router answered {data.get('code')}")
    return max(1, round(data["routes"][0]["duration"] / 60))


def travel_lines(item: dict) -> list[str]:
    city = city_of(item)
    if city not in STATIONS:
        return []                       # no station set for this city
    street = " ".join(str(item.get(k) or "") for k in ("street", "houseNumber")).strip()
    if not street:
        return ["⚠️ Address not found, no travel times"]
    key = f"{street}, {city}"
    geo = GEO_CITY.get(city, city)
    try:
        if key not in PLACES:
            lat, lon = number(item.get("latitude")), number(item.get("longitude"))
            point, rough = ((lat, lon) if lat and lon else geocode(street, geo)), False
            if point is None:
                point, rough = geocode(re.sub(r"\s+\d.*$", "", street), geo), True
            if point is None:
                return ["⚠️ Address not found on map"]
            PLACES[key] = [point[0], point[1], rough]
        lat, lon, rough = PLACES[key]
        approx = "≈" if rough else ""
        lines = []
        for icon, label, at in STATIONS[city]:
            bike = route_minutes(lat, lon, at, "bike")
            walk = route_minutes(lat, lon, at, "foot")
            lines.append(f"{icon} {label}: 🚲 {approx}{bike} min · 🚶 {approx}{walk} min")
        return lines
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        print(f"Travel time failed for {key}: {type(e).__name__}")
        return ["⚠️ Travel times unknown"]


# ---------- messages ----------

def euro(x: float | None) -> str:
    return "?" if x is None else f"€{x:,.0f}"


def basic_rent(item: dict) -> float | None:
    return number(item.get("netRent"))


def home_text(item: dict, warn: list[str]) -> str:
    city = city_of(item) or "?"
    lines = [f"🆕 Plaza · {city}", f"🏠 {address(item) or 'Address not shown'}"]
    lines += warn
    rent, total = basic_rent(item), number(item.get("totalRent"))
    if rent is None and total is None:
        lines.append("⚠️ Rent not found")
    else:
        if rent is not None:
            lines.append(f"💶 {euro(rent)} basic rent")
        else:
            lines.append("⚠️ Basic rent not shown")
        if total is not None and total != rent:
            lines.append(f"💶 {euro(total)}/month all-in")
    kind = name_of(item.get("dwellingType")) or name_of(item.get("woningsoort"))
    area = number(item.get("areaDwelling"))
    floor = name_of(item.get("floor"))
    size = " · ".join(x for x in [kind, f"{area:g} m²" if area else "", floor] if x)
    if size:
        lines.append(f"📐 {size}")
    if day := item.get("availableFromDate"):
        lines.append(f"📅 From {str(day)[:10]}")
    lines += travel_lines(item)
    lines.append(link(item))
    return "\n".join(lines)


OUTBOX: list = []    # messages that failed; kept in plaza_state.json, sent next run


def safe_send(text: str) -> bool:
    try:
        send(text)
        return True
    except RuntimeError as e:
        print(f"Message failed, will retry next run: {e}")
        OUTBOX.append(text)
        return False


def resend_outbox(state: dict) -> None:
    mark = "⏰ Delayed (sending failed earlier)\n"
    for text in state.get("outbox") or []:
        safe_send(mark + text.removeprefix(mark))
    state["outbox"] = []


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"listed": {}, "problem": None, "started": False}


def save_state(state: dict) -> None:
    state["outbox"] = ((state.get("outbox") or []) + OUTBOX)[-20:]
    OUTBOX.clear()
    state["places"] = PLACES
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True, ensure_ascii=False) + "\n")


# ---------- main ----------

def run() -> int:
    test = os.environ.get("TEST") == "true"
    state = load_state()
    PLACES.update(state.get("places", {}))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")

    try:
        items, partial = read_all()
    except Problem as p:
        print(f"PROBLEM [{p.kind}]: {p.text}")
        if test:
            safe_send(f"🧪 Plaza test failed\n⚠️ {p.text}")
        elif state.get("problem") != p.kind:
            safe_send(f"⚠️ Plaza monitor\n{p.text}\nI keep trying. Codomo is not affected.")
            state["problem"] = p.kind
            save_state(state)
        return 0

    fits = []
    for item in items:
        ok, warn = matches_search(item)
        if ok:
            fits.append((item, warn))
    cheap = [(i, w) for i, w in fits if (basic_rent(i) or number(i.get("totalRent")) or 0) <= MAX_RENT]
    print(f"Plaza lists {len(items)} rental homes, {len(fits)} fit the search, {len(cheap)} under budget"
          + (" (maybe more pages)" if partial else ""))

    if test:
        kinds = sorted({f"{woningsoort_id(i)}={name_of(i.get('woningsoort'))}" for i in items})
        provs = sorted({province_of(i) or "?" for i in items})
        safe_send("\n".join(["🧪 Plaza test, real data",
                             f"{len(items)} rental homes on Plaza",
                             f"{len(fits)} in Noord-Brabant/Utrecht with your home type",
                             f"{len(cheap)} under {euro(MAX_RENT)}",
                             f"Types seen: {', '.join(kinds) or '?'}",
                             f"Provinces seen: {', '.join(provs)}"]))
        for item, warn in cheap[:2]:
            safe_send("🧪 Test\n" + home_text(item, warn))
        return 0

    resend_outbox(state)
    if state.get("problem"):
        safe_send("✅ Plaza monitor works again")
        state["problem"] = None

    known: dict = state.get("listed", {})
    now_ids = {str(i.get("id")) for i in items}
    new_cheap = [(i, w) for i, w in cheap if str(i.get("id")) not in known]
    new_pricey = [i for i, w in fits if str(i.get("id")) not in known and (i, w) not in cheap]
    first_run = not state.get("started")

    if first_run:
        safe_send(f"✅ Plaza monitor started (inside the Codomo run)\n"
                  f"{len(fits)} Noord-Brabant/Utrecht homes listed now, {len(cheap)} under {euro(MAX_RENT)}\n"
                  f"From now on I only tell you about new ones.\n{SEARCH_URL}")
    else:
        caller, result = None, {}
        if new_cheap:
            first = new_cheap[0][0]
            rent = basic_rent(first) or number(first.get("totalRent"))
            say = (f"New Plaza home in {city_of(first) or 'Brabant'}"
                   + (f", {rent:.0f} euro" if rent else "") + ". Check Telegram."
                   if len(new_cheap) == 1 else
                   f"{len(new_cheap)} new Plaza homes. For example in {city_of(first)}. Check Telegram.")
            caller = threading.Thread(target=lambda: result.update(problem=call(say)))
            caller.start()
        for item, warn in new_cheap[:MAX_HOME_MESSAGES]:
            safe_send(home_text(item, warn))
        if len(new_cheap) > MAX_HOME_MESSAGES:
            safe_send(f"➕ {len(new_cheap) - MAX_HOME_MESSAGES} more new Plaza homes\n{SEARCH_URL}")
        if new_pricey:
            safe_send(f"➕ {len(new_pricey)} new Plaza home(s) over {euro(MAX_RENT)}\n{SEARCH_URL}")
        if caller is not None:
            caller.join(timeout=240)
            if problem := result.get("problem", "no answer from Twilio in time"):
                safe_send(f"⚠️ Plaza phone call failed\n{problem}")

    # keep only homes listed now; if I may have missed pages, keep the old ones too
    listed = {k: v for k, v in known.items() if k in now_ids or partial}
    for i in items:
        listed.setdefault(str(i.get("id")), stamp)
    state["listed"] = listed
    state["started"] = True
    save_state(state)
    return 0


def main() -> int:
    try:
        return run()
    except Exception as e:      # never let Plaza break the Codomo workflow
        print(f"Plaza monitor crashed: {type(e).__name__}: {e}")
        try:
            state = load_state()
            if state.get("problem") != "crash":      # tell once, not every run
                safe_send(f"⚠️ Plaza monitor crashed ({type(e).__name__}). Codomo is not affected.")
                state["problem"] = "crash"
                save_state(state)
        except Exception:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
