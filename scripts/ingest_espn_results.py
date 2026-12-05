"""
EPL model: ESPN results ingest, PHASE 2 (read-only dry run + parity report).

Replaces what scrape_fbref_matches.py reads from FBref match reports. In this phase it WRITES NOTHING except,
when DRY_RUN=false, matches.espn_event_id (NULL-only, one column, unique). Everything else is read and compared:

  for each match on or before today in SEASON:
    1. find its ESPN event (scoreboard by date, matched on home/away team code)
    2. fetch the ESPN summary and parse score, starters, bench, formation, possession, attendance
    3. resolve every ESPN player name to an existing players row, read-only (see resolve())
    4. derive each player's minutes from the substitution / red-card clocks
    5. compare all of it with the rows already in the database and print a parity report

The comparison is the Phase 3 parity test, so one run answers the Phase 2 gate (runs clean, writes nothing) and
shows the Phase 3 numbers. Thresholds (from the plan):
    scores            all equal
    names             0 unresolved
    starters          >= 99% of players match
    bench             >= 98% overlap
    minutes           <= 1% of player-matches differ by more than 1 minute; team totals within 1%
    formation         every differing pair listed for the one-time manual mapping
For a season whose possession and attendance came from FBref (e.g. SEASON=2526 with MAX_MATCHES=40) it also
reports ESPN-vs-FBref possession and attendance drift. For 2026-27 those two were filled from ESPN, so they are
identical by construction and the report says so.

The write path for NEW matches (insert score, lineup, minutes with data_source='espn') is added in Phase 4,
after the parity numbers are accepted. If DRY_RUN=false is set today, only espn_event_id is written.

Environment: DATABASE_URL (required), SEASON (default 2627), DRY_RUN (default true, printed at start),
MAX_MATCHES (optional: sample spread across the season), OUT_DIR (default ingest_out),
ESPN_USE_PROXY (default false; true routes ESPN through SCRAPERAPI_PROXY_URL).

Run:  python scripts/ingest_espn_results.py
"""

import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import date

import requests
import urllib3
from sqlalchemy import create_engine, text

from formation_map import to_fbref_formation

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DATABASE_URL = os.environ["DATABASE_URL"]
SEASON = int(os.environ.get("SEASON", "2627"))
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
MAX_MATCHES = int(os.environ["MAX_MATCHES"]) if os.environ.get("MAX_MATCHES", "").strip() else None
OUT_DIR = os.environ.get("OUT_DIR", "ingest_out")
INSPECT = [x.strip() for x in os.environ.get("INSPECT", "").split(",") if x.strip()]
USE_PROXY = os.environ.get("ESPN_USE_PROXY", "false").strip().lower() == "true"
PROXY_URL = os.environ.get("SCRAPERAPI_PROXY_URL") if USE_PROXY else None

SITEWEB = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/eng.1"
SITE = "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1"
BASES = [SITEWEB, SITE]  # tried in order; the probe showed both answer from runners

# Same authoritative mapping the lineup poller and odds scraper use, plus 2026-27 promoted teams.
ESPN_NAME_TO_CODE = {
    "Arsenal": "ars", "Aston Villa": "avl", "AFC Bournemouth": "bou", "Brentford": "bre",
    "Brighton & Hove Albion": "bri", "Burnley": "bur", "Chelsea": "che",
    "Crystal Palace": "cry", "Everton": "eve", "Fulham": "ful", "Leeds United": "lee",
    "Liverpool": "liv", "Manchester City": "mci", "Manchester United": "man",
    "Newcastle United": "new", "Nottingham Forest": "ntf", "Sunderland": "sun",
    "Tottenham Hotspur": "tot", "West Ham United": "whm", "Wolverhampton Wanderers": "wol",
    "Coventry City": "cov", "Hull City": "hul", "Ipswich Town": "ips",
}

S = requests.Session()
S.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                  "Accept": "application/json"})


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ HTTP

def fetch_json(path, params=None, tries=3):
    """GET <base><path> as JSON, trying each base host, retrying a few times. Raises on total failure."""
    last = None
    for attempt in range(tries):
        for base in BASES:
            try:
                kw = {"params": params, "timeout": 20}
                if PROXY_URL:
                    kw.update(proxies={"http": PROXY_URL, "https": PROXY_URL}, verify=False, timeout=60)
                r = S.get(base + path, **kw)
                if r.status_code == 200:
                    return r.json()
                last = f"HTTP {r.status_code}"
            except Exception as e:  # network or JSON error
                last = f"{type(e).__name__}: {str(e)[:100]}"
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"ESPN fetch failed for {path}: {last}")


# ------------------------------------------------------------------ names

_TRANSLIT = str.maketrans({"ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "đ": "d", "Đ": "d", "æ": "ae", "Æ": "ae",
                           "œ": "oe", "Œ": "oe", "ß": "ss", "ı": "i", "þ": "th", "ð": "d"})


def norm_exact(name):
    return (name or "").strip().lower()


def norm_accent(name):
    """Lowercase, accents and diacritics removed, punctuation spaced out: 'Lukáš Horníček' == 'lukas hornicek'.
    This is the check that was missing when 'Horníček' and 'Hornícek' became two different players."""
    s = (name or "").strip().translate(_TRANSLIT)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class PlayerIndex:
    """In-memory, read-only copy of players, aliases and which team each player has evidence for."""

    def __init__(self, conn):
        self.exact = defaultdict(set)
        self.accent = defaultdict(set)
        self.team_ev = defaultdict(set)
        self.display = {}
        for pid, fb, es in conn.execute(text("select id, fbref_name, espn_name from players")):
            self.display[pid] = fb
            for n in (fb, es):
                if n:
                    self.exact[norm_exact(n)].add(pid)
                    self.accent[norm_accent(n)].add(pid)
        for pid, alias in conn.execute(text("select player_id, alias from player_aliases")):
            if alias:
                self.exact[norm_exact(alias)].add(pid)
                self.accent[norm_accent(alias)].add(pid)
        for pid, tid in conn.execute(text("select distinct player_id, team_id from player_match_appearances")):
            self.team_ev[pid].add(tid)
        for pid, tid in conn.execute(text("select distinct player_id, team_id from player_ratings")):
            self.team_ev[pid].add(tid)

    def resolve(self, name, team_id):
        """Returns (player_id or None, how). NEVER creates a player: an unresolved name is reported, not guessed.
        Order: exact name + team evidence, accent-insensitive name + team evidence, then a name that is
        unique across all players (a first appearance for a new club). A name shared by several players with
        no team evidence is 'ambiguous'."""
        e, a = norm_exact(name), norm_accent(name)
        cands = [p for p in self.exact.get(e, ()) if team_id in self.team_ev[p]]
        if len(cands) == 1:
            return cands[0], "exact+team"
        cands = [p for p in self.accent.get(a, ()) if team_id in self.team_ev[p]]
        if len(cands) == 1:
            return cands[0], "accent+team"
        if len(cands) > 1:
            return None, "ambiguous"
        ids = self.exact.get(e, set())
        if len(ids) == 1:
            return next(iter(ids)), "exact-unique"
        ids = self.accent.get(a, set())
        if len(ids) == 1:
            return next(iter(ids)), "accent-unique"
        return None, "ambiguous" if ids or self.exact.get(e) else "new"


# ------------------------------------------------------------------ ESPN parsing

def clock_base(clock):
    """ESPN clock -> base minute. "89'" -> 89, "45'+2'" -> 45 (stoppage is ignored, as FBref does). None if unparsed."""
    raw = clock.get("displayValue") if isinstance(clock, dict) else clock
    if raw is None and isinstance(clock, dict) and clock.get("value") is not None:
        try:
            return int(float(clock["value"]) // 60)
        except (TypeError, ValueError):
            return None
    m = re.match(r"^\s*(\d+)", str(raw or ""))
    return int(m.group(1)) if m else None


def player_events(p):
    out = []
    for pl in p.get("plays") or []:
        if pl.get("substitution"):
            out.append(("sub", clock_base(pl.get("clock"))))
        elif pl.get("redCard"):
            out.append(("red", clock_base(pl.get("clock"))))
    return out


def derive_minutes(p):
    """Minutes from the roster entry's own events, capped at 90 like the FBref figures stored today.
    Starter: plays until his first event (substitution off or red card), else 90.
    Bench:   comes on at his first substitution event and leaves at the NEXT event of either kind
             (substituted off, or sent off), else plays to 90. A red card after coming on used to be ignored,
             which turned Bentancur's 66'-78' (12 min) into 24 in the first parity run."""
    ev = [e for e in player_events(p) if e[1] is not None]
    if p.get("starter"):
        return min(ev[0][1], 90) if ev else 90
    on_idx = next((i for i, e in enumerate(ev) if e[0] == "sub"), None)
    if on_idx is None:
        return 0
    start = min(ev[on_idx][1], 90)
    leave = min(ev[on_idx + 1][1], 90) if len(ev) > on_idx + 1 else 90
    return max(leave - start, 0)


def formation_of(r):
    f = r.get("formation")
    if isinstance(f, dict):
        return f.get("displayName") or f.get("name")
    return f


def stat_value(stats, name):
    for st in stats or []:
        if st.get("name") == name:
            for k in ("value", "displayValue"):
                v = st.get(k)
                if v not in (None, ""):
                    try:
                        return float(str(v).replace("%", "").replace(",", ""))
                    except ValueError:
                        pass
    return None


def parse_summary(s):
    """Normalised view of one ESPN summary. Raises ValueError if the shape is not what we expect."""
    rosters = s.get("rosters") or []
    if len(rosters) != 2:
        raise ValueError(f"expected 2 rosters, found {len(rosters)}")
    sides = {}
    for r in rosters:
        side = r.get("homeAway")
        if side not in ("home", "away"):
            raise ValueError(f"roster without homeAway: {side!r}")
        players = []
        for p in r.get("roster") or []:
            ath = p.get("athlete") or {}
            name = ath.get("fullName") or ath.get("displayName")
            if not name:
                continue
            players.append({"name": name, "starter": bool(p.get("starter")), "minutes": derive_minutes(p),
                            "events": player_events(p)})
        sides[side] = {"players": players, "formation": formation_of(r)}
    teams = (s.get("boxscore") or {}).get("teams") or []
    poss = {}
    for t in teams:
        v = stat_value(t.get("statistics"), "possessionPct")
        if t.get("homeAway") in ("home", "away") and v is not None:
            poss[t["homeAway"]] = v
    # boxscore.teams may omit homeAway; fall back to the order used by rosters if both values exist
    if len(poss) != 2 and len(teams) == 2:
        vals = [stat_value(t.get("statistics"), "possessionPct") for t in teams]
        if all(v is not None for v in vals):
            poss = {"home": vals[0], "away": vals[1]}
    att = (s.get("gameInfo") or {}).get("attendance")
    return {"sides": sides, "possession": poss, "attendance": int(att) if att not in (None, "", 0) else None}


def validate(parsed):
    """Problems that must block a future write. Empty list = clean."""
    probs = []
    for side, d in parsed["sides"].items():
        n_start = sum(1 for p in d["players"] if p["starter"])
        if n_start != 11:
            probs.append(f"{side}: {n_start} starters")
        bad = [p["name"] for p in d["players"] if not 0 <= p["minutes"] <= 98]
        if bad:
            probs.append(f"{side}: minutes out of range for {bad[:3]}")
        if any(m is None for p in d["players"] for _, m in p["events"]):
            probs.append(f"{side}: unparsed event clock")
    pos = parsed["possession"]
    if len(pos) == 2 and not 99 <= pos["home"] + pos["away"] <= 101:
        probs.append(f"possession sums to {pos['home'] + pos['away']}")
    return probs


# ------------------------------------------------------------------ scoreboard

def scoreboard_events(d):
    sb = fetch_json("/scoreboard", {"dates": d.strftime("%Y%m%d")})
    out = {}
    for ev in sb.get("events", []) or []:
        comps = ev.get("competitions") or []
        if not comps:
            continue
        cs = comps[0].get("competitors") or []
        h = next((c for c in cs if c.get("homeAway") == "home"), None)
        a = next((c for c in cs if c.get("homeAway") == "away"), None)
        if not h or not a:
            continue
        hc = ESPN_NAME_TO_CODE.get((h.get("team") or {}).get("displayName"))
        ac = ESPN_NAME_TO_CODE.get((a.get("team") or {}).get("displayName"))
        if not hc or not ac:
            log(f"  ! unmapped ESPN team name(s): {(h.get('team') or {}).get('displayName')!r} / "
                f"{(a.get('team') or {}).get('displayName')!r}")
            continue
        stype = ((ev.get("status") or comps[0].get("status") or {}).get("type") or {})
        try:
            hs, as_ = int(h.get("score")), int(a.get("score"))
        except (TypeError, ValueError):
            hs = as_ = None
        out[(hc, ac)] = {"id": ev.get("id"), "final": bool(stype.get("completed")) and
                         stype.get("name") == "STATUS_FULL_TIME", "status": stype.get("name"),
                         "score": (hs, as_)}
    return out


# ------------------------------------------------------------------ main

def load_matches(conn):
    return conn.execute(text("""
        select m.id, m.match_date, m.status, m.home_goals, m.away_goals, m.attendance, m.espn_event_id,
               m.home_team_id, m.away_team_id, ht.code hc, at.code ac
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
         where m.season = :s and m.match_date <= current_date
         order by m.match_date, ht.code"""), {"s": SEASON}).fetchall()


def load_stored(conn, match_id):
    apps = conn.execute(text("""
        select player_id, team_id, status, minutes_played from player_match_appearances where match_id = :m"""),
        {"m": match_id}).fetchall()
    stats = conn.execute(text("""
        select team_id, formation, possession from match_team_stats where match_id = :m"""),
        {"m": match_id}).fetchall()
    return apps, {t: (f, p) for t, f, p in stats}


def inspect_events(event_ids):
    """Dump the raw roster events behind the derived minutes for given ESPN event ids. Read-only, no database."""
    os.makedirs(OUT_DIR, exist_ok=True)
    for eid in event_ids:
        s = fetch_json("/summary", {"event": eid})
        dump = []
        for r in s.get("rosters") or []:
            for p in r.get("roster") or []:
                plays = p.get("plays") or []
                if not plays and p.get("starter"):
                    continue
                dump.append({"side": r.get("homeAway"), "name": (p.get("athlete") or {}).get("fullName"),
                             "starter": p.get("starter"), "derived_minutes": derive_minutes(p), "plays": plays})
        path = os.path.join(OUT_DIR, f"inspect_{eid}.json")
        with open(path, "w") as fh:
            json.dump(dump, fh, indent=1)
        log(f"INSPECT {eid}: {len(dump)} players with events (full detail in {path})")
        for d in dump:
            evs = [(("sub" if x.get("substitution") else "red" if x.get("redCard") else "yellow" if x.get("yellowCard") else "other"),
                    (x.get("clock") or {}).get("displayValue")) for x in d["plays"]]
            log(f"  {d['side']:<4} {'S' if d['starter'] else 'B'} {d['name']:<28} derived={d['derived_minutes']:>3}  events={evs}")


def main():
    if INSPECT:
        inspect_events(INSPECT)
        return
    log(f"ingest_espn_results season={SEASON} DRY_RUN={DRY_RUN} max_matches={MAX_MATCHES} proxy={bool(PROXY_URL)}")
    if not DRY_RUN:
        log("DRY_RUN=false: in Phase 2 the only write is matches.espn_event_id (NULL-only).")
    os.makedirs(OUT_DIR, exist_ok=True)
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)

    with engine.connect() as conn:
        idx = PlayerIndex(conn)
        rows = load_matches(conn)
    log(f"{len(rows)} matches on or before today; {len(idx.display)} players indexed")

    if MAX_MATCHES:
        step = max(1, len(rows) // MAX_MATCHES)
        rows = rows[::step][:MAX_MATCHES]
        log(f"sampling {len(rows)} matches spread across the season")

    by_date = defaultdict(list)
    for r in rows:
        by_date[r.match_date].append(r)

    A = Counter()                      # aggregate counters
    unresolved, formation_pairs, problems, event_writes = [], Counter(), [], []
    lineup_diffs = []                  # one entry per team-match whose starters or bench differ
    poss_diffs, att_diffs, team_min_diffs, worst_min = [], [], [], []
    how = Counter()

    for d in sorted(by_date):
        try:
            events = scoreboard_events(d)
        except Exception as e:
            problems.append(f"{d}: scoreboard failed: {e}")
            continue
        for r in by_date[d]:
            tag = f"{d} {r.hc}-{r.ac}"
            ev = events.get((r.hc, r.ac))
            if not ev:
                problems.append(f"{tag}: no ESPN event on the scoreboard")
                continue
            A["event_found"] += 1
            if r.espn_event_id is None:
                event_writes.append((r.id, ev["id"]))
            elif r.espn_event_id != ev["id"]:
                problems.append(f"{tag}: stored espn_event_id {r.espn_event_id} differs from ESPN {ev['id']}")
            if not ev["final"]:
                A["not_final"] += 1
                if r.status == "completed":
                    problems.append(f"{tag}: stored as completed but ESPN status is {ev['status']}")
                continue

            try:
                parsed = parse_summary(fetch_json("/summary", {"event": ev["id"]}))
            except Exception as e:
                problems.append(f"{tag}: summary failed: {e}")
                continue
            time.sleep(0.25)
            A["parsed"] += 1

            for pr in validate(parsed):
                problems.append(f"{tag}: validation: {pr}")

            # --- resolve names (read-only)
            team_of = {"home": r.home_team_id, "away": r.away_team_id}
            resolved = {}  # side -> list of (player dict, pid)
            for side, dd in parsed["sides"].items():
                lst = []
                seen = {}
                for p in dd["players"]:
                    pid, h = idx.resolve(p["name"], team_of[side])
                    how[h] += 1
                    if pid is None:
                        unresolved.append(f"{tag} {side}: {p['name']!r} ({h})")
                    elif pid in seen:
                        problems.append(f"{tag} {side}: {p['name']!r} and {seen[pid]!r} resolve to the same player")
                    else:
                        seen[pid] = p["name"]
                    lst.append((p, pid))
                resolved[side] = lst

            if r.status != "completed":
                A["new_result"] += 1       # ESPN is final, database is not: would be a new write in Phase 4
                continue

            # --- compare with stored rows
            A["compared"] += 1
            if ev["score"] == (r.home_goals, r.away_goals):
                A["score_equal"] += 1
            else:
                problems.append(f"{tag}: score ESPN {ev['score']} vs stored {(r.home_goals, r.away_goals)}")

            with engine.connect() as conn:
                apps, stats = load_stored(conn, r.id)
            stored = defaultdict(dict)
            for pid, tid, status, mins in apps:
                stored[tid][pid] = (status, mins or 0)

            for side in ("home", "away"):
                tid = team_of[side]
                st = stored.get(tid, {})
                espn_start = {pid for p, pid in resolved[side] if p["starter"] and pid}
                st_start = {pid for pid, (s, _) in st.items() if s == 2}
                espn_bench = {pid for p, pid in resolved[side] if not p["starter"] and pid}
                st_bench = {pid for pid, (s, _) in st.items() if s == 1}
                # explicit size check on BOTH sources: exactly 11 starters per team-match, never inferred from totals
                if len(st_start) != 11:
                    A["bad_size_stored"] += 1
                    problems.append(f"{tag} {side}: stored has {len(st_start)} starters (expected 11)")
                if len(espn_start) != 11:
                    A["bad_size_espn"] += 1
                    problems.append(f"{tag} {side}: ESPN has {len(espn_start)} resolved starters (expected 11)")
                A["starters_total"] += len(st_start)
                A["starters_match"] += len(espn_start & st_start)
                A["bench_total"] += len(st_bench)
                A["bench_match"] += len(espn_bench & st_bench)
                A["team_matches"] += 1
                A["team_starters_identical"] += 1 if espn_start == st_start else 0

                if espn_start != st_start or espn_bench != st_bench:
                    espn_by = {pid: p for p, pid in resolved[side] if pid}
                    nm = lambda pid: idx.display.get(pid, str(pid))

                    def espn_role(pid):
                        p = espn_by.get(pid)
                        return "not in ESPN squad" if p is None else ("ESPN starter" if p["starter"] else f"ESPN bench ({p['minutes']}m)")

                    def stored_role(pid):
                        if pid not in st:
                            return "not in stored squad"
                        s_, m_ = st[pid]
                        return ("stored starter" if s_ == 2 else "stored bench") + f" ({m_}m)"

                    lineup_diffs.append({
                        "match": tag, "side": side,
                        "starter_stored_only": [f"{nm(x)} [{espn_role(x)}]" for x in sorted(st_start - espn_start)],
                        "starter_espn_only":   [f"{nm(x)} [{stored_role(x)}]" for x in sorted(espn_start - st_start)],
                        "bench_stored_only":   [f"{nm(x)} [{espn_role(x)}]" for x in sorted(st_bench - espn_bench)],
                        "bench_espn_only":     [f"{nm(x)} [{stored_role(x)}]" for x in sorted(espn_bench - st_bench)],
                    })

                for p, pid in resolved[side]:
                    if pid in st:
                        diff = abs(p["minutes"] - st[pid][1])
                        A["minute_pairs"] += 1
                        A["minute_pairs_off"] += 1 if diff > 1 else 0
                        if diff > 1:
                            worst_min.append((diff, f"{tag} {side}", p["name"], p["minutes"], st[pid][1]))
                tot_e = sum(p["minutes"] for p, _ in resolved[side])   # whole team, matched or not
                tot_s = sum(m for _, m in st.values())
                if tot_s:
                    team_min_diffs.append((abs(tot_e - tot_s) / tot_s, f"{tag} {side}", tot_e, tot_s))

                sf, sp = stats.get(tid, (None, None))
                ef = to_fbref_formation(parsed["sides"][side]["formation"])   # FBref vocabulary wins
                if sf and ef and sf != ef:
                    formation_pairs[(sf, ef)] += 1
                A["formation_compared"] += 1 if (sf and ef) else 0
                A["formation_equal"] += 1 if (sf and ef and sf == ef) else 0
                ep = parsed["possession"].get(side)
                if sp is not None and ep is not None:
                    poss_diffs.append(ep - float(sp))
            if r.attendance and parsed["attendance"]:
                att_diffs.append(abs(parsed["attendance"] - r.attendance) / r.attendance)

    # ---------------------------------------------------------------- report
    log("\n" + "=" * 72)
    log("PARITY REPORT")
    log("=" * 72)
    log(f"matches with an ESPN event: {A['event_found']} / {len(rows)}; final: {A['parsed']}; "
        f"not final: {A['not_final']}; ESPN final but not completed in DB: {A['new_result']}")
    log(f"name resolution: {dict(how)}")

    def verdict(ok_):
        return "PASS" if ok_ else "FAIL"

    n = A["compared"]
    log(f"\nscores equal                  {A['score_equal']:>5} / {n}            {verdict(A['score_equal'] == n and n > 0)}")
    log(f"unresolved or ambiguous names {len(unresolved):>5}                    {verdict(len(unresolved) == 0)}")
    sp_ = 100 * A["starters_match"] / A["starters_total"] if A["starters_total"] else 0
    bp_ = 100 * A["bench_match"] / A["bench_total"] if A["bench_total"] else 0
    log(f"starters matching             {A['starters_match']:>5} / {A['starters_total']} ({sp_:.2f}%)   "
        f"{verdict(sp_ >= 99)}  [target 99%]; team-matches with identical XI: "
        f"{A['team_starters_identical']} / {A['team_matches']}")
    log(f"bench overlap                 {A['bench_match']:>5} / {A['bench_total']} ({bp_:.2f}%)   "
        f"{verdict(bp_ >= 98)}  [target 98%]")
    mp = 100 * A["minute_pairs_off"] / A["minute_pairs"] if A["minute_pairs"] else 100
    tm_ok = sum(1 for x in team_min_diffs if x[0] <= 0.01)
    log(f"minutes: players off by >1    {A['minute_pairs_off']:>5} / {A['minute_pairs']} ({mp:.2f}%)   "
        f"{verdict(mp <= 1)}  [target <= 1%]")
    log(f"minutes: team totals in 1%    {tm_ok:>5} / {len(team_min_diffs)}            "
        f"{verdict(tm_ok == len(team_min_diffs) and team_min_diffs != [])}")
    log(f"formation equal               {A['formation_equal']:>5} / {A['formation_compared']}            "
        f"{'MAP NEEDED' if formation_pairs else 'PASS'}")
    if formation_pairs:
        log("  stored (FBref)  ->  ESPN       count")
        for (a, b), c in formation_pairs.most_common(40):
            log(f"  {a!s:<14} ->  {b!s:<12} {c}")

    note = " (identical by construction for 2026-27: filled from ESPN)" if SEASON == 2627 else ""
    if poss_diffs:
        mad = sum(abs(x) for x in poss_diffs) / len(poss_diffs)
        bias = sum(poss_diffs) / len(poss_diffs)
        log(f"\npossession ESPN - stored: mean abs {mad:.2f} pts, bias {bias:+.2f} pts over {len(poss_diffs)} "
            f"team rows [targets 1.5 / 0.5]{note}")
    if att_diffs:
        within = sum(1 for x in att_diffs if x <= 0.01)
        log(f"attendance within 1%: {within} / {len(att_diffs)} [target 95%]{note}")

    if worst_min:
        log("\nlargest player-minute differences (espn vs stored):")
        for diff, where, name, e, s_ in sorted(worst_min, reverse=True)[:12]:
            log(f"  {where:<22} {name:<26} espn={e:>3} stored={s_:>3}")
    if team_min_diffs:
        log("\nlargest team-total differences:")
        for frac, where, e, s_ in sorted(team_min_diffs, reverse=True)[:6]:
            log(f"  {where:<22} espn={e:>4} stored={s_:>4} ({100 * frac:.1f}%)")
    log(f"starters = 11 per team-match  stored: {A['bad_size_stored']} bad / {A['team_matches']}   "
        f"ESPN: {A['bad_size_espn']} bad / {A['team_matches']}   "
        f"{verdict(A['bad_size_stored'] == 0 and A['bad_size_espn'] == 0)}")
    if lineup_diffs:
        log(f"\n{len(lineup_diffs)} team-matches where starters or bench differ (stored = FBref-era rows):")
        for d in lineup_diffs:
            log(f"  {d['match']} {d['side']}")
            for key, label in (("starter_stored_only", "starter only in stored"), ("starter_espn_only", "starter only in ESPN"),
                               ("bench_stored_only", "bench only in stored"), ("bench_espn_only", "bench only in ESPN")):
                for x in d[key]:
                    log(f"      {label:<24} {x}")
    if unresolved:
        log(f"\n{len(unresolved)} unresolved names (a Phase 4 write would have to create or alias these):")
        for u in unresolved[:60]:
            log("  -", u)
    if problems:
        log(f"\n{len(problems)} problems:")
        for p in problems[:60]:
            log("  -", p)

    # ---------------------------------------------------------------- the one allowed write
    if event_writes:
        if DRY_RUN:
            log(f"\n[DRY RUN] would set espn_event_id on {len(event_writes)} matches")
        else:
            done = 0
            with engine.begin() as conn:
                for mid, eid in event_writes:
                    done += conn.execute(text(
                        "update matches set espn_event_id = :e where id = :m and espn_event_id is null"),
                        {"e": eid, "m": mid}).rowcount
            log(f"\nset espn_event_id on {done} matches")
    else:
        log("\nespn_event_id already set on every matched match")

    with open(os.path.join(OUT_DIR, "parity.json"), "w") as f:
        json.dump({"season": SEASON, "counters": dict(A), "unresolved": unresolved, "problems": problems,
                   "formation_pairs": {f"{a} -> {b}": c for (a, b), c in formation_pairs.items()},
                   "resolution": dict(how), "lineup_diffs": lineup_diffs}, f, indent=1, default=str)

    log("\nDone.")


if __name__ == "__main__":
    main()
