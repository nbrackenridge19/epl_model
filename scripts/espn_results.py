"""
EPL model: ESPN results ingest (Phase 4). Replaces the FBref match-report scraper.

WHAT IT DOES
  Finds matches that ESPN reports as final and the database does not yet have as completed, and writes
  the result: score, formations, possession, attendance, and every player's role and minutes.
  Everything it needs comes from one ESPN scoreboard call per match date and one summary call per match.
  No paid proxy, no FBref.

WHAT IT NEVER DOES
  * Touch a completed match that has any FBref-sourced row. Those rows are the reference the parity
    checks were made against. Only matches this script wrote itself (data_source = 'espn') are re-written,
    and only inside REFRESH_DAYS, so late ESPN corrections are picked up.
  * Write xG. espn_xg.py fills blank xG in the next workflow step; enter_xg.py is the manual fallback.
  * Create players. Every name must resolve to an existing player (exact name plus team evidence, the
    accent-aware resolver from the parity run). A name that does not resolve fails that one match with a
    clear message, so a new player is added by hand, not guessed. The lineup poller has already created
    anyone who appears in a pre-match lineup.
  * Write a match whose lineup is not exactly 11 starters per side, whose minutes or event clocks do not
    parse, or whose score is missing. That match is left untouched and the run ends red.
  * Write more than MAX_WRITES matches in one run (a runaway guard; raise it deliberately if needed).

Each match is written in its own savepoint, and checked (11 starters per side) before it is kept, so a failure
never leaves half a match behind. Formations go through formation_map (ESPN spelling -> FBref vocabulary).

Environment: DATABASE_URL (required), DRY_RUN (default true: prints what it would write, writes nothing),
SEASON (default 2627), LOOKBACK_DAYS (default 3), REFRESH_DAYS (default 2), MAX_WRITES (default 15),
MATCH_ID (optional: only this matches.id). If GITHUB_OUTPUT is set, writes `wrote=<n>` to it so the workflow can
settle bets and refresh the dashboard only when something changed.

Run:  python scripts/espn_results.py
"""

import os
import sys
import time
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import create_engine, text

import ingest_espn_results as core
from formation_map import to_fbref_formation

log = core.log

DATABASE_URL = os.environ["DATABASE_URL"]
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
SEASON = core.SEASON
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS") or "3")
REFRESH_DAYS = int(os.environ.get("REFRESH_DAYS") or "2")
MAX_WRITES = int(os.environ.get("MAX_WRITES") or "15")
ONLY_MATCH = os.environ.get("MATCH_ID", "").strip() or None


def candidates(conn):
    rows = conn.execute(text("""
        select m.id, m.match_date, m.status, m.attendance, m.espn_event_id, m.home_goals, m.away_goals,
               m.home_team_id, m.away_team_id, ht.code hc, at.code ac,
               (select count(*) from player_match_appearances a where a.match_id = m.id) n_apps,
               (select count(*) from player_match_appearances a where a.match_id = m.id and a.data_source <> 'espn') n_other
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
         where m.season = :s and m.match_date <= current_date
           and (m.status <> 'completed' or m.match_date >= current_date - :lb)
         order by m.match_date, ht.code"""), {"s": SEASON, "lb": LOOKBACK_DAYS}).fetchall()
    out, skipped = [], 0
    for r in rows:
        if ONLY_MATCH and str(r.id) != ONLY_MATCH:
            continue
        if r.status != "completed":
            out.append((r, "new"))
        elif r.n_apps > 0 and r.n_other == 0 and r.match_date >= date.today() - timedelta(days=REFRESH_DAYS):
            out.append((r, "refresh"))          # written by this script earlier, still inside the correction window
        else:
            skipped += 1                        # completed with FBref-sourced rows: never touched
    return out, skipped


def red_minute(events):
    return next((m for kind, m in events if kind == "red"), None)


def build_plan(r, ev, parsed, idx):
    """Everything to write for one match, or raises ValueError with the reason it must not be written."""
    if ev["score"][0] is None or ev["score"][1] is None:
        raise ValueError("ESPN final but no score on the scoreboard")
    probs = core.validate(parsed)
    if probs:
        raise ValueError("validation: " + "; ".join(probs))

    team_of = {"home": r.home_team_id, "away": r.away_team_id}
    sides, unresolved = {}, []
    for side, d in parsed["sides"].items():
        seen, rows = {}, []
        for p in d["players"]:
            pid, how = idx.resolve(p["name"], team_of[side])
            if pid is None:
                unresolved.append(f"{side}: {p['name']!r} ({how})")
                continue
            if pid in seen:
                raise ValueError(f"{side}: {p['name']!r} and {seen[pid]!r} resolve to the same player")
            seen[pid] = p["name"]
            rows.append({"player_id": pid, "status": 2 if p["starter"] else 1, "minutes": p["minutes"],
                         "red": red_minute(p["events"])})
        sides[side] = {"players": rows, "formation": to_fbref_formation(d["formation"])}
    if unresolved:
        raise ValueError("unresolved player names, add or alias them by hand: " + "; ".join(unresolved))
    for side, d in sides.items():
        n = sum(1 for p in d["players"] if p["status"] == 2)
        if n != 11:
            raise ValueError(f"{side}: {n} resolved starters (expected 11)")

    poss = {}
    for side in ("home", "away"):
        v = parsed["possession"].get(side)
        poss[side] = int(round(v)) if v is not None else None
    return {"sides": sides, "goals": {"home": ev["score"][0], "away": ev["score"][1]},
            "possession": poss, "attendance": parsed["attendance"], "event_id": ev["id"]}


def write_plan(conn, r, plan):
    conn.execute(text("""
        update matches set home_goals = :hg, away_goals = :ag, status = 'completed',
               espn_event_id = coalesce(espn_event_id, :eid), attendance = coalesce(attendance, :att)
         where id = :id"""),
        {"hg": plan["goals"]["home"], "ag": plan["goals"]["away"], "eid": plan["event_id"],
         "att": plan["attendance"], "id": r.id})

    for side in ("home", "away"):
        other = "away" if side == "home" else "home"
        tid = r.home_team_id if side == "home" else r.away_team_id
        conn.execute(text("""
            insert into match_team_stats (match_id, team_id, is_home, goals_for, goals_against, formation, possession, data_source)
            values (:m, :t, :h, :gf, :ga, :f, :p, 'espn')
            on conflict (match_id, team_id) do update
               set goals_for = excluded.goals_for, goals_against = excluded.goals_against,
                   formation = excluded.formation,
                   possession = coalesce(excluded.possession, match_team_stats.possession),
                   data_source = 'espn'"""),
            {"m": r.id, "t": tid, "h": side == "home", "gf": plan["goals"][side], "ga": plan["goals"][other],
             "f": plan["sides"][side]["formation"], "p": plan["possession"][side]})

        keep = [str(p["player_id"]) for p in plan["sides"][side]["players"]]
        # REPLACE, don't accumulate: remove anything not in the report first, so a stale row can never push a side past 11
        conn.execute(text("""delete from player_match_appearances
                              where match_id = :m and team_id = :t and player_id <> all(cast(:keep as uuid[]))"""),
                     {"m": r.id, "t": tid, "keep": keep})
        # bench first, starters last: a refresh that swaps a starter and a bench player must never pass through
        # a moment with 12 starters (the max-11 trigger on this table would, rightly, refuse it)
        for p in sorted(plan["sides"][side]["players"], key=lambda x: x["status"]):
            conn.execute(text("""
                insert into player_match_appearances (match_id, player_id, team_id, status, minutes_played, red_card_minute, data_source)
                values (:m, :p, :t, :s, :mins, :red, 'espn')
                on conflict (match_id, player_id) do update
                   set status = excluded.status, minutes_played = excluded.minutes_played,
                       red_card_minute = excluded.red_card_minute, team_id = excluded.team_id, data_source = 'espn'"""),
                {"m": r.id, "p": p["player_id"], "t": tid, "s": p["status"], "mins": p["minutes"], "red": p["red"]})

        n = conn.execute(text("""select count(*) from player_match_appearances
                                  where match_id = :m and team_id = :t and status = 2"""), {"m": r.id, "t": tid}).scalar()
        if n != 11:
            raise RuntimeError(f"{side}: {n} starters after write (expected 11); this match is rolled back")


def missing_ratings(conn, r, plan):
    """Players written who have no season rating row at their team: the lineup-rating views would skip them."""
    out = []
    for side in ("home", "away"):
        tid = r.home_team_id if side == "home" else r.away_team_id
        for p in plan["sides"][side]["players"]:
            ok = conn.execute(text("select 1 from player_ratings where player_id = :p and team_id = :t and season = :s limit 1"),
                              {"p": p["player_id"], "t": tid, "s": SEASON}).fetchone()
            if not ok:
                out.append(p["player_id"])
    return out


def main():
    log(f"espn_results season={SEASON} DRY_RUN={DRY_RUN} lookback={LOOKBACK_DAYS}d refresh={REFRESH_DAYS}d max_writes={MAX_WRITES}"
        + (f" match={ONLY_MATCH}" if ONLY_MATCH else ""))
    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with engine.connect() as conn:
        idx = core.PlayerIndex(conn)
        todo, skipped = candidates(conn)
    log(f"{len(todo)} matches to check ({sum(1 for _, k in todo if k == 'new')} new, "
        f"{sum(1 for _, k in todo if k == 'refresh')} refresh); {skipped} completed FBref-sourced matches left untouched")

    by_date = defaultdict(list)
    for r, kind in todo:
        by_date[r.match_date].append((r, kind))

    wrote, waiting, errors = 0, 0, []
    for d in sorted(by_date):
        try:
            events = core.scoreboard_events(d)
        except Exception as e:
            errors.append(f"{d}: scoreboard failed: {e}")
            continue
        for r, kind in by_date[d]:
            tag = f"{d} {r.hc}-{r.ac} ({kind})"
            ev = events.get((r.hc, r.ac))
            if not ev:
                errors.append(f"{tag}: no ESPN event on the scoreboard")
                continue
            if not ev["final"]:
                waiting += 1
                log(f"  {tag}: ESPN status {ev['status']}, not final yet")
                continue
            if wrote >= MAX_WRITES:
                errors.append(f"{tag}: not written, MAX_WRITES={MAX_WRITES} reached")
                continue
            try:
                parsed = core.parse_summary(core.fetch_json("/summary", {"event": ev["id"]}))
                plan = build_plan(r, ev, parsed, idx)
                time.sleep(0.25)
                line = (f"{r.hc} {plan['goals']['home']}-{plan['goals']['away']} {r.ac}  "
                        f"formation {plan['sides']['home']['formation']} / {plan['sides']['away']['formation']}  "
                        f"possession {plan['possession']['home']}/{plan['possession']['away']}  "
                        f"attendance {plan['attendance']}  "
                        f"players {len(plan['sides']['home']['players'])}+{len(plan['sides']['away']['players'])}")
                if DRY_RUN:
                    log(f"  [DRY RUN] would write {tag}: {line}")
                    wrote += 1
                    continue
                with engine.begin() as conn:
                    with conn.begin_nested():
                        write_plan(conn, r, plan)
                    gaps = missing_ratings(conn, r, plan)
                wrote += 1
                log(f"  wrote {tag}: {line}")
                if gaps:
                    log(f"    WARNING: {len(gaps)} player(s) have no {SEASON} rating row at this team "
                        f"(lineup ratings will skip them): {[idx.display.get(g, str(g)) for g in gaps]}")
            except Exception as e:
                errors.append(f"{tag}: {e}")
                log(f"  ERROR {tag}: {e}")

    log(f"\n{'[DRY RUN] would write' if DRY_RUN else 'wrote'} {wrote} match(es); {waiting} not final yet; {len(errors)} error(s)")
    for e in errors:
        log("  -", e)

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as fh:
            fh.write(f"wrote={0 if DRY_RUN else wrote}\n")
    if errors:
        sys.exit(1)     # a red run in Actions, never a silent partial success


if __name__ == "__main__":
    main()
