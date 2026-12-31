"""
EPL model: fill blank team xG from ESPN.

For every completed match of SEASON with a blank xg or xga, read each team's expectedGoals from ESPN and fill
the blanks. enter_xg.py is still there for anything ESPN never publishes.

Rules
  * Only blanks are filled. A value already stored (typed from Sofascore, or filled earlier) is never changed.
  * ESPN shows 0.00 before it has published xG. A 0.00 for a team that had at least one shot (or whose shot
    count is missing) is treated as "not published yet" and retried on a later run.
  * There is no age limit: a match stays on the list until it has a value.

Environment: DATABASE_URL (required), DRY_RUN (default true: prints what it would write), SEASON (default 2627).
If GITHUB_OUTPUT is set, writes `wrote=<number of matches updated>`.

Run:  python scripts/espn_xg.py
"""

import os
import sys
import time
from collections import defaultdict

from sqlalchemy import create_engine, text

import espn_common as espn

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
SEASON = int(os.environ.get("SEASON") or "2627")


def blank(v):
    return v is None or float(v) == 0.0


def matches_with_blanks(conn):
    return conn.execute(text("""
        select m.id, m.match_date, ht.code hc, at.code ac,
               h.xg h_xg, h.xga h_xga, a.xg a_xg, a.xga a_xga
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
          join match_team_stats h on h.match_id = m.id and h.team_id = m.home_team_id
          join match_team_stats a on a.match_id = m.id and a.team_id = m.away_team_id
         where m.season = :s and m.status = 'completed'
           and (coalesce(h.xg, 0) = 0 or coalesce(h.xga, 0) = 0
                or coalesce(a.xg, 0) = 0 or coalesce(a.xga, 0) = 0)
         order by m.match_date, ht.code"""), {"s": SEASON}).fetchall()


def parse_team_stats(payload):
    """-> (expectedGoals or None, totalShots or None) from a competitor statistics response."""
    found = {}
    for cat in ((payload.get("splits") or {}).get("categories") or []):
        if cat.get("name") != "offensive":
            continue
        for s in cat.get("stats") or []:
            found[s.get("name")] = s.get("value")
    return found.get("expectedGoals"), found.get("totalShots")


def published(xg, shots):
    """The xG value rounded to 2 places, or None when ESPN has not really published one."""
    if xg is None:
        return None
    if float(xg) == 0.0 and shots != 0:
        return None
    return round(float(xg), 2)


def team_xg(event_id, espn_team_id):
    url = f"{espn.CORE}/events/{event_id}/competitions/{event_id}/competitors/{espn_team_id}/statistics"
    return published(*parse_team_stats(espn.get_json(url)))


def plan_updates(row, home_xg, away_xg):
    """What to write, given the stored row and ESPN's values (None = not published).
    -> {"home": {column: value}, "away": {column: value}}. xga is the opponent's xG, taken from what is
    already stored for the opponent when there is one, so a match never mixes two sources for one number."""
    final_home = float(row.h_xg) if not blank(row.h_xg) else home_xg
    final_away = float(row.a_xg) if not blank(row.a_xg) else away_xg
    out = {"home": {}, "away": {}}
    for side, own_stored, xga_stored, own, opp in (
            ("home", row.h_xg, row.h_xga, final_home, final_away),
            ("away", row.a_xg, row.a_xga, final_away, final_home)):
        if blank(own_stored) and own is not None:
            out[side]["xg"] = own
        if blank(xga_stored) and opp is not None:
            out[side]["xga"] = opp
    return out


def write(conn, match_id, updates):
    for side, cols in updates.items():
        if not cols:
            continue
        # Column names come from plan_updates (only "xg"/"xga"). The blank test is repeated in SQL so a value
        # typed in between the read and this write is still never overwritten.
        sets = ", ".join(f"{c} = case when coalesce({c}, 0) = 0 then :{c} else {c} end" for c in cols)
        conn.execute(text(f"update match_team_stats set {sets} where match_id = :m and is_home = :h"),
                     {**cols, "m": match_id, "h": side == "home"})


def run(engine):
    with engine.connect() as conn:
        todo = matches_with_blanks(conn)
    print(f"espn_xg season={SEASON} DRY_RUN={DRY_RUN}: {len(todo)} completed match(es) with blank xG", flush=True)

    by_date = defaultdict(list)
    for r in todo:
        by_date[r.match_date].append(r)

    wrote, waiting, errors = 0, 0, []
    for d in sorted(by_date):
        try:
            events = espn.scoreboard(d)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{d}: scoreboard failed: {e}")
            continue
        for r in by_date[d]:
            tag = f"{d} {r.hc}-{r.ac}"
            ev = events.get((r.hc, r.ac))
            if not ev:
                errors.append(f"{tag}: not on ESPN's scoreboard")
                continue
            try:
                home_xg = team_xg(ev["event_id"], ev["home_espn_id"])
                away_xg = team_xg(ev["event_id"], ev["away_espn_id"])
                time.sleep(0.25)
                updates = plan_updates(r, home_xg, away_xg)
                if not updates["home"] and not updates["away"]:
                    waiting += 1
                    print(f"  {tag}: ESPN has no xG yet (will retry)", flush=True)
                    continue
                line = f"{tag}: home {updates['home']}, away {updates['away']}"
                if DRY_RUN:
                    print(f"  [DRY RUN] would write {line}", flush=True)
                else:
                    with engine.begin() as conn:
                        write(conn, r.id, updates)
                    print(f"  wrote {line}", flush=True)
                wrote += 1
            except Exception as e:  # noqa: BLE001
                errors.append(f"{tag}: {e}")

    print(f"\n{'[DRY RUN] would update' if DRY_RUN else 'updated'} {wrote} match(es); "
          f"{waiting} still waiting for ESPN; {len(errors)} error(s)", flush=True)
    for e in errors:
        print("  -", e, flush=True)
    return 0 if DRY_RUN else wrote, errors


def main():
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    wrote, errors = run(engine)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"wrote={wrote}\n")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
