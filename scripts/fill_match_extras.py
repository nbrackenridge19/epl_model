"""
EPL model: fill possession and attendance from ESPN for completed matches.

WHY: the FBref scraper never wrote matches.attendance or match_team_stats.possession for 2026-27, so
every completed match has both NULL and the possession features (possd, v_team_match_poss_proj) run on
nothing. This fills them from ESPN.

SAFETY (nothing already stored is ever rewritten):
  * UPDATE only -- never inserts a match or a stats row.
  * NULL-only -- `where attendance is null` / `where possession is null`. A value that already exists is
    never touched, so re-running is harmless and old FBref data is never overwritten.
  * DRY_RUN defaults to TRUE. It prints exactly what it would write. Set DRY_RUN=false to write.
  * Attendance that ESPN does not publish is listed and left NULL for manual entry (not an error).
  * Possession is only written when BOTH teams parse, each is 0-100, and the pair sums to 99-101.
    Anything else is skipped and reported, not guessed.
  * Possession is stored as a whole-number percent (matches the 1920-2526 FBref history, 18-82).

Environment: DATABASE_URL (required), SCRAPERAPI_PROXY_URL (needed on GitHub Actions, ESPN blocks the
runner IPs), optional SEASON (default 2627), DRY_RUN (default true), LOOKBACK_DAYS (optional, restrict to
matches in the last N days; default all).

Run:   python scripts/fill_match_extras.py
Write: DRY_RUN=false python scripts/fill_match_extras.py
"""

import os
import sys
import time
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import text

# Reuse the ESPN plumbing (proxy, session, team-name map) from the lineup poller.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import poll_espn_lineups as pel  # noqa: E402

SEASON = int(os.environ.get("SEASON", "2627"))
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
LOOKBACK_DAYS = int(os.environ["LOOKBACK_DAYS"]) if os.environ.get("LOOKBACK_DAYS") else None
SLEEP_BETWEEN = 0.5


def log(*a):
    print(*a, flush=True)


def fetch(url, params=None, attempts=3):
    """pel.fetch_json with retries: one slow ESPN response should not drop a match."""
    for i in range(attempts):
        try:
            return pel.fetch_json(url, params=params)
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(3 * (i + 1))


def find_stat(stats, *names):
    """ESPN stat lists look like [{'name': 'possessionPct', 'displayValue': '57.3', 'value': 57.3}, ...]."""
    for s in stats or []:
        if s.get("name") in names:
            for k in ("value", "displayValue"):
                v = s.get(k)
                if v is None:
                    continue
                try:
                    return float(str(v).replace("%", "").replace(",", ""))
                except ValueError:
                    continue
    return None


def code_of(name):
    return pel.ESPN_NAME_TO_CODE.get(name)


def scoreboard_events(d):
    sb = fetch(pel.SCOREBOARD_URL, params={"dates": d.strftime("%Y%m%d")})
    out = {}
    for ev in sb.get("events", []) or []:
        comps = ev.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        h = next((c for c in comp.get("competitors", []) if c.get("homeAway") == "home"), None)
        a = next((c for c in comp.get("competitors", []) if c.get("homeAway") == "away"), None)
        if not h or not a:
            continue
        hc = code_of((h.get("team") or {}).get("displayName"))
        ac = code_of((a.get("team") or {}).get("displayName"))
        if not hc or not ac:
            log(f"  ! unmapped ESPN team name: {(h.get('team') or {}).get('displayName')!r} / "
                f"{(a.get('team') or {}).get('displayName')!r}")
            continue
        out[(hc, ac)] = {"event_id": ev.get("id"), "comp": comp, "home": h, "away": a}
    return out


def extract(ev):
    """Return (attendance, home_poss, away_poss) from the scoreboard payload, falling back to summary."""
    comp, h, a = ev["comp"], ev["home"], ev["away"]
    att = comp.get("attendance")
    hp = find_stat(h.get("statistics"), "possessionPct")
    ap = find_stat(a.get("statistics"), "possessionPct")

    if (att in (None, 0) or hp is None or ap is None) and ev["event_id"]:
        time.sleep(SLEEP_BETWEEN)
        summ = fetch(pel.SUMMARY_URL_TMPL.format(event_id=ev["event_id"]))
        if att in (None, 0):
            att = (summ.get("gameInfo") or {}).get("attendance")
        if hp is None or ap is None:
            for t in (summ.get("boxscore") or {}).get("teams", []) or []:
                ha = t.get("homeAway")
                v = find_stat(t.get("statistics"), "possessionPct")
                if ha == "home":
                    hp = v
                elif ha == "away":
                    ap = v
    try:
        att = int(att) if att not in (None, "") else None
    except (TypeError, ValueError):
        att = None
    if att is not None and att <= 0:
        att = None
    return att, hp, ap


def possession_ok(hp, ap):
    if hp is None or ap is None:
        return False
    if not (0 <= hp <= 100 and 0 <= ap <= 100):
        return False
    return 99 <= hp + ap <= 101


def main():
    log(f"fill_match_extras season={SEASON} DRY_RUN={DRY_RUN} lookback={LOOKBACK_DAYS}")
    where_extra = ""
    params = {"season": SEASON}
    if LOOKBACK_DAYS:
        where_extra = " and m.match_date >= :since"
        params["since"] = date.today() - timedelta(days=LOOKBACK_DAYS)

    with pel.engine.connect() as conn:
        rows = conn.execute(text(f"""
            select m.id, m.match_date, ht.code hc, at.code ac, m.attendance,
                   hs.possession hposs, aws.possession aposs
              from matches m
              join teams ht on ht.id = m.home_team_id
              join teams at on at.id = m.away_team_id
              left join match_team_stats hs on hs.match_id = m.id and hs.team_id = m.home_team_id
              left join match_team_stats aws on aws.match_id = m.id and aws.team_id = m.away_team_id
             where m.season = :season and m.status = 'completed'
               and (m.attendance is null or hs.possession is null or aws.possession is null)
               {where_extra}
             order by m.match_date
        """), params).fetchall()

    log(f"{len(rows)} completed matches with a missing attendance or possession")
    by_date = defaultdict(list)
    for r in rows:
        by_date[r.match_date].append(r)

    n_att = n_poss = 0
    problems = []
    no_att = []
    for d in sorted(by_date):
        try:
            events = scoreboard_events(d)
        except Exception as e:  # network / proxy failure: report and carry on with the next date
            problems.append(f"{d}: scoreboard fetch failed: {e}")
            log(f"  ! {d}: scoreboard fetch failed: {e}")
            continue
        time.sleep(SLEEP_BETWEEN)

        for r in by_date[d]:
            ev = events.get((r.hc, r.ac))
            if not ev:
                problems.append(f"{d} {r.hc}-{r.ac}: no ESPN event found")
                log(f"  ! {d} {r.hc}-{r.ac}: no ESPN event found")
                continue
            try:
                att, hp, ap = extract(ev)
            except Exception as e:
                problems.append(f"{d} {r.hc}-{r.ac}: summary fetch failed: {e}")
                log(f"  ! {d} {r.hc}-{r.ac}: summary fetch failed: {e}")
                continue

            do_att = r.attendance is None and att is not None
            need_poss = r.hposs is None or r.aposs is None
            do_poss = need_poss and possession_ok(hp, ap)
            if need_poss and not do_poss:
                problems.append(f"{d} {r.hc}-{r.ac}: possession unusable (home={hp}, away={ap})")
            if r.attendance is None and att is None:
                no_att.append(f"{d} {r.hc}-{r.ac}")  # ESPN often lacks it: left for manual entry, not a failure

            log(f"  {d} {r.hc}-{r.ac}: attendance={att if do_att else '-'} "
                f"possession={f'{round(hp)}/{round(ap)}' if do_poss else '-'}")

            if DRY_RUN:
                n_att += do_att
                n_poss += do_poss
                continue
            with pel.engine.begin() as conn:
                if do_att:
                    n_att += conn.execute(text(
                        "update matches set attendance = :a where id = :m and attendance is null"),
                        {"a": att, "m": r.id}).rowcount
                if do_poss:
                    for team_col, val in (("home_team_id", hp), ("away_team_id", ap)):
                        n_poss += conn.execute(text(f"""
                            update match_team_stats s set possession = :p
                              from matches m
                             where s.match_id = m.id and m.id = :m and s.team_id = m.{team_col}
                               and s.possession is null"""),
                            {"p": round(val), "m": r.id}).rowcount

    verb = "would update" if DRY_RUN else "updated"
    log(f"\n{verb}: attendance on {n_att} matches, possession on {n_poss} {'matches' if DRY_RUN else 'team rows'}")
    if no_att:
        log(f"\n{len(no_att)} matches have no attendance in ESPN (left empty for manual entry; "
            f"re-checked on later runs inside the lookback window):")
        for m in no_att:
            log("  -", m)
    if problems:
        log(f"\n{len(problems)} problems:")
        for p in problems:
            log("  -", p)
        if not DRY_RUN:
            sys.exit(1)  # make the Actions run red so it is not silently incomplete


if __name__ == "__main__":
    main()
