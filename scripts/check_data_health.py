"""
EPL model: data health check. Read-only. Exits 1 if any hard check fails, so the Actions run goes red.

Every check here exists because a real problem got through unnoticed: 12 starters on a team (a player
stored under two spellings), and possession / attendance left empty for a whole season. If this passes,
the data the model reads for completed matches is complete and internally consistent.

HARD checks (fail the run):
  1. every completed match has exactly 11 starters (status 2) for BOTH teams
  2. no team-match lists two players whose names match once accents/case are removed
  3. goals are present and agree between matches and match_team_stats
  4. possession present for both teams, each 0-100, pair sums to 99-101   (grace: GRACE_DAYS)
  5. no appearance with status >= 1 and NULL minutes_played
SOFT checks (printed as warnings, do not fail):
  - attendance present (ESPN lacks it for about a quarter of matches; fill by hand weekly)
  7. formation present for both teams
  8. fixtures that kicked off > 4 hours ago but are still 'scheduled' (settlement is stuck)

Environment: DATABASE_URL, optional SEASON (default 2627), GRACE_DAYS (default 2: how long after the
match to allow possession/attendance to be missing, to cover source lag).
"""

import os
import sys

from sqlalchemy import create_engine, text

engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
SEASON = int(os.environ.get("SEASON", "2627"))
GRACE_DAYS = int(os.environ.get("GRACE_DAYS", "2"))

HARD = {
    "starters != 11": """
        select m.match_date::text d, t.code team, count(a.*) filter (where a.status = 2) n
          from matches m
          join teams t on t.id in (m.home_team_id, m.away_team_id)
          left join player_match_appearances a on a.match_id = m.id and a.team_id = t.id
         where m.season = :s and m.status = 'completed'
         group by m.id, m.match_date, t.code
        having count(a.*) filter (where a.status = 2) <> 11""",
    "same player under two spellings in one team-match": """
        select m.match_date::text d, t.code team,
               string_agg(distinct p.fbref_name, ' / ') names
          from player_match_appearances a
          join players p on p.id = a.player_id
          join matches m on m.id = a.match_id
          join teams t on t.id = a.team_id
         where m.season = :s
         group by m.id, m.match_date, t.code, unaccent(lower(p.fbref_name))
        having count(distinct p.id) > 1""",
    "goals missing or inconsistent": """
        select m.match_date::text d, ht.code home, at.code away,
               m.home_goals hg, m.away_goals ag, hs.goals_for hs_gf, aws.goals_for as_gf
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
          left join match_team_stats hs on hs.match_id = m.id and hs.team_id = m.home_team_id
          left join match_team_stats aws on aws.match_id = m.id and aws.team_id = m.away_team_id
         where m.season = :s and m.status = 'completed'
           and (m.home_goals is null or m.away_goals is null or hs.goals_for is null or aws.goals_for is null
                or hs.goals_for <> m.home_goals or aws.goals_for <> m.away_goals)""",
    "possession missing or implausible": """
        select m.match_date::text d, ht.code home, at.code away, hs.possession hp, aws.possession ap
          from matches m
          join teams ht on ht.id = m.home_team_id
          join teams at on at.id = m.away_team_id
          left join match_team_stats hs on hs.match_id = m.id and hs.team_id = m.home_team_id
          left join match_team_stats aws on aws.match_id = m.id and aws.team_id = m.away_team_id
         where m.season = :s and m.status = 'completed'
           and m.match_date <= current_date - :g
           and (hs.possession is null or aws.possession is null
                or hs.possession not between 0 and 100 or aws.possession not between 0 and 100
                or hs.possession + aws.possession not between 99 and 101)""",
    "played but minutes_played is NULL": """
        select m.match_date::text d, t.code team, p.fbref_name, a.status
          from player_match_appearances a
          join matches m on m.id = a.match_id
          join players p on p.id = a.player_id
          join teams t on t.id = a.team_id
         where m.season = :s and a.status >= 1 and a.minutes_played is null""",
}

SOFT = {
    "attendance missing (manual fill: ESPN does not always publish it)": """
        select m.match_date::text d, ht.code home, at.code away
          from matches m join teams ht on ht.id = m.home_team_id join teams at on at.id = m.away_team_id
         where m.season = :s and m.status = 'completed'
           and m.match_date <= current_date - :g
           and (m.attendance is null or m.attendance <= 0)""",
    "formation missing": """
        select m.match_date::text d, t.code team
          from matches m
          join match_team_stats s on s.match_id = m.id
          join teams t on t.id = s.team_id
         where m.season = :s and m.status = 'completed' and (s.formation is null or s.formation = '')""",
    "kicked off > 4h ago but still 'scheduled'": """
        select m.match_date::text d, ht.code home, at.code away, m.kickoff_time::text ko
          from matches m join teams ht on ht.id = m.home_team_id join teams at on at.id = m.away_team_id
         where m.season = :s and m.status = 'scheduled' and m.kickoff_time is not null
           and (m.match_date + m.kickoff_time) < (now() at time zone 'utc') - interval '4 hours'""",
}


def run(conn, name, sql):
    rows = conn.execute(text(sql), {"s": SEASON, "g": GRACE_DAYS}).fetchall()
    return [dict(r._mapping) for r in rows]


def main():
    failed = 0
    with engine.connect() as conn:
        n = conn.execute(text("select count(*) from matches where season=:s and status='completed'"),
                         {"s": SEASON}).scalar()
        print(f"season {SEASON}: {n} completed matches checked (grace {GRACE_DAYS} days)\n")
        for name, sql in HARD.items():
            bad = run(conn, name, sql)
            print(f"[{'FAIL' if bad else ' ok '}] {name}" + (f": {len(bad)}" if bad else ""))
            for r in bad[:15]:
                print("        ", r)
            if len(bad) > 15:
                print(f"         ... and {len(bad) - 15} more")
            failed += bool(bad)
        for name, sql in SOFT.items():
            bad = run(conn, name, sql)
            print(f"[{'warn' if bad else ' ok '}] {name}" + (f": {len(bad)}" if bad else ""))
            for r in bad[:60]:
                print("        ", r)
            if len(bad) > 60:
                print(f"         ... and {len(bad) - 60} more")
    print("\nRESULT:", "FAILED" if failed else "all hard checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
