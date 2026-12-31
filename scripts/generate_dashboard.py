"""
EPL model: Kelly betting decisions + visual dashboard.

Replicates the actual spreadsheet formula (verified against the real
epl2526.xlsx file, not assumed):
  - kf (raw Kelly fraction) = model_prob - (1-model_prob)/b, where b is
    the American moneyline converted to net decimal odds.
  - Only bet if kf >= 2 x model_versions.min_edge_threshold (the
    dynamically-computed edge threshold from fit_model.py -- an
    empirical proxy for "meaningfully above the typical edge").
  - Only bet if the team has played at least 5 matches this season
    (confirmed via the real data: the spreadsheet's '#' column is the
    MATCHWEEK number, not a row index -- '#'<=5 means "skip the first
    5 gameweeks," giving rolling features real time to stabilize).
  - stake = kf * current_bankroll * 0.15 (the spreadsheet's own
    conservative fraction -- 15% of full Kelly, not half or quarter).
  - Only bet if the model's predicted probability falls in [0.3, 0.7]
    (PROB_BAND_LOW/HIGH below). Historical validation showed this
    roughly triples profit and is profitable in 6/6 seasons, but a
    formal significance test didn't clear the conventional bar (p=0.07)
    -- shipping this as a deliberate decision, not a proven edge.

Current bankroll is computed dynamically: the season's starting bankroll
(STARTING_BANKROLL, $2,500 -- reset at the start of each season; 2025-26
also started from $2,500 and ended at $2,176.93) plus the sum of any
already-settled bets' profit for the season. No hardcoded running total to
maintain -- it just adds up correctly every time this runs.

Writes a `bets` row for every match with a computed decision (stake=0
rows included, so "the model considered this and passed" is itself a
permanent record -- separate concern from recording actual outcomes,
which happens later once a match completes).

Generates a simple, mobile-readable HTML dashboard. Meant to be run
on the same schedule as the odds/lineup scrapers, regenerating whenever
fresh data might be available.

SETUP:
    pip install sqlalchemy psycopg2-binary patsy --break-system-packages
    (patsy added 2026-09-03 -- needed to reconstruct the strtD spline
    basis at prediction time; see compute_probability/spline_basis)

Set DATABASE_URL the same way as the other scripts.

DASHBOARD LAYOUT (tabbed layout ported from nhl_generate_dashboard.py, 2026-12-12)
--------------------------------------------------------------------------
Betting logic is unchanged. The page is a title, a render time, the "Needs attention" box and six tabs
(sticky tab bar, the URL hash remembers the tab, left/right arrow keys switch):

- Matchweek: the current matchweek while that round is in progress (some games done, some not), otherwise the
  next one. Two rows per game, home first, with merged Date / Kickoff (ET) / Matchup cells. Rows with a bet
  are tinted. The model's implied moneyline sits under Model %, the actual moneyline under Market %. The whole
  round stays listed until it is finished: a game that has kicked off shows its score (or "in progress" /
  "awaiting result") under the matchup, and its figures are the ones recorded in `bets` before kickoff, not
  recalculated (see get_matchweek_tab_games). The betting loop never rewrites a bet row after kickoff.
- Last matchweek: one block, same as a row in "By matchweek", opened fully.
- Season summary: the at-a-glance row and the wallet & LogLoss chart (inline SVG: wallet $ and cumulative
  average LL delta, daily $ result bars below, x axis spanning the whole fixture list). Hovering or tapping a
  daily bar shows that day's record, result, bank, LogLoss and each bet.
- By matchweek / By team: collapsible blocks with Bets, Record, Wagered, Profit, Return, Picks Correct and
  LogLoss (model / market / delta) over the bets placed and over all games. Each opens to a "Bets placed" and
  an "All games" table: one row per game, away side first, score (A-H), wager & result, and a Model Result /
  Market Result column (see "Picks correct" below).
- Past seasons: walk-forward backtest, in the same grid, chained from a $2,500 start in 2020-21 (Start Bank,
  End Bank, Wallet Return).

Season dropdown (Season summary, By matchweek, By team): the current season uses real bets and live model
figures, as before. Every other season in the list comes from the walk-forward backtest's game rows
(backtest_games, written by backtest_seasons.py), shown from a fresh $2,500 -- so record, return and LogLoss
match the Past seasons tab, while Wagered / Profit do not (that tab compounds). Each non-default season is
written to docs/seasons/<season>.json and loaded when picked, so the workflow must commit that folder too.

Matchweek definitions (see get_matchweek_context). Matchweek NUMBERS are used, not dates,
because postponed matches keep their original matchweek number but get a new date (2025-26
matchweek 31 spans Feb-May):
  - last completed matchweek = highest matchweek number with a completed match;
  - next matchweek = lowest matchweek number >= that with a match not yet completed.
    If that is the same matchweek (a round in progress), it IS the "next (or current)"
    matchweek and "last matchweek" falls back to the previous round.
Any match with a posted lineup, or kicking off today, is also listed in the matchweek
table (the candidate set the betting loop has always used), so nothing the loop evaluates
is hidden.

Detail season: the season the page opens on is whichever season has the most recent completed
match, so it flips to the new season by itself when that season's first match finishes.
Override with the DETAIL_SEASON env var (e.g. 2526).

Bank: in-year. Every season starts at STARTING_BANKROLL ($2,500) and compounds only with that
season's own settled bets. Wallet Return = (ending bank - starting bank) / starting bank.
Past seasons: $2,500 invested at the start of 2020-21 (CHAIN_START_BANKROLL) with each season's
ending bank carried into the next. season_backtests holds each season on a flat reset basis
($2,176.93 per backtest_seasons.py); because that script sizes every stake off the running bank
(stake = Kelly x current bank, bank updated after each bet), a season's result scales exactly
with its starting bank, so the chain is computed here by rescaling the stored dollars -- no
re-run needed. Start Bank / End Bank / Wagered / Profit are the chained figures; Return
(profit / wagered), record and LogLoss are unaffected. The Total row's Wallet Return is the
cumulative return on the original $2,500. This is separate from 2026-27, whose bank is $2,500
for the actual betting decisions.

Picks correct: the model and the market each "pick" the side with the higher probability (ties go to home);
a draw counts against whichever side was picked. Games where either side lacks a probability are left out of
that block's denominator. The Model Result / Market Result columns show the same per-game verdict (check = the
picked side won, x = it did not, dash = no pick could be judged), so the x/y counts tie out to the rows below.

Dollar amounts are shown in whole dollars throughout; decimals are kept only for LogLoss, return % and
Model / Market %. The Updated stamp is Eastern time, 12-hour.

All figures for the current season come from the real `bets` table (stake, outcome, profit);
its Model % / Market % / LogLoss are recomputed live, as before.
"""

import os
import re
import math
import json
import html as html_lib
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import patsy
from sqlalchemy import create_engine, text

import psycopg2.extensions

# Postgres NUMERIC columns (odds, stake, profit, ...) come back from psycopg2 as decimal.Decimal, and Python
# refuses to mix Decimal with float (float - Decimal / Decimal raises TypeError). Rather than casting
# value-by-value wherever it happens to fail, convert every NUMERIC to float at the driver, once, so nothing
# downstream ever sees a Decimal. (Float precision is fine here: odds, stakes and probabilities.)
psycopg2.extensions.register_type(psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "NUMERIC_AS_FLOAT",
    lambda value, cur: float(value) if value is not None else None))

DATABASE_URL = os.environ["DATABASE_URL"]
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=280)

SEASON = 2627
KELLY_FRACTION = 0.15
MIN_GAMES_PLAYED = 5
STARTING_BANKROLL = 2500.00  # each season's bank resets to this at the start of the season (set 2026-10-09)
# Past seasons: a hypothetical $2,500 invested at the start of the first backtested season (2020-21), with each
# season's ending bank carried into the next so the table shows the effect of compounding.
CHAIN_START_BANKROLL = 2500.00
# season_backtests dollar figures were computed from a flat per-season reset (backtest_seasons.py's
# STARTING_BANKROLL, recorded in each row's notes as "resets to $X"). Used only as a fallback if a row's notes
# can't be parsed. See chain_backtest_seasons for why rescaling those figures is exact.
BACKTEST_BASE_BANKROLL = 2176.93
OUTPUT_PATH = "docs/index.html"  # GitHub Pages serves from /docs by default
SEASONS_DIR = "docs/seasons"  # one json per season other than the default one, loaded by the season dropdown

# matches.kickoff_time is stored as UTC (epl_scheduler.py reads it as `(match_date + kickoff_time) at time zone 'UTC'`).
EASTERN = ZoneInfo("America/New_York")
# A match is treated as played once this long has passed since kickoff, even if the FBref scraper has not yet
# marked it 'completed' / filled in the score (the scraper only runs once a day and FBref reports lag). Such games
# move out of the current-matchweek table and into the results blocks, shown as "awaiting result".
PLAYED_AFTER = timedelta(hours=3)

# Fixed range of the LL-delta (right) axis in the wallet chart. Early-season variance otherwise stretches the
# axis (it used to autoscale to roughly -0.04..+0.06); values outside the range are clipped at the panel edge.
LL_DELTA_AXIS = (-0.02, 0.02)

# Betting eligibility restriction (added 2026-09-03): only bet when the
# model's own predicted probability falls in this band. Historical
# validation (bootstrap/permutation/leave-out) roughly tripled profit and
# was profitable in 6/6 seasons, but did NOT clear a conventional
# significance bar (p=0.07) -- profit is concentrated in a handful of
# underdog wins. Shipping anyway per explicit decision, not because the
# edge is proven durable. Revisit if live results diverge badly from the
# historical pattern.
PROB_BAND_LOW = 0.3
PROB_BAND_HIGH = 0.7


def season_start_bankroll(season):
    """Every season starts from STARTING_BANKROLL. Kept as a function so a one-off per-season
    override would be a one-line change."""
    return STARTING_BANKROLL


def get_latest_model(engine):
    with engine.connect() as conn:
        version = conn.execute(
            text("""select id, fit_date, min_edge_threshold, spline_config, notes
                     from model_versions order by fit_date desc limit 1""")
        ).fetchone()
        if version is None:
            raise RuntimeError("No model_versions found -- run fit_model.py first.")
        coefs = conn.execute(
            text("select feature_name, coefficient from model_coefficients where model_version_id = :vid"),
            {"vid": version[0]},
        ).fetchall()
    return version, {name: coef for name, coef in coefs}


def get_missing_xg_count(engine):
    """Same query as enter_xg.py's get_missing_xg, just a count for the
    dashboard's warning banner -- enter_xg.py itself has to stay a local,
    interactive script (it prompts for input, which can't run inside a
    scheduled cloud job), so this is just the visible reminder that
    something needs your attention there."""
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select count(*)
                from matches m
                left join match_team_stats mts_h on mts_h.match_id = m.id and mts_h.team_id = m.home_team_id
                left join match_team_stats mts_a on mts_a.match_id = m.id and mts_a.team_id = m.away_team_id
                where m.status = 'completed'
                  and (mts_h.xg is null or mts_a.xg is null or mts_h.id is null or mts_a.id is null)
            """)
        ).fetchone()
    return row[0]


# Shared by every "is this player's rating usable?" check below. Mirrors v_team_lineup_ratings_predicted EXACTLY: same
# lateral pick of the player_ratings row (this team's row first, newest effective_date), same rating_release_dates
# switch between rating_a (match on/after the season's EA FC release) and rating_p (before it). Keeping the check
# in lockstep with the view means it can never disagree with what the model actually averaged. Needed because a
# player_ratings row can EXIST while the rating the model uses is still NULL (e.g. a pre-release row created from
# rating_l/rating_p that the EA FC import never filled in rating_a for); avg() then silently drops that player.
# The checks that only asked "does a row exist?" missed exactly that case.
_EFFECTIVE_RATING_JOIN = """
    left join rating_release_dates rrd on rrd.season = m.season
    left join lateral (
        select x.rating_p, x.rating_a
        from player_ratings x
        where x.player_id = pl.player_id and x.season = m.season
          and (x.team_id = pl.team_id or x.team_id is null)
        order by (x.team_id = pl.team_id) desc, x.effective_date desc
        limit 1
    ) pr on true
"""
_EFFECTIVE_RATING_IS_NULL = (
    "(case when rrd.release_date is not null and m.match_date >= rrd.release_date "
    "then pr.rating_a else pr.rating_p end) is null"
)


def get_missing_ratings_count(engine):
    """Same two kinds of player as add_player_ratings.py's get_missing_ratings, just a count for the warning
    banner -- same reasoning as the xG one, this has to stay an interactive local script, not something a
    scheduled job can run on its own. (1) no player_ratings row at all for (player, team, season); (2) a row
    exists, but the rating the model uses is NULL (starter OR bench), for an upcoming match or for any match on/after
    the season's EA FC release. Earlier finished matches are left out: they need rating_p, which the script
    doesn't fill in."""
    with engine.connect() as conn:
        row = conn.execute(
            text(f"""
                select count(*) from (
                    select distinct player_id, team_id from (
                        select player_id, team_id from player_match_appearances pma
                        join matches m on m.id = pma.match_id where m.season = :season
                        union
                        select player_id, team_id from predicted_lineups pl
                        join matches m on m.id = pl.match_id where m.season = :season
                    ) seen
                    where not exists (
                        select 1 from player_ratings pr
                        where pr.player_id = seen.player_id and pr.team_id = seen.team_id and pr.season = :season
                    )
                    union
                    select pl.player_id, pl.team_id
                    from predicted_lineups pl
                    join matches m on m.id = pl.match_id
                    {_EFFECTIVE_RATING_JOIN}
                    where m.season = :season and pl.predicted_status in (1, 2)
                      and (m.status = 'scheduled' or m.match_date >= rrd.release_date)
                      and {_EFFECTIVE_RATING_IS_NULL}
                ) x
            """),
            {"season": SEASON},
        ).fetchone()
    return row[0]


def get_headcount_issues_count(engine):
    """A genuinely different check from missing ratings -- this catches
    a malformed/incomplete ESPN API response for a specific player (the
    parsing loop silently skips an entry with no name field), not a
    'we don't have this player's data yet' situation. Since
    get_or_create_player() always creates a row for any name it DOES
    see, the starter count should basically never legitimately drop
    below 11 for a posted lineup."""
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select count(*) from (
                    select pl.match_id, pl.team_id, count(*) filter (where pl.predicted_status = 2) as starters
                    from predicted_lineups pl
                    join matches m on m.id = pl.match_id
                    where m.season = :season
                    group by pl.match_id, pl.team_id
                    having count(*) filter (where pl.predicted_status = 2) != 11
                ) x
            """),
            {"season": SEASON},
        ).fetchone()
    return row[0]


def get_starter_counts(engine, season):
    """Maps every (match_id, team_id) with ANY predicted_lineups rows this
    season to its posted starter count -- not filtered down to just the
    mismatched ones (that's get_headcount_issues_count's job for the
    summary banner). Used to show a per-row 'Lineup Check' note right next
    to each match/team's own betting recommendation, so a bad lineup pull
    is visible exactly where it matters, not just as an aggregate count
    somewhere else on the page."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                select pl.match_id, pl.team_id, count(*) filter (where pl.predicted_status = 2) as starters
                from predicted_lineups pl
                join matches m on m.id = pl.match_id
                where m.season = :season
                group by pl.match_id, pl.team_id
            """),
            {"season": season},
        ).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def get_lineup_missing_ratings(engine, season):
    """A genuinely different problem from a bad headcount: a team can show
    exactly 11 posted starters (headcount check passes clean) while some
    of those specific players have no USABLE rating -- either no
    player_ratings row for this team/season, or a row whose rating for the
    match date (rating_a on/after the EA FC release, rating_p before it) is
    NULL. They silently drop out of the starters_rating / bench_rating
    average (avg() just skips nulls) rather than causing any visible error.
    Covers the bench as well as the starters (bertD uses the bench average).

    Returns {(match_id, team_id): {"starters": [names], "bench": [names]}}
    for every team-match with at least one such player."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"""
                select pl.match_id, pl.team_id, pl.predicted_status, p.fbref_name
                from predicted_lineups pl
                join matches m on m.id = pl.match_id
                join players p on p.id = pl.player_id
                {_EFFECTIVE_RATING_JOIN}
                where m.season = :season and pl.predicted_status in (1, 2)
                  and {_EFFECTIVE_RATING_IS_NULL}
                order by pl.match_id, pl.team_id, pl.predicted_status desc, p.fbref_name
            """),
            {"season": season},
        ).fetchall()
    out = {}
    for match_id, team_id, status, name in rows:
        entry = out.setdefault((match_id, team_id), {"starters": [], "bench": []})
        entry["starters" if status == 2 else "bench"].append(name.title())
    return out


def lineup_check_message(starter_counts, missing_ratings, match_id, team_id):
    count = starter_counts.get((match_id, team_id))
    if count is None:
        return "No lineup posted yet"
    messages = []
    if count != 11:
        messages.append(f"{count} starters posted (expected 11)")
    missing = missing_ratings.get((match_id, team_id))
    if missing:
        for label, key in (("starter", "starters"), ("bench player", "bench")):
            names = missing[key]
            if names:
                messages.append(f"{len(names)} {label}{'s' if len(names) != 1 else ''} "
                                f"missing a {SEASON} rating ({', '.join(names)})")
    return "; ".join(messages)


def get_current_bankroll(engine):
    """In-year bank: the season's starting bankroll plus only this season's own settled bets."""
    with engine.connect() as conn:
        settled_profit = conn.execute(
            text("""
                select coalesce(sum(b.profit), 0)
                from bets b join matches m on m.id = b.match_id
                where m.season = :season and b.outcome is not null
            """),
            {"season": SEASON},
        ).fetchone()[0]
    return season_start_bankroll(SEASON) + float(settled_profit)


def get_matchweek_context(engine, season):
    """(next_mw, last_mw, in_progress) for a season, by matchweek NUMBER (postponed matches keep their original
    number but move date, so dates would mislead -- see module docstring).
      last_done   = highest matchweek with a completed match
      next_mw     = lowest matchweek >= last_done with a match not yet completed (None if none left)
      last_mw     = last_done, unless the next matchweek is that same round still in progress, in which
                    case the previous completed round.
      in_progress = True when next_mw is that same round still in progress -- i.e. next_mw is really the
                    CURRENT matchweek (some of its games are done, some are not). The dashboard labels the
                    table "Current matchweek" then, and "Next matchweek" only between rounds."""
    with engine.connect() as conn:
        last_done = conn.execute(
            text("select max(matchweek) from matches where season = :season and status = 'completed'"),
            {"season": season},
        ).fetchone()[0]
        if last_done is None:
            next_mw = conn.execute(
                text("select min(matchweek) from matches where season = :season and status != 'completed'"),
                {"season": season},
            ).fetchone()[0]
        else:
            next_mw = conn.execute(
                text("""select min(matchweek) from matches
                        where season = :season and status != 'completed' and matchweek >= :last_done"""),
                {"season": season, "last_done": last_done},
            ).fetchone()[0]
        last_mw = last_done
        in_progress = last_done is not None and next_mw is not None and next_mw <= last_done
        if in_progress:
            last_mw = conn.execute(
                text("""select max(matchweek) from matches
                        where season = :season and status = 'completed' and matchweek < :next_mw"""),
                {"season": season, "next_mw": next_mw},
            ).fetchone()[0]
    return next_mw, last_mw, in_progress


def get_candidate_matches(engine, next_mw):
    """Every not-yet-completed match the betting loop should evaluate and the page should list: the whole
    next matchweek, plus (as before) anything kicking off today or with a posted lineup."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                select distinct m.id, m.match_date, m.kickoff_time, m.matchweek,
                       ht.code as home_code, at.code as away_code,
                       ht.id as home_id, at.id as away_id
                from matches m
                join teams ht on ht.id = m.home_team_id
                join teams at on at.id = m.away_team_id
                where m.season = :season and m.status != 'completed'
                  and (m.match_date = current_date
                       or m.matchweek = :next_mw
                       or exists (select 1 from predicted_lineups pl where pl.match_id = m.id))
                order by m.match_date, m.kickoff_time, m.id
            """),
            {"season": SEASON, "next_mw": next_mw},
        ).fetchall()
    return rows


def get_matchweek_tab_games(engine, evaluated, matchweek, coefs, spline_config, starter_counts, missing_ratings):
    """What the Matchweek tab lists. Display only, writes nothing.

    `evaluated` is the betting loop's games that are not played yet. Every game of the matchweek (plus anything
    dated today) that has kicked off or is completed replaces or joins them, showing what was recorded in `bets`
    before kickoff: model probability, moneyline, stake and result. A side with no bets row (nothing was recorded
    for it) falls back to the current model and bet odds and shows as no bet."""
    with engine.connect() as conn:
        matches = conn.execute(
            text("""
                select m.id, m.match_date, m.kickoff_time, m.matchweek, ht.code, at.code, ht.id, at.id,
                       m.home_goals, m.away_goals, m.status
                from matches m
                join teams ht on ht.id = m.home_team_id
                join teams at on at.id = m.away_team_id
                where m.season = :season and (m.matchweek = :mw or m.match_date = current_date)
            """),
            {"season": SEASON, "mw": matchweek},
        ).fetchall()
        bet_rows = conn.execute(
            text("""
                select b.match_id, b.team_id, b.predicted_prob, b.odds_used, b.stake, b.outcome
                from bets b join matches m on m.id = b.match_id
                where m.season = :season
            """),
            {"season": SEASON},
        ).fetchall()
    recorded = {(r[0], r[1]): r[2:] for r in bet_rows}

    started = []
    for (match_id, match_date, kickoff, mw, home_code, away_code, home_id, away_id,
         home_goals, away_goals, status) in matches:
        completed = status == "completed"
        if not (completed or match_has_kicked_off(match_date, kickoff) or match_is_played(match_date, kickoff)):
            continue
        if completed and home_goals is not None and away_goals is not None:
            score = f"Final {away_goals}-{home_goals}"  # away first, matching "Away @ Home"
        elif completed or match_is_played(match_date, kickoff):
            score = "awaiting result"
        else:
            score = "in progress"
        game = {"match_id": match_id, "match_date": match_date, "kickoff": kickoff, "matchweek": mw,
                "home_code": home_code, "away_code": away_code, "score": score}
        for team_id, team_code, is_home in ((home_id, home_code, True), (away_id, away_code, False)):
            if (match_id, team_id) in recorded:
                model_prob, ml, stake, outcome = recorded[(match_id, team_id)]
            else:
                odds = get_bet_odds(engine, match_id)
                ml = (odds[0] if is_home else odds[1]) if odds else None
                features = get_match_features(engine, match_id, team_id)
                model_prob = compute_probability(coefs, team_code, features, spline_config) if features else None
                stake, outcome = 0, None
            game["home" if is_home else "away"] = {
                "status": "started", "model_prob": model_prob, "implied_prob": moneyline_to_implied_prob(ml),
                "ml": ml, "stake": float(stake or 0), "outcome": outcome, "team_code": team_code, "is_home": is_home,
                "lineup_check": lineup_check_message(starter_counts, missing_ratings, match_id, team_id),
            }
        started.append(game)

    started_ids = {g["match_id"] for g in started}
    games = [g for g in evaluated if g["match_id"] not in started_ids] + started
    # Ordered by Eastern date so that every merged Date cell covers consecutive rows.
    return sorted(games, key=lambda g: (eastern_kickoff(g["match_date"], g["kickoff"])[0],
                                        g["kickoff"] or dtime.min, str(g["match_id"])))


def kickoff_utc(match_date, kickoff):
    """Kickoff as an aware UTC datetime, or None when kickoff_time is not stored yet."""
    if match_date is None or kickoff is None:
        return None
    return datetime.combine(match_date, kickoff, tzinfo=timezone.utc)


def match_is_played(match_date, kickoff, now=None):
    """True once PLAYED_AFTER has passed since kickoff. With no stored kickoff time, falls back to the date
    alone: played only once that date is before today (UTC), so a same-day game with an unknown time stays up."""
    now = now or datetime.now(timezone.utc)
    ko = kickoff_utc(match_date, kickoff)
    if ko is not None:
        return now >= ko + PLAYED_AFTER
    return match_date is not None and match_date < now.date()


def match_has_kicked_off(match_date, kickoff, now=None):
    """True once kickoff has passed (unknown kickoff time counts as not kicked off). Used to stop the betting
    loop from rewriting a bet's stake/odds/placed_at after the game has started."""
    now = now or datetime.now(timezone.utc)
    ko = kickoff_utc(match_date, kickoff)
    return ko is not None and now >= ko


def eastern_kickoff(match_date, kickoff):
    """(eastern date, 'h:mm AM ET' string) for a match. Falls back to the stored date and 'TBD' when no kickoff
    time is stored."""
    ko = kickoff_utc(match_date, kickoff)
    if ko is None:
        return match_date, "TBD"
    et = ko.astimezone(EASTERN)
    hour12 = et.hour % 12 or 12
    return et.date(), f"{hour12}:{et.minute:02d} {'AM' if et.hour < 12 else 'PM'} ET"


def updated_stamp_et(now=None):
    """'YYYY-MM-DD h:mm AM/PM ET' for the dashboard's Updated stamp (Eastern, 12-hour; handles EST/EDT)."""
    et = (now or datetime.now(timezone.utc)).astimezone(EASTERN)
    hour12 = et.hour % 12 or 12
    return f"{et:%Y-%m-%d} {hour12}:{et.minute:02d} {'AM' if et.hour < 12 else 'PM'} ET"


def get_detail_season(engine):
    """Season shown in the at-a-glance row, chart and drilldowns: the one with the most recent completed
    match. DETAIL_SEASON env var overrides (e.g. DETAIL_SEASON=2526)."""
    override = os.environ.get("DETAIL_SEASON", "").strip()
    if override:
        return int(override)
    with engine.connect() as conn:
        row = conn.execute(text("select max(season) from matches where status = 'completed'")).fetchone()
    return row[0] if row and row[0] else SEASON


def get_season_bounds(engine, season):
    """First and last fixture dates of a season, for the chart's full-season x axis."""
    with engine.connect() as conn:
        row = conn.execute(
            text("select min(match_date), max(match_date) from matches where season = :season"),
            {"season": season},
        ).fetchone()
    return row[0], row[1]


def get_match_features(engine, match_id, team_id):
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select avgatt, xgfpgd, xgapgd, gkpgd, possd, strtd, bertd, stmsd, formcd
                from v_match_model_features_predicted
                where match_id = :match_id and team_id = :team_id
            """),
            {"match_id": match_id, "team_id": team_id},
        ).fetchone()
    return row


def get_games_played(engine, team_id, before_date):
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select count(*) from matches
                where season = :season and status = 'completed' and match_date < :before_date
                  and (home_team_id = :team_id or away_team_id = :team_id)
            """),
            {"season": SEASON, "before_date": before_date, "team_id": team_id},
        ).fetchone()
    return row[0]


def get_latest_odds(engine, match_id):
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select home_odds, away_odds, line_type from odds
                where match_id = :match_id and source = 'espn_draftkings'
                order by captured_at desc limit 1
            """),
            {"match_id": match_id},
        ).fetchone()
    return row


def get_bet_odds(engine, match_id):
    """The odds row bets are evaluated against. Prefers the lineup_release snapshot (captured at T-50 by the
    Cloudflare trigger Worker, around lineup release), so a later closing snapshot (T-5, kept for the data model)
    never changes a bet. If a match has no lineup_release row (e.g. that capture failed), falls back to the
    newest row, which is the previous behaviour: a closing row is still bettable, an opening row is not."""
    with engine.connect() as conn:
        row = conn.execute(
            text("""
                select home_odds, away_odds, line_type from odds
                where match_id = :match_id and source = 'espn_draftkings'
                order by (line_type = 'lineup_release') desc, captured_at desc limit 1
            """),
            {"match_id": match_id},
        ).fetchone()
    return row


def spline_basis(value, knots, degree=3, lower_bound=None, upper_bound=None):
    """Reconstructs the exact same B-spline basis patsy produced at fit
    time for a single raw value, using the knot locations (and explicit
    boundary knots) stored in model_versions.spline_config. Must stay in
    lockstep with fit_model.py's build_formula -- same knots, same
    bounds, same degree, include_intercept=False -- or the basis won't
    match the stored coefficients.

    lower_bound/upper_bound MUST be passed and must be the training
    data's actual min/max: patsy's bs() infers boundary knots from
    whatever data it's given, and a single live value has no "range" of
    its own to infer from -- without an explicit bound this raises a
    ValueError the instant a live value falls outside the guessed range.
    A live match's strtD more extreme than anything in training data is
    clipped into range rather than crashing the whole dashboard run."""
    if lower_bound is not None and upper_bound is not None:
        value = min(max(value, lower_bound), upper_bound)
    formula = (f"bs(x, knots={knots!r}, degree={degree}, "
               f"lower_bound={lower_bound!r}, upper_bound={upper_bound!r}, include_intercept=False) - 1")
    design = patsy.dmatrix(formula, {"x": [value]})
    return list(design[0])


def compute_probability(coefs, team_code, features, spline_config=None):
    # Cast every value to float explicitly. Postgres NUMERIC columns
    # come back as Decimal via SQLAlchemy, and the 9 named features
    # below stay Decimal-consistent throughout (Decimal coefficient *
    # Decimal feature value), so that part silently worked. But a team
    # with no fixed-effect coefficient (the promoted teams -- they've
    # never appeared in the model's training data) hits the .get(...,
    # 0.0) fallback, a literal Python float -- Decimal += float raises
    # TypeError. Casting everything to float up front avoids this
    # regardless of what type any individual value happens to be.
    logit = float(coefs.get("Intercept", 0.0))
    spline_config = spline_config or {}
    names = ["avgatt", "xgfpgd", "xgapgd", "gkpgd", "possd", "strtd", "bertd", "stmsd", "formcd"]
    for name, value in zip(names, features):
        if value is None:
            return None
        if name == "possd":
            continue  # tracked descriptively but not part of the regression formula
        if name in spline_config:
            cfg = spline_config[name]
            basis_values = spline_basis(float(value), cfg["knots"], cfg.get("degree", 3),
                                         cfg.get("lower_bound"), cfg.get("upper_bound"))
            for i, bv in enumerate(basis_values):
                logit += float(coefs.get(f"{name}_bs{i}", 0.0)) * bv
            continue
        logit += float(coefs.get(name, 0.0)) * float(value)
    logit += float(coefs.get(f"C(team_code)[T.{team_code}]", 0.0))
    return 1 / (1 + math.exp(-logit))


def moneyline_to_implied_prob(ml):
    if ml is None:
        return None
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)


def moneyline_to_net_odds(ml):
    return ml / 100 if ml > 0 else -100 / ml


# --------------------------- price ladder ---------------------------
# Only one book is scraped, so each side the model likes is also priced one step either side of the scraped line.
# Steps are the DraftKings moneylines seen so far.

def get_odds_ladder(engine):
    """Every distinct DraftKings moneyline scraped, ordered worst price to best for the bettor."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            select home_odds from odds where source = 'espn_draftkings' and home_odds is not null
            union
            select away_odds from odds where source = 'espn_draftkings' and away_odds is not null""")).fetchall()
    prices = {int(r[0]) for r in rows}
    if -100 in prices:  # -100 and +100 are the same price
        prices = (prices - {-100}) | {100}
    return sorted(prices, key=moneyline_to_implied_prob, reverse=True)


def neighbor_prices(ml, ladder):
    """(one step worse, one step better) than ml on the ladder; None where the ladder ends."""
    here = moneyline_to_implied_prob(float(ml))
    worse = [x for x in ladder if moneyline_to_implied_prob(x) > here + 1e-9]
    better = [x for x in ladder if moneyline_to_implied_prob(x) < here - 1e-9]
    return (worse[-1] if worse else None), (better[0] if better else None)


def price_rungs(model_prob, ml, line_type, bankroll, edge_threshold, games_played, ladder):
    """{"worse" | "at" | "better": evaluate_side at that price}, or None where the ladder ends."""
    worse, better = neighbor_prices(ml, ladder)
    return {name: None if price is None else
            evaluate_side(model_prob, float(price), line_type, bankroll, edge_threshold, games_played)
            for name, price in (("worse", worse), ("at", ml), ("better", better))}


def bet_to_make(rungs):
    """The evaluation to act on: the scraped line if it is a bet, else one step better if that is, else None.
    (A worse price can never turn a pass into a bet, so it does not need checking.)"""
    for name in ("at", "better"):
        ev = rungs.get(name)
        if ev and ev["status"] == "bet":
            return ev
    return None


def min_acceptable_moneyline(model_prob, edge_threshold):
    """Worst American line at which the side is still a bet under evaluate_side's rule, kf >= 2 * threshold.
    kf = p - (1-p)/b, so it qualifies when b >= (1-p)/(p - 2t). None when no price can qualify."""
    p, t = float(model_prob), 2 * float(edge_threshold)
    if p <= t or p >= 1:
        return None
    b = (1 - p) / (p - t)
    if b >= 1:
        return int(math.ceil(100 * b - 1e-9))
    return -int(math.floor(100 / b + 1e-9))


def price_ladder_html(rungs, floor=None):
    """The $ Amount cell: stake one price step worse, at the scraped line (bold), and one step better, then the
    lowest line that is still a bet."""
    lines = []
    for name in ("worse", "at", "better"):
        ev = rungs.get(name)
        if ev is None:
            continue
        amount = f"${ev['stake']:,.0f}" if ev["status"] == "bet" else "no"
        style = "font-weight:700;" if name == "at" else "color:var(--muted);"
        lines.append(f"<div class=\"rung\" style=\"{style}\"><span>{fmt_ml(ev['moneyline'])}</span>"
                     f"<span>{amount}</span></div>")
    if floor is not None:
        lines.append(f"<div class=\"tag\">bet at {fmt_ml(floor)} or better</div>")
    return "".join(lines)


def evaluate_side(model_prob, ml, line_type, bankroll, edge_threshold, games_played):
    if model_prob is None:
        return {"status": "no_prediction"}

    implied_prob = moneyline_to_implied_prob(ml)

    if games_played < MIN_GAMES_PLAYED:
        return {"status": "too_early", "model_prob": model_prob, "implied_prob": implied_prob,
                "line_type": line_type, "games_played": games_played}
    if ml is None:
        return {"status": "no_odds", "model_prob": model_prob}

    if line_type not in ("lineup_release", "closing"):
        # Opening line (or a legacy/untyped row) -- illustrative only. The
        # line can still move a lot before kickoff, so never compute kf/stake
        # off it; wait for the lineup_release snapshot (captured at T-50).
        # ("closing" stays bettable as a fallback for a match whose
        # lineup_release capture failed -- see get_bet_odds.)
        return {"status": "awaiting_closing", "model_prob": model_prob, "implied_prob": implied_prob,
                "line_type": line_type, "moneyline": ml}

    b = moneyline_to_net_odds(ml)
    kf = model_prob - (1 - model_prob) / b

    # Order matters for the label: edge first, band second. A side with no edge is a plain "pass"; only a
    # side that WOULD have been a bet on edge but whose model probability falls outside the validated
    # betting band (see PROB_BAND_LOW/HIGH at the top of this file) is "outside_prob_band".
    if edge_threshold is None or kf < edge_threshold * 2:
        return {"status": "pass", "model_prob": model_prob, "implied_prob": implied_prob,
                "line_type": line_type, "moneyline": ml, "kf": kf}

    if not (PROB_BAND_LOW <= model_prob <= PROB_BAND_HIGH):
        return {"status": "outside_prob_band", "model_prob": model_prob, "implied_prob": implied_prob,
                "line_type": line_type, "moneyline": ml, "kf": kf}

    stake = kf * bankroll * KELLY_FRACTION
    return {"status": "bet", "model_prob": model_prob, "implied_prob": implied_prob,
            "line_type": line_type, "moneyline": ml, "kf": kf, "stake": stake}


def record_bet(conn, match_id, team_id, evaluation):
    stake = evaluation.get("stake", 0) or 0
    conn.execute(
        text("""
            insert into bets (match_id, team_id, predicted_prob, odds_used, stake, placed_at)
            values (:match_id, :team_id, :predicted_prob, :odds_used, :stake, now())
            on conflict (match_id, team_id) do update
                set predicted_prob = excluded.predicted_prob, odds_used = excluded.odds_used,
                    stake = excluded.stake, placed_at = excluded.placed_at
        """),
        # odds_used stores the actual moneyline (e.g. -150), NOT the implied
        # probability -- needed for exact payout math when settling later.
        # implied_prob is still used for the dashboard's own "Market %"
        # display, just not what gets persisted here.
        {"match_id": match_id, "team_id": team_id, "predicted_prob": evaluation.get("model_prob"),
         "odds_used": evaluation.get("moneyline"), "stake": stake},
    )


def _logloss(p, y):
    """Per-instance log loss of probability p against outcome y (1 = the team won, 0 = drew or lost,
    same convention as the previous matchweek summaries). None if p is missing or degenerate."""
    if p is None:
        return None
    p = float(p)
    if not (0 < p < 1):
        return None
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def get_completed_match_results(engine, coefs, spline_config, season):
    """Every completed match of `season`, both team perspectives, as one instance dict per team-match.
    Model % and Market % are ALWAYS recomputed live -- current model coefficients
    against v_match_model_features_predicted, and the latest odds row --
    exactly like the next-matchweek loop does for upcoming games, rather
    than read from any persisted bets row. That means it reflects the
    CURRENT model's read on every match regardless of whether it was ever
    actually bet on, evaluated, or even reached by the pipeline live
    (deliberate choice, not a bug: there's no live-prediction snapshot to
    fall back to for a match the pipeline skipped). Wager amount and bet
    result are the one piece pulled from `bets`, since that's real
    financial history that can't be recomputed after the fact.

    Field names follow the NHL dashboard's instances so the shared rendering code lines up:
    win = the team won the match (a draw counts as not winning, as in moneyline settlement);
    bet_outcome = 'win' / 'loss' from bets.outcome, None while a placed bet is unsettled;
    profit_dollar = bets.profit (None while unsettled).

    Also returns the games that have clearly been played (kickoff + PLAYED_AFTER has passed) but are not yet
    marked 'completed' in `matches` -- the FBref scraper runs once a day and FBref reports lag, so a finished
    game can sit as 'scheduled' with no score for a while. Those instances carry result_known=False, win=None,
    no goals and no LogLoss, so they appear in the results blocks as "awaiting result" but never feed
    LogLoss, picks-correct, or the wallet chart until the real score is in."""
    with engine.connect() as conn:
        matches = conn.execute(
            text("""
                select m.id, m.matchweek, m.match_date, m.kickoff_time, ht.code as home_code, at.code as away_code,
                       ht.id as home_id, at.id as away_id, m.home_goals, m.away_goals, m.status
                from matches m
                join teams ht on ht.id = m.home_team_id
                join teams at on at.id = m.away_team_id
                where m.season = :season and (m.status = 'completed' or m.match_date <= current_date)
                order by m.matchweek desc, m.match_date desc
            """),
            {"season": season},
        ).fetchall()
        bet_rows = conn.execute(
            text("""
                select b.match_id, b.team_id, b.stake, b.outcome, b.profit
                from bets b join matches m on m.id = b.match_id
                where m.season = :season
            """),
            {"season": season},
        ).fetchall()
    bets_by_match_team = {(mid, tid): (float(stake or 0), outcome, float(profit) if profit is not None else None)
                           for mid, tid, stake, outcome, profit in bet_rows}

    instances = []
    for (match_id, matchweek, match_date, kickoff, home_code, away_code, home_id, away_id,
         home_goals, away_goals, status) in matches:
        result_known = status == "completed"
        if result_known:
            if home_goals is None or away_goals is None:
                continue  # marked completed but scores not in yet -- shouldn't normally happen
        elif season != SEASON or not match_is_played(match_date, kickoff):
            # Not completed and not clearly played yet -- belongs in the current-matchweek table. (Only the live
            # season gets "awaiting result" rows; an unfinished match in a past season is just left out.)
            continue
        odds = get_latest_odds(engine, match_id)
        home_ml, away_ml, line_type = odds if odds else (None, None, None)

        for team_id, team_code, opp_code, ml, is_home in [
            (home_id, home_code, away_code, home_ml, True), (away_id, away_code, home_code, away_ml, False)
        ]:
            features = get_match_features(engine, match_id, team_id)
            model_prob = compute_probability(coefs, team_code, features, spline_config) if features else None
            market_prob = moneyline_to_implied_prob(ml)
            model_prob = float(model_prob) if model_prob is not None else None
            market_prob = float(market_prob) if market_prob is not None else None
            if result_known:
                team_goals = home_goals if is_home else away_goals
                opp_goals = away_goals if is_home else home_goals
                y = 1.0 if team_goals > opp_goals else 0.0
                win, logloss, vlogloss = team_goals > opp_goals, _logloss(model_prob, y), _logloss(market_prob, y)
            else:
                win, logloss, vlogloss = None, None, None  # played, score not in the database yet
            stake, bet_outcome, profit = bets_by_match_team.get((match_id, team_id), (0.0, None, None))
            instances.append({
                "game_id": match_id, "matchweek": matchweek, "season": season, "date": match_date,
                "kickoff": kickoff, "team": team_code, "opp": opp_code, "home": is_home,
                "win": win, "result_known": result_known,
                "model_pct": model_prob, "mlpct": market_prob,
                "logloss": logloss, "vlogloss": vlogloss,
                "bets_fire": stake > 0, "stake_dollar": stake, "bet_outcome": bet_outcome,
                "profit_dollar": profit,
                "home_goals": home_goals, "away_goals": away_goals,
            })
    return instances


def get_season_summaries(engine):
    """Every completed season's walk-forward backtest result -- NOT the
    real historical bets table. That table holds whatever model was
    actually live when each bet was historically placed (largely
    Excel-migrated results from years of different, evolving formulas),
    which is a real record of what happened but stops being a fair
    comparison point once the model changes -- it doesn't tell you
    anything about how the CURRENT modeling approach would have done.

    season_backtests is a precomputed table (see backtest_seasons.py,
    run manually, not scheduled -- same pattern as fit_model.py) holding
    a genuine walk-forward backtest: each season refit using only data
    available before it, respecting the historical team-dummy
    introduction rule (no C(team_code) before the 1920-2223 training
    window, matching the original spreadsheet's own formula evolution),
    with today's possD-drop/strtD-spline structure and [0.3,0.7]
    probability band applied at every step. Re-run backtest_seasons.py
    whenever the model or betting-eligibility logic changes, or a new
    season completes, to keep this current. Returned dollar figures are chained (see
    chain_backtest_seasons) from CHAIN_START_BANKROLL."""
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                select season, bets, wins, losses, wagered, profit, return_pct, logloss, market_logloss, notes
                from season_backtests order by season
            """)
        ).fetchall()

    summaries = []
    for season, bets, wins, losses, wagered, profit, return_pct, logloss, market_logloss, notes in rows:
        m = re.search(r"resets to \$([\d,]+(?:\.\d+)?)", notes or "")
        base = float(m.group(1).replace(",", "")) if m else BACKTEST_BASE_BANKROLL
        summaries.append({
            "season": season, "bets_placed": bets, "wins": wins, "losses": losses,
            "wagered": float(wagered), "profit": float(profit),
            "return_pct": float(return_pct) if return_pct is not None else None,
            "model_logloss": float(logloss), "market_logloss": float(market_logloss),
            "base_bankroll": base,
        })
    return chain_backtest_seasons(summaries)


def get_backtest_instances(engine, season_summaries):
    """{season: [instance]} from backtest_games, shaped like get_completed_match_results so the same rendering
    code applies. Stakes and profits are rescaled from the backtest's per-season starting bank to
    STARTING_BANKROLL (exact, see chain_backtest_seasons). Empty until backtest_seasons.py has written rows."""
    scale = {s["season"]: STARTING_BANKROLL / s["base_bankroll"] for s in season_summaries}
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                select g.season, g.match_id, m.matchweek, m.match_date, m.kickoff_time, t.code, o.code,
                       (g.team_id = m.home_team_id) as is_home, m.home_goals, m.away_goals,
                       g.model_prob, g.market_prob, g.status, g.stake, g.outcome, g.profit
                from backtest_games g
                join matches m on m.id = g.match_id
                join teams t on t.id = g.team_id
                join teams o on o.id = case when g.team_id = m.home_team_id then m.away_team_id
                                            else m.home_team_id end
                order by g.season, m.match_date, g.match_id, g.team_id
            """)
        ).fetchall()
    out = {}
    for (season, match_id, matchweek, match_date, kickoff, team, opp, is_home, home_goals, away_goals,
         model_prob, market_prob, status, stake, outcome, profit) in rows:
        if season not in scale:
            continue
        model_prob = float(model_prob) if model_prob is not None else None
        market_prob = float(market_prob) if market_prob is not None else None
        win = logloss = vlogloss = None
        if home_goals is not None and away_goals is not None:
            win = home_goals > away_goals if is_home else away_goals > home_goals
            y = 1.0 if win else 0.0
            logloss, vlogloss = _logloss(model_prob, y), _logloss(market_prob, y)
        fired = status == "bet"
        out.setdefault(season, []).append({
            "game_id": match_id, "matchweek": matchweek, "season": season, "date": match_date,
            "kickoff": kickoff, "team": team, "opp": opp, "home": is_home,
            "win": win, "result_known": win is not None,
            "model_pct": model_prob, "mlpct": market_prob, "logloss": logloss, "vlogloss": vlogloss,
            "bets_fire": fired, "stake_dollar": float(stake or 0) * scale[season] if fired else 0.0,
            "bet_outcome": outcome if fired else None,
            "profit_dollar": float(profit or 0) * scale[season] if fired else None,
            "home_goals": home_goals, "away_goals": away_goals,
        })
    return out


def chain_backtest_seasons(summaries, start_bank=CHAIN_START_BANKROLL):
    """Carries each season's ending bank into the next, starting from start_bank at the first season.

    Exact, not an approximation: backtest_seasons.py sizes each stake as kelly_fraction x CURRENT bank and
    adds the result to the bank after every bet, so the bank is multiplied by (1 + stake/bank x payoff) at
    each bet -- independent of the starting bank. Starting a season with B instead of its stored base bank
    therefore multiplies every stake and profit by B/base. Wagered, profit and the bank figures are rescaled
    accordingly; bet counts, record, return_pct and LogLoss do not depend on the bank and are left alone.
    Adds start_bank / end_bank to each row."""
    bank = start_bank
    out = []
    for s in sorted(summaries, key=lambda x: x["season"]):
        k = bank / s["base_bankroll"]
        profit = s["profit"] * k
        out.append({**s, "wagered": s["wagered"] * k, "profit": profit,
                    "start_bank": bank, "end_bank": bank + profit})
        bank += profit
    return out


# --------------------------- instance grouping + aggregation ---------------------------

def _pair_key(p):
    return (p["date"], p.get("kickoff") or dtime.min, str(p["game_id"]))


def pair_by_game(instances):
    """Groups the per-team-perspective instances back into one row per GAME, away side first, home side
    second, matching how a viewer reads a schedule (consistent away-then-home ordering, actual score
    shown). Returns a list sorted by date/kickoff, each item holding both sides' instance dicts under
    'away'/'home'."""
    by_game = {}
    for x in instances:
        by_game.setdefault(x["game_id"], {})["home" if x["home"] else "away"] = x
    pairs = []
    for game_id, sides in by_game.items():
        away, home = sides.get("away"), sides.get("home")
        if away is None or home is None:
            continue  # shouldn't happen -- both sides are always built for a completed match
        pairs.append({"game_id": game_id, "date": away["date"], "kickoff": away.get("kickoff"),
                      "away": away, "home": home})
    return sorted(pairs, key=_pair_key)


def group_by(instances, key_fn):
    groups = {}
    for x in instances:
        groups.setdefault(key_fn(x), []).append(x)
    return groups


def build_bank_days(instances, start_bank):
    """[(date, in-year bank at end of day, that day's settled $ result)] for every date with a completed match,
    starting from the season's starting bankroll. Days with no settled bet carry a result of 0."""
    by_date = {}
    for x in instances:
        if not x.get("result_known", True):
            continue  # played but score not in yet -- no day on the chart until it is
        by_date.setdefault(x["date"], 0.0)
        if x["bets_fire"] and x["bet_outcome"] in ("win", "loss"):
            by_date[x["date"]] += x["profit_dollar"] or 0.0
    bank, days = start_bank, []
    for d in sorted(by_date):
        bank += by_date[d]
        days.append((d, bank, by_date[d]))
    return days


def cumulative_avg_ll_delta_series(instances):
    """(date, running average of logloss-vlogloss over every instance up to and including that date)
    -- a cumulative average, not a per-day one, so it doesn't whipsaw on days with only a couple of games."""
    by_date = {}
    for x in sorted(instances, key=lambda x: x["date"]):
        if x["logloss"] is not None and x["vlogloss"] is not None:
            by_date.setdefault(x["date"], []).append(x["logloss"] - x["vlogloss"])
    out = []
    total, n = 0.0, 0
    for dt in sorted(by_date):
        for v in by_date[dt]:
            total += v
            n += 1
        out.append((dt, total / n))
    return out


def aggregate(instances):
    """bets/wagered/profit/return are about the fired bets. Wagered, profit and the W-L record only count
    SETTLED bets (bets.outcome set), so a placed-but-unsettled bet can't distort the return; 'bets' counts
    every placed bet. LogLoss is reported two ways -- over just the fired-bet instances ('bet_*') and over
    every instance ('all_*')."""
    fired = [x for x in instances if x["bets_fire"]]
    settled = [x for x in fired if x["bet_outcome"] in ("win", "loss")]
    wins = sum(1 for x in settled if x["bet_outcome"] == "win")
    losses = len(settled) - wins
    wagered = sum(x["stake_dollar"] for x in settled)
    profit = sum(x["profit_dollar"] or 0.0 for x in settled)

    def ll_pair(pool):
        ll = [x["logloss"] for x in pool if x["logloss"] is not None]
        vll = [x["vlogloss"] for x in pool if x["vlogloss"] is not None]
        return (sum(ll) / len(ll)) if ll else None, (sum(vll) / len(vll)) if vll else None

    bet_ll, bet_vll = ll_pair(fired)
    all_ll, all_vll = ll_pair(instances)
    return {
        "n_instances": len(instances), "bets_placed": len(fired), "wins": wins, "losses": losses,
        "wagered": wagered, "profit": profit,
        "return_pct": (profit / wagered) if wagered else None,
        "bet_model_logloss": bet_ll, "bet_market_logloss": bet_vll,
        "all_model_logloss": all_ll, "all_market_logloss": all_vll,
        "model_logloss": all_ll, "market_logloss": all_vll,
    }


def pick_result(pair, source):
    """Straight-up pick check for one game from one source ('model_pct' or 'mlpct'): the pick is the side
    with the higher win probability (ties go to home). Returns (True, team) if that side won, (False, team)
    if it did not (a draw counts as not won), or None when the pick can't be judged (a side lacks a
    probability from this source, or the score isn't in yet)."""
    a, h = pair["away"], pair["home"]
    if a["win"] is None or h["win"] is None:
        return None
    if a[source] is None or h[source] is None:
        return None
    picked = h if h[source] >= a[source] else a
    return bool(picked["win"]), picked["team"]


def pick_accuracy(pairs):
    """Picks correct, Model vs Market, over completed games. A 'pick' is the side with the higher win
    probability (ties go to the home side); it is correct only if that side won, so a draw counts as
    incorrect for both. Returns (model_correct, model_n, market_correct, market_n); a game only counts
    toward a source if both sides have a probability from it."""
    mc = me = kc = ke = 0
    for p in pairs:
        m = pick_result(p, "model_pct")
        if m is not None:
            me += 1
            mc += m[0]
        k = pick_result(p, "mlpct")
        if k is not None:
            ke += 1
            kc += k[0]
    return mc, me, kc, ke


# --------------------------- rendering ---------------------------

STYLE = """
:root{--ice:#eef3f8;--sheet:#fff;--ink:#16233b;--muted:#66758c;--faint:#8591a3;--rule:#e3e9f1;--navy:#1b2a49;
--navy-ink:#d6e0f2;--blue:#2f6fd0;--tint:#f4f7fb;--bet:#eaf7ef;--line-soft:#cdd7e6}
*{box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
max-width:1200px;margin:0 auto;padding:0 16px 40px;background:var(--ice);color:var(--ink);
font-variant-numeric:tabular-nums;-webkit-text-size-adjust:100%}
.top{display:flex;align-items:baseline;gap:6px 14px;flex-wrap:wrap;padding:18px 0 8px}
.top h1{font-size:22px;margin:0;font-weight:700;letter-spacing:-.01em;color:var(--navy)}
.stamp{font-size:13px;color:var(--muted)}
.tabbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px;position:sticky;top:0;z-index:5;
background:var(--ice);padding:8px 0 10px}
.tabs{display:flex;gap:4px;overflow-x:auto;max-width:100%;scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tab{appearance:none;border:0;background:transparent;font:inherit;font-size:14px;font-weight:600;color:var(--muted);
padding:8px 14px;border-radius:999px;cursor:pointer;white-space:nowrap}
.tab:hover{color:var(--navy);background:#dfe8f3}
.tab[aria-selected=true]{background:var(--navy);color:#fff}
.tab .sub{font-weight:500;opacity:.8;margin-left:5px;font-size:12px}
.tab:focus-visible,.season-pick select:focus-visible,.nested summary:focus-visible,.block>summary:focus-visible
{outline:2px solid var(--blue);outline-offset:2px}
.season-pick{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);white-space:nowrap}
.season-pick[hidden]{display:none}
.season-pick select{font:inherit;font-size:14px;font-weight:600;color:var(--navy);background:#fff;
border:1px solid #cfd9e8;border-radius:8px;padding:6px 10px}
.js .panel{display:none}
.js .panel.active{display:block}
h2{font-size:16px;font-weight:650;margin:22px 0 10px;color:var(--ink)}
.panel>h2:first-child,.season-content>h2:first-child{margin-top:6px}
.meta{color:var(--muted);font-size:13px;margin:0 0 10px}
.tag{color:var(--muted);font-size:11px}
.ml{color:var(--faint);font-size:11px;font-style:italic;font-weight:400}
.rung{display:flex;justify-content:space-between;gap:10px;min-width:92px;font-size:12.5px;white-space:nowrap}
.scroll-wrap{overflow-x:auto;margin-bottom:12px;background:var(--sheet);border-radius:10px;
box-shadow:0 1px 2px rgba(22,35,59,.06),0 4px 14px rgba(22,35,59,.05)}
table{width:100%;border-collapse:collapse;background:var(--sheet)}
th,td{padding:10px 10px;text-align:left;font-size:14px;border-bottom:1px solid var(--rule)}
th{background:var(--navy);color:var(--navy-ink);font-size:12.5px;font-weight:600;white-space:nowrap}
tr:last-child>td{border-bottom:0}
table.upcoming td{vertical-align:middle}
table.upcoming tr.team-top td{border-bottom:1px dashed #b9c4d6}
table.upcoming tr.game-end td{border-bottom:3px solid var(--line-soft)}
table.upcoming tr.team-top td.merged,table.upcoming tr.game-end td.merged
{border-bottom:3px solid var(--line-soft);font-weight:600}
table.upcoming td.merged,table.upcoming td.nw{white-space:nowrap}
table.upcoming tr.done td:not(.merged){background:var(--tint)}
table.upcoming tr.bet td:not(.merged){background:var(--bet)}
.row-grid{display:grid;gap:4px 10px;align-items:center;padding:10px 14px;font-size:13px}
.row-grid>div{white-space:nowrap}
.group-head,.col-head{background:var(--navy);color:var(--navy-ink);font-weight:600;font-size:11.5px}
.group-head{padding-bottom:0}
.col-head{padding-top:4px}
.group-label{text-align:center;border-bottom:1px solid rgba(214,224,242,.35);padding-bottom:3px}
.block{background:var(--sheet);border-top:1px solid var(--rule)}
.block:first-of-type{border-top:none}
.block>.row-grid+.row-grid{border-top:1px solid var(--rule)}
.block>summary{cursor:pointer;list-style:none;position:relative}
.block>summary::-webkit-details-marker{display:none}
.block>summary::before{content:'';position:absolute;left:5px;top:50%;margin-top:-4px;border-style:solid;
border-width:4px 0 4px 6px;border-color:transparent transparent transparent var(--faint)}
.block[open]>summary::before{margin-top:-2px;border-width:6px 4px 0 4px;border-color:var(--faint) transparent transparent transparent}
.block>summary .row-grid>div:first-child{padding-left:8px}
.block:hover>summary{background:#f8fafd}
.block-title{font-weight:700}
.nested{margin:0 14px 12px;border:1px solid var(--rule);border-radius:8px;overflow:hidden}
.nested summary{padding:9px 12px;cursor:pointer;list-style:none;font-size:13px;font-weight:600;color:var(--ink);
background:var(--tint)}
.nested summary::-webkit-details-marker{display:none}
.nested summary::before{content:'';display:inline-block;vertical-align:middle;margin:-2px 8px 0 0;border-style:solid;
border-width:4px 0 4px 6px;border-color:transparent transparent transparent var(--faint)}
.nested[open] summary::before{border-width:6px 4px 0 4px;border-color:var(--faint) transparent transparent transparent}
.nested .scroll-wrap{box-shadow:none;border-radius:0;margin:0}
table.detail{border-radius:0;margin:0;box-shadow:none}
table.detail th{background:#e9eff8;color:var(--ink)}
table.detail th,table.detail td{padding:8px 10px;white-space:nowrap}
.chart{display:block;width:100%;height:auto;background:#fff;border-radius:10px;margin-bottom:12px;
box-shadow:0 1px 2px rgba(22,35,59,.06),0 4px 14px rgba(22,35,59,.05)}
.attn{border:1px solid #e0b252;background:#fff8e6;padding:9px 14px;margin:2px 0 6px;border-radius:8px;font-size:13.5px}
.attn.red{border-color:#dc3545;background:#f8d7da}
.day-tip{position:fixed;display:none;z-index:10;background:#16233b;color:#fff;font-size:12px;line-height:1.5;
padding:8px 10px;border-radius:6px;pointer-events:none;max-width:320px;box-shadow:0 2px 10px rgba(0,0,0,.3)}
@media (max-width:480px){th,td{font-size:12.5px;padding:8px 6px}body{padding:0 10px 32px}.top h1{font-size:19px}}
"""


def logloss_delta_bg(delta, scale=0.04):
    """delta = model_logloss - market_logloss. Negative means the model beat the market (lower loss is
    better) -> green; positive means the market beat the model -> red. Intensity scales with magnitude,
    capped at `scale` -- deltas beyond that saturate rather than clip abruptly."""
    if delta is None:
        return ""
    intensity = min(abs(delta) / scale, 1.0)
    alpha = 0.10 + intensity * 0.55
    rgb = "26,127,55" if delta < 0 else "192,57,43"
    return f"background:rgba({rgb},{alpha:.2f});"


def money(v, decimals=0):
    """Signed dollar figure, whole dollars by default. Rounds first so a tiny negative never renders as '-$0'."""
    r = round(v, decimals)
    return f"{'+' if r >= 0 else '-'}${abs(r):,.{decimals}f}"


def ml_from_prob(p):
    """American moneyline implied by a win probability, rounded to a whole number."""
    if p is None or not (0.0 < p < 1.0):
        return None
    return -round(100.0 * p / (1.0 - p)) if p > 0.5 else round(100.0 * (1.0 - p) / p)


def fmt_ml(ml):
    ml = round(float(ml))
    return f"{'+' if ml > 0 else '-' if ml < 0 else ''}{abs(ml)}"


def ml_sub(ml, title):
    """Small, light, italic line printed under a probability."""
    if ml is None:
        return ""
    return f"<br><span class=\"ml\" title=\"{title}\">{fmt_ml(ml)}</span>"


def build_day_tips(bank_days, instances):
    """{date: tooltip html} for every day on the daily-result chart: that day's record, dollars, return, bank,
    LogLoss (bets placed and all games) and each bet."""
    by_date = group_by(instances, lambda x: x["date"])

    def ll_line(label, ll, vll):
        if ll is None or vll is None:
            return f"<div>{label}: -</div>"
        return f"<div>{label}: {ll:.3f} vs mkt {vll:.3f} ({ll - vll:+.3f})</div>"

    tips = {}
    for d, bank_end, result in bank_days:
        # games still awaiting a score are left out, matching what build_bank_days counts
        xs = [x for x in by_date.get(d, []) if x.get("result_known", True)]
        day = aggregate(xs)
        n_games = len({x["game_id"] for x in xs})
        color = "#7ee2a0" if result >= 0 else "#ff8a80"
        ret = f" ({day['return_pct']:+.1%} on ${day['wagered']:,.0f})" if day["return_pct"] is not None else ""
        parts = [f"<div><b>{d.strftime('%a, %b')} {d.day}</b></div>",
                 f"<div>Bets: {day['bets_placed']} ({day['wins']}-{day['losses']}) &middot; {n_games} games played</div>",
                 f"<div>Result: <span style=\"color:{color}; font-weight:600;\">{money(result)}</span>{ret}</div>",
                 f"<div>Bank after: ${bank_end:,.0f}</div>",
                 ll_line("LogLoss, bets", day["bet_model_logloss"], day["bet_market_logloss"]),
                 ll_line(f"LogLoss, all {n_games} games", day["all_model_logloss"], day["all_market_logloss"])]
        bets = sorted((x for x in xs if x["bets_fire"]), key=lambda x: (x["team"], str(x["game_id"])))
        if bets:
            parts.append("<div style=\"margin-top:4px; border-top:1px solid #555; padding-top:4px;\"></div>")
        for x in bets:
            if x["bet_outcome"] in ("win", "loss"):
                won = x["bet_outcome"] == "win"
                c = "#7ee2a0" if won else "#ff8a80"
                verdict = f"{'won' if won else 'lost'} {money(x['profit_dollar'] or 0.0)}"
            else:
                c, verdict = "#ffd479", "pending"
            parts.append(f"<div>{html_lib.escape(x['team'].upper())} ${x['stake_dollar']:,.0f} &mdash; "
                         f"<span style=\"color:{c};\">{verdict}</span></div>")
        tips[d] = "".join(parts)
    return tips


SITE_JS = """(function(){
var IDS=['matchweek','last','summary','week','team','past'],SEASON_TABS={summary:1,week:1,team:1};
var tabs=[].slice.call(document.querySelectorAll('.tab')),panels={},pick=document.getElementById('season-pick'),
sel=document.getElementById('season-select'),tip=document.getElementById('day-tip');
IDS.forEach(function(id){panels[id]=document.getElementById('panel-'+id);});
function hideTip(){tip.style.display='none';[].forEach.call(document.querySelectorAll('.day-hl'),
function(h){h.setAttribute('visibility','hidden');});}
function show(id,write){
if(!panels[id])id='matchweek';hideTip();
tabs.forEach(function(t){var on=t.getAttribute('data-tab')===id;t.setAttribute('aria-selected',on?'true':'false');
t.tabIndex=on?0:-1;});
IDS.forEach(function(k){panels[k].classList.toggle('active',k===id);});
if(pick)pick.hidden=!SEASON_TABS[id];
if(write&&history.replaceState)history.replaceState(null,'','#'+id);}
tabs.forEach(function(t,i){
t.addEventListener('click',function(){show(t.getAttribute('data-tab'),true);});
t.addEventListener('keydown',function(e){var d=e.key==='ArrowRight'?1:(e.key==='ArrowLeft'?-1:0);if(!d)return;
var n=tabs[(i+d+tabs.length)%tabs.length];n.focus();show(n.getAttribute('data-tab'),true);e.preventDefault();});});
window.addEventListener('hashchange',function(){show(location.hash.slice(1),false);});
show(location.hash.slice(1),false);
if(sel){
var holders={},cache={};
['summary','week','team'].forEach(function(k){holders[k]=document.querySelector('.season-content[data-part="'+k+'"]');});
cache[sel.getAttribute('data-default')]={summary:holders.summary.innerHTML,week:holders.week.innerHTML,
team:holders.team.innerHTML};
var apply=function(p){hideTip();for(var k in holders)holders[k].innerHTML=p[k];};
var msg=function(t){for(var k in holders)holders[k].innerHTML='<p class="meta">'+t+'</p>';};
var load=function(){
var s=sel.value;if(cache[s]){apply(cache[s]);return;}
msg('Loading season...');
fetch(new URL('seasons/'+s+'.json',document.baseURI)).then(function(r){if(!r.ok)throw 0;return r.json();})
.then(function(p){cache[s]=p;if(sel.value===s)apply(p);})
.catch(function(){if(sel.value===s)msg('Could not load that season. Reload the page and try again.');});};
sel.addEventListener('change',load);
if(sel.value!==sel.getAttribute('data-default'))load();}
var pts=new WeakMap();
function info(svg){var d=pts.get(svg);if(!d){try{d={p:JSON.parse(svg.getAttribute('data-points')),
r:parseFloat(svg.getAttribute('data-radius'))||6};}catch(e){d={p:[],r:6};}pts.set(svg,d);}return d;}
function isHit(el){return el&&el.classList&&el.classList.contains('day-hit');}
function showTip(ev){
if(!isHit(ev.target))return;
var svg=ev.target.ownerSVGElement,d=info(svg),m=svg.getScreenCTM();if(!m)return;
var pt=svg.createSVGPoint();pt.x=ev.clientX;pt.y=ev.clientY;
var x=pt.matrixTransform(m.inverse()).x,best=null,bd=1e9;
for(var i=0;i<d.p.length;i++){var dd=Math.abs(d.p[i].x-x);if(dd<bd){bd=dd;best=d.p[i];}}
if(!best||bd>d.r){hideTip();return;}
tip.innerHTML=best.html;tip.style.display='block';
var hl=svg.querySelector('.day-hl');
if(hl){hl.setAttribute('x',best.x-parseFloat(hl.getAttribute('width'))/2);hl.setAttribute('visibility','visible');}
var pad=14,w=tip.offsetWidth,h=tip.offsetHeight,tx=ev.clientX+pad,ty=ev.clientY+pad;
if(tx+w>window.innerWidth-4)tx=ev.clientX-w-pad;
if(ty+h>window.innerHeight-4)ty=ev.clientY-h-pad;
tip.style.left=Math.max(4,tx)+'px';tip.style.top=Math.max(4,ty)+'px';}
document.addEventListener('pointermove',showTip);
document.addEventListener('pointerdown',function(ev){if(isHit(ev.target))showTip(ev);else hideTip();});
document.addEventListener('pointerout',function(ev){if(ev.pointerType==='mouse'&&isHit(ev.target))hideTip();});
})();"""


def _nice_axis(lo, hi, min_span, n_ticks=5):
    """Expand [lo, hi] to at least min_span, then snap to round tick values (1/2/5 x 10^k steps).
    Returns (axis_lo, axis_hi, ticks, step)."""
    if hi - lo < min_span:
        mid = (hi + lo) / 2
        lo, hi = mid - min_span / 2, mid + min_span / 2
    raw = (hi - lo) / (n_ticks - 1)
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)
    a_lo = math.floor(lo / step + 1e-9) * step
    a_hi = math.ceil(hi / step - 1e-9) * step
    ticks, t = [], a_lo
    while t <= a_hi + step * 1e-6:
        ticks.append(round(t, 10))
        t += step
    return a_lo, a_hi, ticks, step


def render_wallet_chart_svg(bank_days, ll_delta_series, start_bank, season_start, season_end, width=760,
                            day_tips=None):
    """Self-contained inline SVG (no chart library / CDN, so the page stays static on GitHub Pages).

    Two stacked panels sharing one x axis that spans the FULL season (first to last fixture); lines and
    bars stop at the last completed match day.
      Top panel    -- in-year wallet $ (left axis, green; starts at the season's starting bankroll) and
                      cumulative average LogLoss delta (right axis, purple, fixed at LL_DELTA_AXIS so early-season
                      swings don't stretch it; values outside are clipped at the panel edge). The dashed purple
                      line is the LL-delta zero line: below it the model has beaten the market, above it the market has
                      beaten the model.
      Bottom panel -- each day's total settled $ result (green up / red down).
    bank_days: [(date, bank_at_end_of_day, result_dollars)]; ll_delta_series: [(date, cumulative avg delta)].
    day_tips: optional {date: tooltip html} (see build_day_tips); SITE_JS shows it on hover / tap of a daily bar,
    reading the data-points / data-radius attributes written onto the <svg>."""
    if not bank_days or season_start is None:
        return "<p class=\"meta\">No completed matches yet this season.</p>"

    left, right = 64, 64
    plot_w = width - left - right
    p1_top, p1_h = 34, 210
    p2_top, p2_h = p1_top + p1_h + 34, 84
    x_label_y = p2_top + p2_h + 20
    height = x_label_y + 10
    dmin = season_start
    dmax = max(season_end or bank_days[-1][0], bank_days[-1][0])
    dspan = max(1, (dmax - dmin).days)

    def x_of(dt):
        return left + (dt - dmin).days / dspan * plot_w

    def y_mapper(top, h, lo, hi):
        return lambda v: top + (1 - (v - lo) / (hi - lo)) * h

    GRID, AXIS = "#ececec", "#b5b5b5"
    svg = [f'<svg class="chart" viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
           f'font-family="-apple-system, sans-serif">']

    # ---- x ticks: weekly from the first fixture, shared by both panels; a full EPL season is ~40 weeks, so
    # label every few weeks to keep the labels from running together ----
    n_weeks = dspan // 7
    label_every = max(1, math.ceil(n_weeks / 13))
    week_dates = [dmin + timedelta(days=7 * k) for k in range(n_weeks + 1)]
    for top, h in ((p1_top, p1_h), (p2_top, p2_h)):
        for dt in week_dates:
            svg.append(f'<line x1="{x_of(dt):.1f}" x2="{x_of(dt):.1f}" y1="{top}" y2="{top + h}" '
                       f'stroke="{GRID}" stroke-width="1" />')
        svg.append(f'<line x1="{left}" x2="{left + plot_w}" y1="{top + h}" y2="{top + h}" stroke="{AXIS}" />')
        for dt in week_dates:
            svg.append(f'<line x1="{x_of(dt):.1f}" x2="{x_of(dt):.1f}" y1="{top + h}" y2="{top + h + 4}" '
                       f'stroke="{AXIS}" />')
    for k, dt in enumerate(week_dates):
        if k % label_every == 0:
            svg.append(f'<text x="{x_of(dt):.1f}" y="{x_label_y}" font-size="9" fill="#888" '
                       f'text-anchor="middle">{dt.month}/{dt.day}</text>')

    # ---- top panel: wallet (left) ----
    wallet_vals = [start_bank] + [b for _, b, _ in bank_days]
    w_lo, w_hi, w_ticks, _ = _nice_axis(min(wallet_vals), max(wallet_vals), min_span=start_bank * 0.10)
    y_w = y_mapper(p1_top, p1_h, w_lo, w_hi)
    svg.append(f'<line x1="{left}" x2="{left}" y1="{p1_top}" y2="{p1_top + p1_h}" stroke="{AXIS}" />')
    for v in w_ticks:
        y = y_w(v)
        svg.append(f'<line x1="{left}" x2="{left + plot_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}" />')
        svg.append(f'<line x1="{left - 4}" x2="{left}" y1="{y:.1f}" y2="{y:.1f}" stroke="#1a7f37" />')
        svg.append(f'<text x="{left - 8}" y="{y:.1f}" font-size="10" fill="#1a7f37" text-anchor="end" '
                   f'dominant-baseline="middle">${v:,.0f}</text>')

    # ---- top panel: LL delta (right) ----
    # Fixed range (LL_DELTA_AXIS), not autoscaled: early-season variance would otherwise stretch the axis well
    # beyond what matters over a full season. Anything outside the range is clipped at the panel edge below.
    d_lo, d_hi = LL_DELTA_AXIS
    d_step = 0.01
    d_ticks = [round(d_lo + k * d_step, 10) for k in range(int(round((d_hi - d_lo) / d_step)) + 1)]
    y_d = y_mapper(p1_top, p1_h, d_lo, d_hi)
    decimals = 3
    svg.append(f'<line x1="{left + plot_w}" x2="{left + plot_w}" y1="{p1_top}" y2="{p1_top + p1_h}" '
               f'stroke="{AXIS}" />')
    for v in d_ticks:
        y = y_d(v)
        is_zero = abs(v) < d_step * 1e-6
        svg.append(f'<line x1="{left + plot_w}" x2="{left + plot_w + 4}" y1="{y:.1f}" y2="{y:.1f}" '
                   f'stroke="#6a3fb5" />')
        label = f"{0:.{decimals}f}" if is_zero else f"{v:+.{decimals}f}"
        weight = ' font-weight="700"' if is_zero else ""
        svg.append(f'<text x="{left + plot_w + 8}" y="{y:.1f}" font-size="10" fill="#6a3fb5"{weight} '
                   f'text-anchor="start" dominant-baseline="middle">{label}</text>')
    svg.append(f'<line x1="{left}" x2="{left + plot_w}" y1="{y_d(0):.1f}" y2="{y_d(0):.1f}" '
               f'stroke="#9d86d4" stroke-width="1.2" stroke-dasharray="5,4" />')

    # lines stop at the last completed match day
    wallet_pts = [(season_start, start_bank)] + [(d, b) for d, b, _ in bank_days]
    svg.append('<polyline points="' + " ".join(f"{x_of(d):.1f},{y_w(v):.1f}" for d, v in wallet_pts) +
               '" fill="none" stroke="#1a7f37" stroke-width="2" />')
    if ll_delta_series:
        # clipPath keeps the line inside the top panel when the cumulative delta leaves the fixed axis range
        svg.append(f'<clipPath id="ll-clip"><rect x="{left}" y="{p1_top}" width="{plot_w}" height="{p1_h}" />'
                   f'</clipPath>')
        svg.append('<polyline clip-path="url(#ll-clip)" points="' +
                   " ".join(f"{x_of(d):.1f},{y_d(v):.1f}" for d, v in ll_delta_series) +
                   '" fill="none" stroke="#6a3fb5" stroke-width="2" />')

    # ---- bottom panel: daily result bars ----
    results = [r for _, _, r in bank_days]
    b_lo, b_hi, b_ticks, _ = _nice_axis(min(results + [0.0]), max(results + [0.0]),
                                        min_span=max(start_bank * 0.02, 1.0), n_ticks=4)
    y_b = y_mapper(p2_top, p2_h, b_lo, b_hi)
    svg.append(f'<line x1="{left}" x2="{left}" y1="{p2_top}" y2="{p2_top + p2_h}" stroke="{AXIS}" />')
    for v in b_ticks:
        y = y_b(v)
        svg.append(f'<line x1="{left}" x2="{left + plot_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}" />')
        svg.append(f'<line x1="{left - 4}" x2="{left}" y1="{y:.1f}" y2="{y:.1f}" stroke="#555" />')
        svg.append(f'<text x="{left - 8}" y="{y:.1f}" font-size="10" fill="#555" text-anchor="end" '
                   f'dominant-baseline="middle">{"$0" if abs(v) < 1e-9 else money(v, 0)}</text>')
    svg.append(f'<line x1="{left}" x2="{left + plot_w}" y1="{y_b(0):.1f}" y2="{y_b(0):.1f}" stroke="#888" />')
    bar_w = max(3.0, min(14.0, plot_w / dspan * 0.7))
    hover_points = []
    for d, _, r in bank_days:
        if abs(r) < 0.5:
            continue
        y0, y1 = y_b(0), y_b(r)
        svg.append(f'<rect x="{x_of(d) - bar_w / 2:.1f}" y="{min(y0, y1):.1f}" width="{bar_w:.1f}" '
                   f'height="{max(abs(y1 - y0), 1):.1f}" fill="{"#1a7f37" if r >= 0 else "#c0392b"}" />')
        if day_tips and d in day_tips:
            hover_points.append({"x": round(x_of(d), 1), "html": day_tips[d]})
    svg.append(f'<text x="{left + 6}" y="{p2_top - 8}" font-size="11" fill="#444">Daily result ($)</text>')
    if hover_points:
        # Highlight band (moved by SITE_JS) and a transparent overlay over the whole bottom panel, so a bar a few
        # pixels wide is easy to hit: the script picks the nearest bar within data-radius.
        svg.append(f'<rect class="day-hl" x="0" y="{p2_top}" width="{bar_w + 6:.1f}" height="{p2_h}" fill="#333" '
                   f'fill-opacity="0.08" visibility="hidden" pointer-events="none" />')
        svg.append(f'<rect class="day-hit" x="{left}" y="{p2_top}" width="{plot_w}" height="{p2_h}" '
                   f'fill="transparent" style="touch-action:pan-y; cursor:crosshair;" />')
        radius = max(5.0, plot_w / dspan * 1.2)
        data = html_lib.escape(json.dumps(hover_points), quote=True)
        svg[0] = svg[0].replace("<svg ", f'<svg data-points="{data}" data-radius="{radius:.1f}" ', 1)

    # ---- legend ----
    svg.append(
        '<g font-size="11">'
        f'<rect x="{left}" y="10" width="10" height="10" fill="#1a7f37" />'
        f'<text x="{left + 14}" y="19" fill="#444">Wallet ($, left)</text>'
        f'<rect x="{left + 130}" y="10" width="10" height="10" fill="#6a3fb5" />'
        f'<text x="{left + 144}" y="19" fill="#444">Cumulative avg LL &#916; (right)</text>'
        f'<line x1="{left + 330}" x2="{left + 354}" y1="15" y2="15" stroke="#9d86d4" stroke-width="1.5" '
        f'stroke-dasharray="5,4" />'
        f'<text x="{left + 360}" y="19" fill="#444">LL &#916; = 0 (below = model beats market)</text>'
        '</g>'
    )
    svg.append("</svg>")
    return "".join(svg)


BET_BADGE = {"bet": "BET", "pass": "pass", "too_early": "too early",
             "awaiting_closing": "awaiting lineup odds",
             "outside_prob_band": "outside betting band",
             "no_odds": "no odds yet"}
BET_BADGE_COLOR = {"bet": "#1a7f37", "pass": "#666", "too_early": "#999",
                   "awaiting_closing": "#b8860b",
                   "outside_prob_band": "#999",
                   "no_odds": "#999"}


def lineup_check_cell(msg):
    """Empty message means 11 starters posted and every starter and bench player has a usable rating; otherwise
    show what's wrong."""
    if not msg:
        return "<td style=\"color:#1a7f37;\">11/11</td>"
    if msg == "No lineup posted yet":
        return "<td class=\"tag\">no lineup yet</td>"
    return f"<td style=\"color:#c0392b; font-weight:600;\">{msg}</td>"


def started_cells(ev):
    """Bet? through Delta for a game that has kicked off: what was recorded before kickoff, plus the result."""
    mpct = float(ev["model_prob"]) if ev["model_prob"] is not None else None
    ipct = float(ev["implied_prob"]) if ev["implied_prob"] is not None else None
    if ev["stake"] > 0:
        result, color = {"win": ("won", "#1a7f37"), "loss": ("lost", "#c0392b")}.get(ev["outcome"],
                                                                                    ("pending", "#b8860b"))
        badge = f"<span style=\"color:{color}; font-weight:600;\">BET &mdash; {result}</span>"
        stake = f"${ev['stake']:,.0f}"
    else:
        badge, stake = "<span class=\"tag\">no bet</span>", "-"
    model = f"{mpct:.1%}{ml_sub(ml_from_prob(mpct), 'Model-implied moneyline')}" if mpct is not None else "-"
    market = f"{ipct:.1%}{ml_sub(ev['ml'], 'Actual moneyline')}" if ipct is not None else "-"
    if mpct is None or ipct is None:
        delta = "<td>-</td>"
    else:
        color = "#1a7f37" if mpct > ipct else ("#c0392b" if mpct < ipct else "#666")
        delta = f"<td style=\"color:{color}; font-weight:600;\">{mpct - ipct:+.1%}</td>"
    return f"<td>{badge}</td><td>{stake}</td><td>{model}</td><td class=\"nw\">{market}</td>{delta}"


def render_next_matchweek(upcoming):
    """upcoming: [{match_date, kickoff, home_code, away_code, home: evaluation, away: evaluation}], in kickoff
    order. Two rows per game, home row first. A dashed rule separates the two teams in a game (first row =
    team-top); a thick rule closes out the game (second row = game-end).

    Date, Kickoff (ET) and Matchup are merged cells (rowspan) so they are not repeated: Matchup and Kickoff span
    the game's two rows, Date spans every row of every game on that (Eastern) date. The merged cells carry
    their own thick bottom border (class "merged") because a rowspan cell does not inherit the row's rule.
    Kickoff times are stored in UTC and shown in Eastern time."""
    if not upcoming:
        return "<p class=\"meta\">No upcoming matches.</p>"
    # Eastern date + time per game, and how many games share each (consecutive) Eastern date.
    et = [eastern_kickoff(g["match_date"], g.get("kickoff")) for g in upcoming]
    games_on_date = {}
    for et_date, _ in et:
        games_on_date[et_date] = games_on_date.get(et_date, 0) + 1
    html = ""
    prev_date = None
    note = ""
    if any(g[side].get("rungs") for g in upcoming for side in ("home", "away")):
        note = ("<p class=\"meta\">A <b>bold</b> team has model % above market %. Once the lineup-release line is in, "
                "$ Amount shows the stake one price step worse, at the scraped line (bold), and one step better; "
                "steps are the DraftKings lines scraped so far. Only a bet at the scraped line is recorded.</p>")
    for g, (et_date, et_time) in zip(upcoming, et):
        matchup = f"{g['away_code'].upper()} @ {g['home_code'].upper()}"
        for is_home in (True, False):
            ev = g["home"] if is_home else g["away"]
            team = g["home_code"] if is_home else g["away_code"]
            has_bet = ev["status"] == "bet" or (ev["status"] == "started" and ev["stake"] > 0)
            row_cls = (("team-top" if is_home else "game-end") + (" done" if ev["status"] == "started" else "")
                       + (" bet" if has_bet else ""))
            merged = ""
            if is_home:
                if et_date != prev_date:
                    merged += (f"<td class=\"merged\" rowspan=\"{2 * games_on_date[et_date]}\">{et_date}</td>")
                merged += (f"<td class=\"merged\" rowspan=\"2\">{et_time}</td>"
                           f"<td class=\"merged\" rowspan=\"2\">{matchup}"
                           + (f"<br><span class=\"tag\">{g['score']}</span>" if g.get("score") else "") + "</td>")
                prev_date = et_date  # later games on this date add no date cell
            likes = (ev.get("model_prob") is not None and ev.get("implied_prob") is not None
                     and ev["model_prob"] > ev["implied_prob"])  # bold: model % above market %
            team_html = f"<b>{team.upper()}</b>" if likes else team.upper()
            head =(f"<tr class=\"{row_cls}\">{merged}"
                    f"<td class=\"nw\">{team_html} {'(H)' if is_home else '(A)'}</td>")
            lineup_td = lineup_check_cell(ev.get("lineup_check"))
            status = ev["status"]
            if status == "no_prediction":
                html += (head + "<td colspan=\"5\" class=\"tag\">no lineup yet -- no signal</td>"
                         + lineup_td + "</tr>")
                continue
            if status == "started":
                html += head + started_cells(ev) + lineup_td + "</tr>"
                continue
            mpct = float(ev["model_prob"])
            ipct = float(ev["implied_prob"]) if ev.get("implied_prob") is not None else None
            if ipct is not None:
                market_str = f"{ipct:.1%}"
                if ev.get("line_type"):
                    market_str += f" <span class=\"tag\">({ev['line_type']})</span>"
                market_str += ml_sub(ev.get("ml"), "Actual moneyline")
                delta = mpct - ipct
                delta_color = "#1a7f37" if delta > 0 else ("#c0392b" if delta < 0 else "#666")
                delta_cell = f"<td style=\"color:{delta_color}; font-weight:600;\">{delta:+.1%}</td>"
            else:
                market_str = "-"
                delta_cell = "<td>-</td>"
            stake_str = f"${ev['stake']:,.0f}" if status == "bet" else "-"
            badge_text, badge_color = BET_BADGE[status], BET_BADGE_COLOR[status]
            rungs = ev.get("rungs")
            if rungs:
                stake_str = price_ladder_html(rungs, ev.get("floor"))
                if status == "pass" and bet_to_make(rungs):
                    badge_text, badge_color = "better price only", "#b8860b"
            html += (
                head
                + f"<td><span style=\"color:{badge_color}; font-weight:600;\">{badge_text}</span></td>"
                + f"<td>{stake_str}</td>"
                + f"<td>{mpct:.1%}{ml_sub(ml_from_prob(mpct), 'Model-implied moneyline')}</td>"
                + f"<td class=\"nw\">{market_str}</td>"
                + delta_cell
                + lineup_td
                + "</tr>"
            )
    return note + (
        "<div class=\"scroll-wrap\"><table class=\"upcoming\"><tr><th>Date</th><th>Kickoff (ET)</th>"
        "<th>Matchup (Away @ Home)</th>"
        "<th>Team</th><th>Bet?</th><th>$ Amount</th><th>Model %</th><th>Market %</th><th>Delta</th>"
        "<th>Lineup check</th></tr>"
        + html + "</table></div>"
    )


def team_label(code, model_pct, mktpct, fired):
    """Bold if the model's own win% for this side beats the market's implied win% for this side
    (model_pct > mktpct) -- NOT a >50% threshold. Bold+blue if a bet actually fired on this side. Since
    each side's comparison is independent (mktpct for both sides need not sum to 1, thanks to vig), it's
    possible for both sides, one, or neither to be bold."""
    if fired:
        style = "font-weight:700; color:#1450c9;"
    elif model_pct is not None and mktpct is not None and model_pct > mktpct:
        style = "font-weight:700;"
    else:
        style = ""
    return f"<span style=\"{style}\">{code.upper()}</span>"


def pick_mark_html(result):
    """Light green check / light red x for a straight-up pick (hover shows the team picked); a dash when the
    pick can't be judged (see pick_result). These marks tie out to the 'Picks Correct' counts in the block summary."""
    if result is None:
        return "<span class=\"tag\">-</span>"
    won, team = result
    if won:
        return f"<span title=\"Picked {team.upper()}\" style=\"color:#5fb374; font-weight:700;\">&#10003;</span>"
    return f"<span title=\"Picked {team.upper()}\" style=\"color:#e57f76; font-weight:700;\">&#10007;</span>"


def game_row_html(pair):
    away, home = pair["away"], pair["home"]
    away_label = team_label(away["team"], away["model_pct"], away["mlpct"], away["bets_fire"])
    home_label = team_label(home["team"], home["model_pct"], home["mlpct"], home["bets_fire"])
    a_mpct = f"{away['model_pct']:.1%}" if away["model_pct"] is not None else "-"
    h_mpct = f"{home['model_pct']:.1%}" if home["model_pct"] is not None else "-"
    a_mktpct = f"{away['mlpct']:.1%}" if away["mlpct"] is not None else "-"
    h_mktpct = f"{home['mlpct']:.1%}" if home["mlpct"] is not None else "-"
    if away["away_goals"] is not None and away["home_goals"] is not None:
        score = f"{away['away_goals']}-{away['home_goals']}"
    elif not away.get("result_known", True):
        score = "<span class=\"tag\">awaiting result</span>"  # played, but the score is not in the database yet
    else:
        score = "-"
    wagers = []
    for side in (away, home):
        if side["bets_fire"]:
            if side["bet_outcome"] == "win":
                result_str, result_color = "WON", "#1a7f37"
            elif side["bet_outcome"] == "loss":
                result_str, result_color = "lost", "#c0392b"
            else:
                result_str, result_color = "pending", "#b8860b"  # placed but not yet settled
            wagers.append(f"{side['team'].upper()} ${side['stake_dollar']:,.0f} &mdash; "
                          f"<span style=\"color:{result_color}; font-weight:600;\">{result_str}</span>")
    wager_html = "; ".join(wagers) if wagers else "<span class=\"tag\">-</span>"
    model_result_html = pick_mark_html(pick_result(pair, "model_pct"))
    market_result_html = pick_mark_html(pick_result(pair, "mlpct"))
    return (
        "<tr>"
        f"<td>{pair['date']}</td>"
        f"<td>{away_label} @ {home_label}</td>"
        f"<td>{a_mpct} / {h_mpct}</td>"
        f"<td>{a_mktpct} / {h_mktpct}</td>"
        f"<td>{score}</td>"
        f"<td>{wager_html}</td>"
        f"<td>{model_result_html}</td>"
        f"<td>{market_result_html}</td>"
        "</tr>"
    )


def games_table_html(pairs):
    if not pairs:
        return "<p class=\"meta\">None.</p>"
    rows = "".join(game_row_html(p) for p in pairs)
    return (
        "<div class=\"scroll-wrap\">"
        "<table class=\"detail\"><tr><th>Date</th><th>Matchup (Away @ Home)</th>"
        "<th>Model % (A/H)</th><th>Market % (A/H)</th><th>Score (A-H)</th><th>Wager &amp; Result</th>"
        "<th>Model Result</th><th>Market Result</th></tr>"
        f"{rows}</table></div>"
    )


def grid_spec(wallet=False, banks=False):
    """grid-template-columns (and a matching min-width) shared by every summary table on the page. Season-level
    tables add Wallet Return, and Past seasons also adds Start / End Bank."""
    cols = ["1.3fr", "0.6fr", "0.9fr", "0.9fr", "0.8fr", "0.7fr"]  # label, bets, record, wagered, profit, return
    width = 920
    if banks:
        cols += ["0.7fr", "0.7fr"]
        width += 130
    if wallet:
        cols += ["0.8fr"]
        width += 80
    cols += ["0.6fr"] * 8  # picks (2), LogLoss bets (3), LogLoss all (3)
    return f"grid-template-columns:{' '.join(cols)};min-width:{width}px;"


def group_header_row(first_label="", wallet=False, banks=False):
    """The two-tier header above a block list or season table; rows (grid_row_html) use the same grid."""
    style = grid_spec(wallet, banks)
    n_blank = 6 + (2 if banks else 0) + (1 if wallet else 0)
    return (
        f"<div class=\"row-grid group-head\" style=\"{style}\">"
        + "<div></div>" * n_blank +
        "<div class=\"group-label\" style=\"grid-column: span 2;\">Picks Correct</div>"
        "<div class=\"group-label\" style=\"grid-column: span 3;\">LogLoss &mdash; Bets Placed</div>"
        "<div class=\"group-label\" style=\"grid-column: span 3;\">LogLoss &mdash; All Games</div>"
        "</div>"
        f"<div class=\"row-grid col-head\" style=\"{style}\">"
        f"<div>{first_label}</div><div>Bets</div><div>Record</div><div>Wagered</div><div>Profit</div><div>Return</div>"
        + ("<div>Start Bank</div><div>End Bank</div>" if banks else "")
        + ("<div>Wallet Return</div>" if wallet else "") +
        "<div>Model</div><div>Market</div>"
        "<div>Model</div><div>Market</div><div>&Delta;</div>"
        "<div>Model</div><div>Market</div><div>&Delta;</div>"
        "</div>"
    )


def ll_cells(ll, vll):
    delta = (ll - vll) if (ll is not None and vll is not None) else None
    return (
        f"<div>{f'{ll:.3f}' if ll is not None else '-'}</div>"
        f"<div>{f'{vll:.3f}' if vll is not None else '-'}</div>"
        f"<div style=\"{logloss_delta_bg(delta)}\">{f'{delta:+.3f}' if delta is not None else '-'}</div>"
    )


def grid_row_html(label, s, picks=None, wallet=False, wallet_pct=None, banks=None, bold=False,
                  pct_in_record=False, title=None):
    """One summary row. s is an aggregate() result (or the same keys built from season_backtests); picks is
    pick_accuracy()'s (model_correct, model_n, market_correct, market_n) or None."""
    record = f"{s['wins']}-{s['losses']}"
    if pct_in_record and s["wins"] + s["losses"]:
        record += f" ({s['wins'] / (s['wins'] + s['losses']):.0%})"
    profit_color = "#1a7f37" if s["profit"] >= 0 else "#c0392b"
    return_str = f"{s['return_pct']:+.1%}" if s["return_pct"] is not None else "-"
    bank_cells = f"<div>${banks[0]:,.0f}</div><div>${banks[1]:,.0f}</div>" if banks else ""
    wallet_cell = ""
    if wallet:
        if wallet_pct is not None:
            wr_color = "#1a7f37" if wallet_pct >= 0 else "#c0392b"
            wallet_cell = f"<div style=\"color:{wr_color}; font-weight:600;\">{wallet_pct:+.1%}</div>"
        else:
            wallet_cell = "<div>-</div>"
    mc, me, kc, ke = picks or (0, 0, 0, 0)
    style = grid_spec(wallet, banks is not None)
    if bold:
        style += "font-weight:700; border-top:2px solid #cdd7e6;"
    tip = f" title=\"{title}\"" if title else ""
    return (
        f"<div class=\"row-grid\" style=\"{style}\"{tip}>"
        f"<div class=\"block-title\">{label}</div>"
        f"<div>{s['bets_placed']}</div><div>{record}</div>"
        f"<div>${s['wagered']:,.0f}</div>"
        f"<div style=\"color:{profit_color}; font-weight:600;\">{money(s['profit'])}</div>"
        f"<div>{return_str}</div>"
        f"{bank_cells}{wallet_cell}"
        f"<div>{f'{mc}/{me}' if me else '-'}</div><div>{f'{kc}/{ke}' if ke else '-'}</div>"
        f"{ll_cells(s['bet_model_logloss'], s['bet_market_logloss'])}"
        f"{ll_cells(s['all_model_logloss'], s['all_market_logloss'])}"
        "</div>"
    )


def season_grid_html(rows_html, banks=False):
    """A season-level table (at a glance, past seasons) in the same grid as the matchweek / team blocks."""
    return (f"<div class=\"scroll-wrap\">{group_header_row('Season', wallet=True, banks=banks)}"
            f"<div class=\"block\">{rows_html}</div></div>")


def render_group_block(label, instances, pairs, open_all=False):
    summary_row = grid_row_html(label, aggregate(instances), picks=pick_accuracy(pairs))
    bet_pairs = [p for p in pairs if p["away"]["bets_fire"] or p["home"]["bets_fire"]]
    op = " open" if open_all else ""
    return (
        f"<details class=\"block\"{op}><summary>" + summary_row + "</summary>"
        f"<details class=\"nested\"{op}><summary>Bets placed ({len(bet_pairs)})</summary>"
        f"{games_table_html(bet_pairs)}</details>"
        f"<details class=\"nested\"{op}><summary>All games ({len(pairs)})</summary>"
        f"{games_table_html(pairs)}</details>"
        "</details>"
    )


def render_nested_drilldown(groups_sorted, label_fn, all_pairs_by_game_id, open_all=False):
    """groups_sorted: list of (key, instances) already in display order. all_pairs_by_game_id maps
    game_id -> pair (see pair_by_game), used to pull each group's games without re-pairing repeatedly."""
    if not groups_sorted:
        return ""
    blocks = ""
    for key, instances in groups_sorted:
        game_ids_in_group = {x["game_id"] for x in instances}
        pairs = sorted((all_pairs_by_game_id[gid] for gid in game_ids_in_group if gid in all_pairs_by_game_id),
                       key=_pair_key)
        blocks += render_group_block(label_fn(key), instances, pairs, open_all)
    return f"<div class=\"scroll-wrap\">{group_header_row()}{blocks}</div>"


def render_attention_callout(missing_xg_count, missing_ratings_count, headcount_issues_count):
    """One box for everything that needs a manual fix. Red if any team-match has a bad starter count (an
    ESPN API/parsing problem, a different class from the 'known, needs manual entry' items); amber otherwise."""
    items = []
    if missing_xg_count > 0:
        items.append(f"{missing_xg_count} completed match{'es' if missing_xg_count != 1 else ''} "
                     f"missing xG &mdash; run <code>enter_xg.py</code>")
    if missing_ratings_count > 0:
        items.append(f"{missing_ratings_count} player{'s' if missing_ratings_count != 1 else ''} "
                     f"missing a {SEASON} rating &mdash; run <code>add_player_ratings.py</code>")
    if headcount_issues_count > 0:
        items.append(f"{headcount_issues_count} team-match{'es' if headcount_issues_count != 1 else ''} "
                     f"showing a starter count &ne; 11 &mdash; likely an ESPN parsing issue, "
                     f"check <code>poll_espn_lineups.py</code> logs")
    if not items:
        return ""
    cls = "attn red" if headcount_issues_count > 0 else "attn"
    return f"<div class=\"{cls}\"><b>Needs attention:</b><br>" + "<br>".join(items) + "</div>"


def season_display(season):
    s = str(season)
    return f"{s[:2]}-{s[2:]}"


def build_season_parts(season, instances, season_first, season_last, note=""):
    """The three season-scoped views (Season summary, By matchweek, By team) for one season, as html strings.
    Returns (parts, pairs_by_game_id). The default season's parts go straight into index.html; every other
    season's are written to docs/seasons/<season>.json and loaded by the season dropdown."""
    disp = season_display(season)
    pairs = pair_by_game(instances)
    pairs_by_game_id = {p["game_id"]: p for p in pairs}
    week_groups = sorted(group_by(instances, lambda x: x["matchweek"] or 0).items(),
                         key=lambda kv: kv[0], reverse=True)
    team_groups = sorted(group_by(instances, lambda x: x["team"]).items(), key=lambda kv: kv[0])
    start_bank = season_start_bankroll(season)
    bank_days = build_bank_days(instances, start_bank)
    wallet_pct = ((bank_days[-1][1] - start_bank) / start_bank) if bank_days else 0.0
    glance = season_grid_html(grid_row_html(disp, aggregate(instances), picks=pick_accuracy(pairs), wallet=True,
                                            wallet_pct=wallet_pct, pct_in_record=True))
    chart_svg = render_wallet_chart_svg(bank_days, cumulative_avg_ll_delta_series(instances), start_bank,
                                        season_first, season_last,
                                        day_tips=build_day_tips(bank_days, instances))
    none_yet = "<p class=\"meta\">No completed matches yet this season.</p>"
    week_html = render_nested_drilldown(week_groups, lambda k: f"Matchweek {k}", pairs_by_game_id) or none_yet
    team_html = render_nested_drilldown(team_groups, lambda k: k.upper(), pairs_by_game_id) or none_yet
    note_html = f"<p class=\"meta\">{note}</p>" if note else ""
    parts = {
        "summary": (f"<h2>{disp} at a glance</h2>{note_html}{glance}"
                    f"<h2>{disp} &mdash; wallet &amp; LogLoss over time</h2>{chart_svg}"),
        "week": f"<h2>{disp} &mdash; by matchweek</h2>{note_html}{week_html}",
        "team": f"<h2>{disp} &mdash; by team</h2>{note_html}{team_html}",
    }
    return parts, pairs_by_game_id


def past_seasons_html(season_summaries, backtest_instances):
    """Chained walk-forward results (season_backtests), one row per season plus Total. Picks Correct and
    bets-placed LogLoss come from the game rows (backtest_games) and show as a dash where there are none."""
    if not season_summaries:
        return "<p class=\"meta\">No backtest results yet.</p>"
    rows_html = ""
    tot = {"bets_placed": 0, "wins": 0, "losses": 0, "wagered": 0.0, "profit": 0.0}
    for s in season_summaries:
        xs = backtest_instances.get(s["season"], [])
        game_agg = aggregate(xs)
        row = {**{k: s[k] for k in tot}, "return_pct": s["return_pct"],
               "bet_model_logloss": game_agg["bet_model_logloss"],
               "bet_market_logloss": game_agg["bet_market_logloss"],
               "all_model_logloss": s["model_logloss"], "all_market_logloss": s["market_logloss"]}
        rows_html += grid_row_html(season_display(s["season"]), row, picks=pick_accuracy(pair_by_game(xs)),
                                   wallet=True, wallet_pct=s["profit"] / s["start_bank"],
                                   banks=(s["start_bank"], s["end_bank"]), pct_in_record=True)
        for k in tot:
            tot[k] += s[k]
    tot["return_pct"] = (tot["profit"] / tot["wagered"]) if tot["wagered"] else None

    # Total: pooled over every game when every season has game rows; otherwise LogLoss is the unweighted mean of
    # the season figures and the columns that need game rows stay blank.
    complete = all(backtest_instances.get(s["season"]) for s in season_summaries)
    pooled = [x for s in season_summaries for x in backtest_instances.get(s["season"], [])] if complete else []
    pooled_agg = aggregate(pooled)
    picks = None
    if complete:
        picks = tuple(sum(v) for v in zip(*(pick_accuracy(pair_by_game(backtest_instances[s["season"]]))
                                            for s in season_summaries)))
        tot.update({k: pooled_agg[k] for k in ("bet_model_logloss", "bet_market_logloss",
                                               "all_model_logloss", "all_market_logloss")})
        title = None
    else:
        def mean(key):
            values = [s[key] for s in season_summaries if s[key] is not None]
            return sum(values) / len(values) if values else None
        tot.update({"bet_model_logloss": None, "bet_market_logloss": None,
                    "all_model_logloss": mean("model_logloss"), "all_market_logloss": mean("market_logloss")})
        title = "LogLoss is the unweighted mean across seasons"
    first_bank, last_bank = season_summaries[0]["start_bank"], season_summaries[-1]["end_bank"]
    rows_html += grid_row_html("Total", tot, picks=picks, wallet=True,
                               wallet_pct=(last_bank - first_bank) / first_bank, banks=(first_bank, last_bank),
                               bold=True, pct_in_record=True, title=title)
    return (
        "<p class=\"meta\">Walk-forward backtest. "
        f"${CHAIN_START_BANKROLL:,.0f} invested at the start of the first season, each season's ending "
        "bank carried into the next (compounding). Wagered and Profit are on that growing bank.</p>"
        + season_grid_html(rows_html, banks=True)
    )


def render_html(upcoming, next_mw, mw_in_progress, last_mw, last_html, season_options, default_season,
                default_parts, past_html, callout_html):
    next_title = "Current matchweek" if mw_in_progress else "Next matchweek"
    next_label = f" (Matchweek {next_mw})" if next_mw is not None else ""
    last_label = f" (Matchweek {last_mw})" if last_mw is not None else ""

    tab_defs = [("matchweek", "Matchweek", f"MW {next_mw}" if next_mw is not None else ""),
                ("last", "Last matchweek", f"MW {last_mw}" if last_mw is not None else ""),
                ("summary", "Season summary", ""), ("week", "By matchweek", ""), ("team", "By team", ""),
                ("past", "Past seasons", "")]
    tabs_html = ""
    for tid, label, sub in tab_defs:
        sub_html = f"<span class=\"sub\">{sub}</span>" if sub else ""
        selected = "true" if tid == "matchweek" else "false"
        tabs_html += (f"<button class=\"tab\" role=\"tab\" data-tab=\"{tid}\" aria-selected=\"{selected}\">"
                      f"{label}{sub_html}</button>")
    options_html = "".join(
        f"<option value=\"{code}\"{' selected' if code == default_season else ''}>{season_display(code)}</option>"
        for code in season_options)
    picker_html = (
        "<label class=\"season-pick\" id=\"season-pick\" hidden>Season "
        f"<select id=\"season-select\" data-default=\"{default_season}\" autocomplete=\"off\">"
        f"{options_html}</select></label>"
        if len(season_options) > 1 else "")

    def panel(tab_id, body, active=False):
        return (f"<section class=\"panel{' active' if active else ''}\" id=\"panel-{tab_id}\" role=\"tabpanel\">"
                f"{body}</section>")

    def season_body(part):
        return f"<div class=\"season-content\" data-part=\"{part}\">{default_parts[part]}</div>"

    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>EPL Model Dashboard</title>"
        "<script>document.documentElement.className+=' js'</script>"
        f"<style>{STYLE}</style></head><body>"
        "<header class=\"top\"><h1>EPL Model Dashboard</h1>"
        f"<span class=\"stamp\">Updated {updated_stamp_et()}</span></header>"
        f"{callout_html}"
        f"<nav class=\"tabbar\"><div class=\"tabs\" role=\"tablist\">{tabs_html}</div>{picker_html}</nav>"
        + panel("matchweek", f"<h2>{next_title}{next_label}</h2>{render_next_matchweek(upcoming)}", active=True)
        + panel("last", f"<h2>Last matchweek{last_label}</h2>{last_html}")
        + panel("summary", season_body("summary"))
        + panel("week", season_body("week"))
        + panel("team", season_body("team"))
        + panel("past", f"<h2>Past seasons</h2>{past_html}")
        + "<div id=\"day-tip\" class=\"day-tip\"></div>"
        f"<script>{SITE_JS}</script>"
        "</body></html>"
    )


def write_if_changed(path, content):
    """Write only when the content differs, so unchanged past-season files never show up as a git change."""
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == content:
                return False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return True


if __name__ == "__main__":
    version, coefs = get_latest_model(engine)
    edge_threshold = version[2]
    spline_config = version[3] or {}
    if isinstance(spline_config, str):  # psycopg2 usually auto-parses jsonb, but be defensive
        spline_config = json.loads(spline_config)
    bankroll = get_current_bankroll(engine)
    print(f"Current bankroll: ${bankroll:,.2f}")
    print(f"Using model fit {version[1]}, edge threshold {edge_threshold}")

    next_mw, _, mw_in_progress = get_matchweek_context(engine, SEASON)
    print(f"{'Current' if mw_in_progress else 'Next'} matchweek: {next_mw}")

    matches = get_candidate_matches(engine, next_mw)
    print(f"Found {len(matches)} candidate matches (next matchweek, today, or a posted lineup).")

    starter_counts = get_starter_counts(engine, SEASON)
    lineup_missing_ratings = get_lineup_missing_ratings(engine, SEASON)

    ladder = get_odds_ladder(engine)

    upcoming = []
    with engine.begin() as conn:
        for m in matches:
            match_id, match_date, kickoff, matchweek, home_code, away_code, home_id, away_id = m
            if match_is_played(match_date, kickoff):
                # Already played (kickoff + PLAYED_AFTER passed) but not yet marked completed: it is listed in
                # the results blocks as "awaiting result" instead (see get_completed_match_results), not here.
                continue
            kicked_off = match_has_kicked_off(match_date, kickoff)
            odds = get_bet_odds(engine, match_id)
            home_ml, away_ml, line_type = odds if odds else (None, None, None)
            game = {"match_id": match_id, "match_date": match_date, "kickoff": kickoff, "matchweek": matchweek,
                    "home_code": home_code, "away_code": away_code}

            for team_id, team_code, ml, is_home in [
                (home_id, home_code, home_ml, True), (away_id, away_code, away_ml, False)
            ]:
                features = get_match_features(engine, match_id, team_id)
                model_prob = compute_probability(coefs, team_code, features, spline_config) if features else None
                games_played = get_games_played(engine, team_id, match_date)
                evaluation = evaluate_side(model_prob, ml, line_type, bankroll, edge_threshold, games_played)
                evaluation.update({
                    "match_date": match_date, "team_code": team_code, "is_home": is_home,
                    "ml": ml,  # display only: the moneyline shown under Market %
                    "lineup_check": lineup_check_message(starter_counts, lineup_missing_ratings, match_id, team_id),
                })
                if evaluation["status"] in ("bet", "pass") and model_prob > evaluation["implied_prob"]:
                    evaluation["rungs"] = price_rungs(model_prob, ml, line_type, bankroll, edge_threshold,
                                                      games_played, ladder)
                    if PROB_BAND_LOW <= model_prob <= PROB_BAND_HIGH:  # outside it no price is a bet
                        evaluation["floor"] = min_acceptable_moneyline(model_prob, edge_threshold)
                game["home" if is_home else "away"] = evaluation

                # Never rewrite a bet row once the game has kicked off: record_bet overwrites stake, odds_used and
                # placed_at, and the stake is sized off the CURRENT bank, so re-running after a game started (and
                # after other bets have settled) would quietly change what was staked on it.
                if evaluation["status"] in ("bet", "pass", "outside_prob_band") and not kicked_off:
                    record_bet(conn, match_id, team_id, evaluation)
            upcoming.append(game)

    # Display only: the Matchweek tab keeps games of the round that have already been played.
    upcoming = get_matchweek_tab_games(engine, upcoming, next_mw, coefs, spline_config, starter_counts,
                                       lineup_missing_ratings)
    # A round with a game already under way is "Current", even before any result is in.
    mw_in_progress = mw_in_progress or any(g.get("score") and g["matchweek"] == next_mw for g in upcoming)

    # ---- season views: the current season from real bets, past seasons from the walk-forward game rows ----
    detail_season = get_detail_season(engine)
    print(f"Detail season: {detail_season}")
    detail_instances = get_completed_match_results(engine, coefs, spline_config, detail_season)
    print(f"Found {len(detail_instances)} completed match/team instances for {detail_season}.")

    season_summaries = get_season_summaries(engine)
    print(f"Found {len(season_summaries)} backtested seasons.")
    backtest_instances = get_backtest_instances(engine, season_summaries)
    print(f"Game-level backtest rows for seasons: {sorted(backtest_instances) or 'none yet'}")

    default_parts, pairs_by_game_id = build_season_parts(detail_season, detail_instances,
                                                         *get_season_bounds(engine, detail_season))
    season_options = sorted(set(backtest_instances) | {detail_season}, reverse=True)
    past_note = (f"Walk-forward backtest, from a fresh ${STARTING_BANKROLL:,.0f}. Record and returns match the "
                 "Past seasons tab; Wagered and Profit differ because that tab compounds.")
    for season in season_options:
        if season == detail_season:
            continue
        parts, _ = build_season_parts(season, backtest_instances[season], *get_season_bounds(engine, season),
                                      note=past_note)
        changed = write_if_changed(f"{SEASONS_DIR}/{season}.json",
                                   json.dumps(parts, sort_keys=True, separators=(",", ":")))
        print(f"Season {season}: {'written' if changed else 'unchanged'}")

    _, last_mw, _ = get_matchweek_context(engine, detail_season)
    last_instances = [x for x in detail_instances if x["matchweek"] == last_mw] if last_mw is not None else []
    if last_instances:
        last_html = render_nested_drilldown([(last_mw, last_instances)], lambda k: f"Matchweek {k}",
                                            pairs_by_game_id, open_all=True)
    else:
        last_html = "<p class=\"meta\">No completed matchweeks yet.</p>"

    missing_xg_count = get_missing_xg_count(engine)
    print(f"Missing xG: {missing_xg_count} completed matches.")

    missing_ratings_count = get_missing_ratings_count(engine)
    print(f"Missing player ratings: {missing_ratings_count} players.")

    headcount_issues_count = get_headcount_issues_count(engine)
    print(f"Headcount issues: {headcount_issues_count} team-matches with starters != 11.")

    callout_html = render_attention_callout(missing_xg_count, missing_ratings_count, headcount_issues_count)

    write_if_changed(OUTPUT_PATH, render_html(upcoming, next_mw, mw_in_progress, last_mw, last_html,
                                              season_options, detail_season, default_parts,
                                              past_seasons_html(season_summaries, backtest_instances),
                                              callout_html))
    print(f"Dashboard written to {OUTPUT_PATH}")
