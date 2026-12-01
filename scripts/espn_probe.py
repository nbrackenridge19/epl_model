"""
EPL model: Phase 0 probe. Can ESPN's soccer data reach us from a GitHub runner WITHOUT ScraperAPI, and does
it contain everything the FBref scraper supplies? READ-ONLY: it never writes to the database.

Stage 1 - reachability. One known completed match (Everton v Liverpool, event 401879229) is requested on every
          ESPN route directly from the runner, with no proxy. Each route reports HTTP status, size, latency and
          whether the body is JSON. Optional extra routes: a Cloudflare relay (ESPN_RELAY_URL) and the ScraperAPI
          proxy as a control (SCRAPERAPI_PROXY_URL; about 1 credit a request).
Stage 2 - field coverage on ALL completed matches in the database, through the best working route. Counts how
          many have rosters, 11 starters a side, bench, substitution clocks, red cards, stoppage-time clocks,
          possession, attendance and formation. Then derives each team's minutes from the substitution clocks and
          compares them with the minutes already stored from FBref (team totals and players used), which shows
          early whether minutes can be derived at all.

VERDICT line at the end: GO (a direct route works), or NO-GO (every direct route is blocked).

Environment: DATABASE_URL (required, read-only use), SEASON (default 2627), optional SCRAPERAPI_PROXY_URL,
ESPN_RELAY_URL (e.g. https://your-relay.workers.dev/?url=), ESPN_RELAY_TOKEN, RUN_STAGE2 (default true),
USE_PROXY_FOR_SHAPE (default true: if no direct route works, still run stage 2 through the proxy so the field
checks are not blocked), MAX_MATCHES (default all), OUT_DIR (default probe_out).
"""

import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from urllib.parse import quote

import requests
import urllib3
from sqlalchemy import create_engine, text

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SEASON = int(os.environ.get("SEASON", "2627"))
RUN_STAGE2 = os.environ.get("RUN_STAGE2", "true").strip().lower() != "false"
USE_PROXY_FOR_SHAPE = os.environ.get("USE_PROXY_FOR_SHAPE", "true").strip().lower() != "false"
MAX_MATCHES = int(os.environ["MAX_MATCHES"]) if os.environ.get("MAX_MATCHES", "").strip() else None
OUT_DIR = os.environ.get("OUT_DIR", "probe_out")
PROXY_URL = os.environ.get("SCRAPERAPI_PROXY_URL") or None
RELAY_URL = os.environ.get("ESPN_RELAY_URL") or None
RELAY_TOKEN = os.environ.get("ESPN_RELAY_TOKEN") or None

KNOWN_EVENT = "401879229"      # Everton v Liverpool, 2026-11-29 (seen earlier)
KNOWN_DATE = "20261129"

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
      "Accept": "application/json"}

SITE = "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1"
SITEWEB = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/eng.1"
CORE = "https://sports.core.api.espn.com/v2/sports/soccer/leagues/eng.1"
CDN = "https://cdn.espn.com/core/soccer"

# (name, url template). {id} = event id, {date} = YYYYMMDD
ROUTES = [
    ("site.api  summary", SITE + "/summary?event={id}"),
    ("site.api  scoreboard", SITE + "/scoreboard?dates={date}"),
    ("site.web  summary", SITEWEB + "/summary?event={id}"),
    ("site.web  scoreboard", SITEWEB + "/scoreboard?dates={date}"),
    ("core      event", CORE + "/events/{id}"),
    ("core      competition", CORE + "/events/{id}/competitions/{id}"),
    ("core      plays", CORE + "/events/{id}/competitions/{id}/plays?limit=300"),
    ("cdn       boxscore", CDN + "/boxscore?xhr=1&gameId={id}"),
    ("cdn       match", CDN + "/match?xhr=1&gameId={id}"),
]

# Routes whose body is the full match summary (rosters, boxscore, gameInfo) that stage 2 parses, best first.
# core/cdn routes are only tested for reachability in stage 1; their JSON has a different shape.
SUMMARY_ROUTES = ["site.web  summary", "site.api  summary"]
SCOREBOARD_ROUTES = ["site.web  scoreboard", "site.api  scoreboard"]


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP

def http_get(url, via="direct", timeout=20):
    """Returns dict(status, ms, nbytes, json (or None), err). via = direct | proxy | relay."""
    t0 = time.time()
    headers = dict(UA)
    kw = {"timeout": timeout, "headers": headers}
    try:
        if via == "proxy":
            kw["proxies"] = {"http": PROXY_URL, "https": PROXY_URL}
            kw["verify"] = False
            r = requests.get(url, **kw)
        elif via == "relay":
            if RELAY_TOKEN:
                headers["x-relay-token"] = RELAY_TOKEN
            r = requests.get(RELAY_URL + quote(url, safe=""), **kw)
        else:
            r = requests.get(url, **kw)
        body = None
        try:
            body = r.json()
        except Exception:
            pass
        return {"status": r.status_code, "ms": int((time.time() - t0) * 1000), "nbytes": len(r.content),
                "json": body, "err": None}
    except Exception as e:
        return {"status": None, "ms": int((time.time() - t0) * 1000), "nbytes": 0, "json": None,
                "err": f"{type(e).__name__}: {str(e)[:120]}"}


def get_retry(url, via, tries=3):
    last = None
    for i in range(tries):
        last = http_get(url, via)
        if last["status"] == 200 and last["json"] is not None:
            return last
        time.sleep(2 * (i + 1))
    return last


# ---------------------------------------------------------------- stage 1

def stage1():
    log("=" * 70)
    log("STAGE 1: reachability from this runner (no proxy unless stated)")
    log("=" * 70)
    results = []  # (name, via, res)
    for name, tpl in ROUTES:
        url = tpl.format(id=KNOWN_EVENT, date=KNOWN_DATE)
        res = http_get(url, "direct")
        results.append((name, "direct", res))
        log(f"  direct  {name:<22} status={res['status']} {res['ms']}ms {res['nbytes']}B "
            f"json={'yes' if res['json'] is not None else 'no'} {res['err'] or ''}")
        time.sleep(0.4)

    if RELAY_URL:
        for name, tpl in ROUTES:
            if name not in SUMMARY_ROUTES and name not in SCOREBOARD_ROUTES:
                continue
            url = tpl.format(id=KNOWN_EVENT, date=KNOWN_DATE)
            res = http_get(url, "relay")
            results.append((name, "relay", res))
            log(f"  relay   {name:<22} status={res['status']} {res['ms']}ms {res['nbytes']}B "
                f"json={'yes' if res['json'] is not None else 'no'} {res['err'] or ''}")
            time.sleep(0.4)
    else:
        log("  (relay not tested: ESPN_RELAY_URL not set)")

    if PROXY_URL:
        url = ROUTES[0][1].format(id=KNOWN_EVENT, date=KNOWN_DATE)
        res = http_get(url, "proxy", timeout=60)
        results.append((ROUTES[0][0], "proxy", res))
        log(f"  proxy   {ROUTES[0][0]:<22} status={res['status']} {res['ms']}ms {res['nbytes']}B "
            f"json={'yes' if res['json'] is not None else 'no'} {res['err'] or ''}   <- control")
    return results


def ok(res):
    return res["status"] == 200 and res["json"] is not None


# ---------------------------------------------------------------- shape helpers

def clock_parts(clock):
    """ESPN clock -> (base_minute, added_minutes, raw). Handles "89'", "45'+2'", {'displayValue': ..., 'value': secs}."""
    raw = None
    if isinstance(clock, dict):
        raw = clock.get("displayValue")
        if raw is None and clock.get("value") is not None:
            try:
                return int(float(clock["value"]) // 60), 0, str(clock["value"])
            except (TypeError, ValueError):
                return None, 0, str(clock.get("value"))
    elif isinstance(clock, str):
        raw = clock
    if not raw:
        return None, 0, raw
    m = re.match(r"^\s*(\d+)\s*'?\s*(?:\+\s*(\d+)\s*'?)?", str(raw))
    if not m:
        return None, 0, raw
    return int(m.group(1)), int(m.group(2) or 0), raw


def formation_of(r):
    f = r.get("formation")
    if isinstance(f, dict):
        return f.get("displayName") or f.get("name")
    return f


def player_events(p):
    """Substitution / red-card events on a roster entry: [(kind, base_minute, added, raw)]."""
    out = []
    for pl in p.get("plays") or []:
        kind = None
        if pl.get("substitution"):
            kind = "sub"
        elif pl.get("redCard"):
            kind = "red"
        elif pl.get("yellowCard") and pl.get("redCard"):
            kind = "red"
        if kind is None:
            continue
        base, added, raw = clock_parts(pl.get("clock"))
        out.append((kind, base, added, raw))
    return out


def derive_minutes(p):
    """Minutes for one roster entry from its events. Base minute only (stoppage ignored), capped at 90."""
    ev = player_events(p)
    starter = bool(p.get("starter"))
    if starter:
        offs = [e for e in ev if e[1] is not None]
        return min(offs[0][1], 90) if offs else 90
    ins = [e for e in ev if e[0] == "sub" and e[1] is not None]
    if not ins:
        return 0
    start = min(ins[0][1], 90)
    leave = min(ins[1][1], 90) if len(ins) > 1 else 90
    return max(leave - start, 0)


def analyse_summary(s):
    """Field coverage + derived minutes for one ESPN summary payload."""
    out = {"rosters": False, "starters11": False, "bench": False, "formation": False, "sub_events": 0,
           "red": 0, "stoppage_clocks": 0, "clock_unparsed": 0, "possession": False, "attendance": False,
           "derived": {}, "derived_played": {}, "event_shapes": set()}
    rosters = s.get("rosters") or []
    if len(rosters) == 2:
        out["rosters"] = True
        out["starters11"] = all(sum(1 for p in (r.get("roster") or []) if p.get("starter")) == 11 for r in rosters)
        out["bench"] = all(sum(1 for p in (r.get("roster") or []) if not p.get("starter")) >= 5 for r in rosters)
        out["formation"] = all(bool(formation_of(r)) for r in rosters)
        for r in rosters:
            side = r.get("homeAway")
            tot, played = 0, 0
            for p in r.get("roster") or []:
                ev = player_events(p)
                for kind, base, added, raw in ev:
                    if kind == "sub":
                        out["sub_events"] += 1
                    else:
                        out["red"] += 1
                    if added:
                        out["stoppage_clocks"] += 1
                    if base is None:
                        out["clock_unparsed"] += 1
                    out["event_shapes"].add(raw if raw is None else re.sub(r"\d+", "N", str(raw)))
                m = derive_minutes(p)
                tot += m
                played += 1 if m > 0 else 0
            out["derived"][side] = tot
            out["derived_played"][side] = played
    teams = (s.get("boxscore") or {}).get("teams") or []
    poss = []
    for t in teams:
        for st in t.get("statistics") or []:
            if st.get("name") == "possessionPct":
                poss.append(st.get("value", st.get("displayValue")))
    out["possession"] = len(poss) == 2 and all(x not in (None, "") for x in poss)
    att = (s.get("gameInfo") or {}).get("attendance")
    out["attendance"] = att not in (None, "", 0)
    return out


# ---------------------------------------------------------------- stage 2

def pick_route(stage1_results):
    """Best working way to fetch summaries + scoreboards. Returns (via, summary_tpl, scoreboard_tpl, label)."""
    by = {(n, v): r for n, v, r in stage1_results}
    tpl = dict(ROUTES)
    for via in ("direct", "relay"):
        for sname in SUMMARY_ROUTES:
            if (sname, via) in by and ok(by[(sname, via)]):
                sb = next((b for b in SCOREBOARD_ROUTES if (b, via) in by and ok(by[(b, via)])), None)
                return via, tpl[sname], tpl[sb] if sb else None, f"{via}: {sname.strip()}"
    if USE_PROXY_FOR_SHAPE and PROXY_URL:
        return "proxy", tpl["site.api  summary"], tpl["site.api  scoreboard"], "proxy: site.api (shape check only)"
    return None, None, None, None


def load_matches(engine):
    sql = text("""
        select m.id, m.match_date, ht.code hc, at.code ac,
               coalesce((select sum(a.minutes_played) from player_match_appearances a
                          where a.match_id = m.id and a.team_id = m.home_team_id), 0) hmin,
               coalesce((select sum(a.minutes_played) from player_match_appearances a
                          where a.match_id = m.id and a.team_id = m.away_team_id), 0) amin,
               (select count(*) from player_match_appearances a
                 where a.match_id = m.id and a.team_id = m.home_team_id and a.status >= 1) hplayed,
               (select count(*) from player_match_appearances a
                 where a.match_id = m.id and a.team_id = m.away_team_id and a.status >= 1) aplayed
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
         where m.season = :s and m.status = 'completed'
         order by m.match_date""")
    with engine.connect() as c:
        return c.execute(sql, {"s": SEASON}).fetchall()


def stage2(route, engine):
    import poll_espn_lineups as pel  # only for the ESPN-name -> team-code map

    via, sum_tpl, sb_tpl, label = route
    log("\n" + "=" * 70)
    log(f"STAGE 2: field coverage on completed matches via {label}")
    log("=" * 70)
    if sb_tpl is None:
        log("  no working scoreboard route, so event ids cannot be discovered; stopping stage 2")
        return None

    rows = load_matches(engine)
    if MAX_MATCHES:
        step = max(1, len(rows) // MAX_MATCHES)
        rows = rows[::step][:MAX_MATCHES]
    log(f"  {len(rows)} completed matches to check")

    by_date = defaultdict(list)
    for r in rows:
        by_date[r.match_date].append(r)

    cov = Counter()
    sample_dumped = False
    diffs = []
    shapes = Counter()
    unresolved = []
    os.makedirs(OUT_DIR, exist_ok=True)

    for d in sorted(by_date):
        sb = get_retry(sb_tpl.format(date=d.strftime("%Y%m%d"), id=""), via)
        if not sb or not ok(sb):
            for r in by_date[d]:
                unresolved.append(f"{d} {r.hc}-{r.ac}: scoreboard failed ({sb['status'] if sb else None})")
            continue
        events = {}
        for ev in sb["json"].get("events", []) or []:
            comps = ev.get("competitions") or []
            if not comps:
                continue
            cs = comps[0].get("competitors") or []
            h = next((c for c in cs if c.get("homeAway") == "home"), None)
            a = next((c for c in cs if c.get("homeAway") == "away"), None)
            if not h or not a:
                continue
            hc = pel.ESPN_NAME_TO_CODE.get((h.get("team") or {}).get("displayName"))
            ac = pel.ESPN_NAME_TO_CODE.get((a.get("team") or {}).get("displayName"))
            if hc and ac:
                events[(hc, ac)] = ev.get("id")
        time.sleep(0.3)

        for r in by_date[d]:
            eid = events.get((r.hc, r.ac))
            if not eid:
                unresolved.append(f"{d} {r.hc}-{r.ac}: no ESPN event on the scoreboard")
                continue
            res = get_retry(sum_tpl.format(id=eid, date=""), via)
            if not res or not ok(res):
                unresolved.append(f"{d} {r.hc}-{r.ac}: summary failed ({res['status'] if res else None})")
                continue
            s = res["json"]
            if not sample_dumped:
                sample_dumped = True
                try:
                    with open(os.path.join(OUT_DIR, "sample_summary.json"), "w") as f:
                        json.dump(s, f)
                    r0 = (s.get("rosters") or [{}])[0]
                    log(f"  sample summary top-level keys: {sorted(s.keys())}")
                    log(f"  sample roster keys: {sorted(r0.keys())}")
                    p0 = next((p for p in r0.get('roster', []) if p.get('plays')), (r0.get('roster') or [{}])[0])
                    log(f"  sample roster-entry keys: {sorted(p0.keys())}")
                    log(f"  sample plays: {json.dumps(p0.get('plays'))[:400]}")
                except Exception as e:
                    log(f"  (could not dump sample: {e})")
            a = analyse_summary(s)
            cov["matches"] += 1
            for k in ("rosters", "starters11", "bench", "formation", "possession", "attendance"):
                cov[k] += 1 if a[k] else 0
            cov["sub_events"] += a["sub_events"]
            cov["red_events"] += a["red"]
            cov["stoppage_clocks"] += a["stoppage_clocks"]
            cov["clock_unparsed"] += a["clock_unparsed"]
            cov["matches_with_red"] += 1 if a["red"] else 0
            cov["matches_with_stoppage"] += 1 if a["stoppage_clocks"] else 0
            for sh in a["event_shapes"]:
                shapes[sh] += 1
            for side, smin, splayed in (("home", r.hmin, r.hplayed), ("away", r.amin, r.aplayed)):
                if side in a["derived"] and smin:
                    diffs.append({"match": f"{r.match_date} {r.hc}-{r.ac} {side}", "espn": a["derived"][side],
                                  "fbref": int(smin), "espn_played": a["derived_played"][side],
                                  "fbref_played": int(splayed)})
            time.sleep(0.3)

    return {"cov": cov, "diffs": diffs, "shapes": shapes, "unresolved": unresolved, "n": len(rows)}


def report_stage2(r):
    cov, diffs, n = r["cov"], r["diffs"], r["n"]
    got = cov["matches"]
    log(f"\n  fetched {got} of {n} matches")
    labels = [("rosters", "both rosters present"), ("starters11", "11 starters each side"),
              ("bench", "5+ bench players each side"), ("formation", "formation on both sides"),
              ("possession", "possessionPct on both sides"), ("attendance", "attendance present")]
    for k, lab in labels:
        log(f"  {lab:<32} {cov[k]:>4} / {got}")
    log(f"  substitution events              {cov['sub_events']}  (clock strings not parsed: {cov['clock_unparsed']})")
    log(f"  matches with a red card          {cov['matches_with_red']}")
    log(f"  matches with a stoppage clock    {cov['matches_with_stoppage']}  "
        f"(clocks like 45'+2': {cov['stoppage_clocks']})")
    log("  distinct clock string shapes:   " + ", ".join(f"{k} x{v}" for k, v in r["shapes"].most_common(10)))

    if diffs:
        within = [d for d in diffs if abs(d["espn"] - d["fbref"]) <= 0.01 * d["fbref"]]
        played_eq = [d for d in diffs if d["espn_played"] == d["fbref_played"]]
        bias = sum(d["espn"] - d["fbref"] for d in diffs) / len(diffs)
        log(f"\n  MINUTES PREVIEW (identity-free, {len(diffs)} team-matches): ESPN-derived vs stored FBref")
        log(f"    team total within 1%:      {len(within)} / {len(diffs)}")
        log(f"    players-used count equal:  {len(played_eq)} / {len(diffs)}")
        log(f"    mean (ESPN - FBref):       {bias:+.1f} minutes per team-match")
        worst = sorted(diffs, key=lambda d: -abs(d["espn"] - d["fbref"]))[:8]
        log("    largest gaps:")
        for d in worst:
            log(f"      {d['match']:<26} espn={d['espn']:>4} fbref={d['fbref']:>4}  "
                f"played espn={d['espn_played']} fbref={d['fbref_played']}")
    if r["unresolved"]:
        log(f"\n  {len(r['unresolved'])} matches not fetched:")
        for u in r["unresolved"][:25]:
            log("   -", u)


# ---------------------------------------------------------------- main

def main():
    s1 = stage1()
    direct = [n.strip() for n, v, res in s1 if v == "direct" and ok(res)]
    relay = [n.strip() for n, v, res in s1 if v == "relay" and ok(res)]
    proxy_ok = any(v == "proxy" and ok(res) for n, v, res in s1)

    stage2_result = None
    if RUN_STAGE2:
        route = pick_route(s1)
        if route[0] is None:
            log("\nSTAGE 2 skipped: no working route (and no proxy fallback available)")
        else:
            engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
            stage2_result = stage2(route, engine)
            if stage2_result:
                report_stage2(stage2_result)

    log("\n" + "=" * 70)
    if direct:
        verdict = f"GO: ESPN is reachable directly from GitHub runners via: {', '.join(direct)}"
    elif relay:
        verdict = f"CONDITIONAL GO: direct routes are blocked but the Cloudflare relay works: {', '.join(relay)}"
    else:
        verdict = ("NO-GO so far: every direct route is blocked from the runner"
                   + ("; the proxy control works" if proxy_ok else "")
                   + ". Next: test a Cloudflare relay (set ESPN_RELAY_URL), then a self-hosted runner. "
                     "If neither works, ESPN still needs the paid proxy and the migration is not worth doing.")
    log("VERDICT:", verdict)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a") as f:
            f.write("## ESPN Phase 0 probe\n\n")
            f.write(f"**{verdict}**\n\n| Route | How | Status | ms |\n|---|---|---|---|\n")
            for n, v, res in s1:
                f.write(f"| {n.strip()} | {v} | {res['status'] or res['err']} | {res['ms']} |\n")


if __name__ == "__main__":
    main()
