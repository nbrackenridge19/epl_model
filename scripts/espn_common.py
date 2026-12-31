"""
Small ESPN helpers shared by espn_xg.py and auto_add_players.py. No database access here.
"""

import time
import unicodedata

import requests

SITE = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/eng.1"
CORE = "https://sports.core.api.espn.com/v2/sports/soccer/leagues/eng.1"

# Same mapping as the lineup poller, odds scraper and results ingest.
ESPN_NAME_TO_CODE = {
    "Arsenal": "ars", "Aston Villa": "avl", "AFC Bournemouth": "bou", "Brentford": "bre",
    "Brighton & Hove Albion": "bri", "Burnley": "bur", "Chelsea": "che",
    "Crystal Palace": "cry", "Everton": "eve", "Fulham": "ful", "Leeds United": "lee",
    "Liverpool": "liv", "Manchester City": "mci", "Manchester United": "man",
    "Newcastle United": "new", "Nottingham Forest": "ntf", "Sunderland": "sun",
    "Tottenham Hotspur": "tot", "West Ham United": "whm", "Wolverhampton Wanderers": "wol",
    "Coventry City": "cov", "Hull City": "hul", "Ipswich Town": "ips",
}

_S = requests.Session()
_S.headers.update({"User-Agent": "Mozilla/5.0", "Accept": "application/json"})

_TRANSLIT = str.maketrans({"ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "đ": "d", "Đ": "d", "æ": "ae", "Æ": "ae",
                           "œ": "oe", "Œ": "oe", "ß": "ss", "ı": "i", "þ": "th", "ð": "d"})


def norm_name(name):
    """Lowercase, accents and punctuation removed, single spaces."""
    s = unicodedata.normalize("NFKD", (name or "").translate(_TRANSLIT))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = "".join(c if c.isalnum() else " " for c in s)
    return " ".join(s.split())


def get_json(url, params=None, tries=3, timeout=20):
    last = None
    for attempt in range(tries):
        try:
            r = _S.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001  network or JSON error
            last = f"{type(e).__name__}: {str(e)[:100]}"
        if attempt < tries - 1:
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"ESPN fetch failed for {url}: {last}")


def scoreboard(match_date):
    """{(home_code, away_code): {event_id, final, home_espn_id, away_espn_id}} for one match date."""
    data = get_json(f"{SITE}/scoreboard", {"dates": match_date.strftime("%Y%m%d")})
    out = {}
    for ev in data.get("events") or []:
        comps = ev.get("competitions") or []
        if not ev.get("id") or not comps:
            continue
        sides = {c.get("homeAway"): c for c in comps[0].get("competitors") or []}
        if "home" not in sides or "away" not in sides:
            continue
        codes = tuple(ESPN_NAME_TO_CODE.get((sides[s].get("team") or {}).get("displayName")) for s in ("home", "away"))
        status = (comps[0].get("status") or ev.get("status") or {}).get("type") or {}
        out[codes] = {
            "event_id": str(ev["id"]),
            "final": bool(status.get("completed")),
            "home_espn_id": str(sides["home"].get("id") or sides["home"]["team"]["id"]),
            "away_espn_id": str(sides["away"].get("id") or sides["away"]["team"]["id"]),
        }
    return out
