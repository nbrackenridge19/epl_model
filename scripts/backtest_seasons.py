"""
EPL model: walk-forward backtest of every completed season.

Manually run -- NOT scheduled. Same reasoning as fit_model.py: this is
expensive (one full model fit per season, six-plus separate GLM fits)
and only needs re-running when the model formula/betting logic changes,
or when a new season completes. Run it yourself.

WHY THIS EXISTS (2026-09-04):
The dashboard's "Past Seasons" table used to read directly from the real
`bets` table -- actual historical bet records, settled using whatever
model was live at the time each bet was placed. That's a genuine
historical record, but it stops being a fair comparison the moment the
model changes: it was showing years of Excel-era results under old
formulas, which told you nothing about how the CURRENT modeling approach
would have performed. This script instead does a genuine walk-forward
backtest: for each season, refit using ONLY data available before that
season (no lookahead), predict that season with the resulting model, and
evaluate using TODAY'S betting logic (probability band, Kelly fraction,
edge threshold recomputed per training window). Season totals are stored
in season_backtests and every team-game row in backtest_games (added
2026-12-12, powers the dashboard's season dropdown). Both are written in one
transaction and generate_dashboard.py reads both.

UPDATE 2026-11-08: team effects are now OFF at every walk-forward step (USE_TEAM_EFFECTS = False below), matching
the live model (fit_model.py no longer includes C(team_code)). backtest_team_effects.py found unpenalized team
effects cost about 0.004-0.005 log loss out of sample (2.5-2.8 standard errors) and that a validated ridge penalty
shrinks them to nothing. Set USE_TEAM_EFFECTS = True to restore the old behavior described next.

FORMULA EVOLUTION RULE (the old behavior, only used when USE_TEAM_EFFECTS is True; it mirrored the original
spreadsheet -- see project history on this):
  Seasons bet using a training window that ends before 2223 (i.e. betting
  2021, 2122, 2223) used NO team-level fixed effects -- just the plain
  feature set. C(team_code) enters starting with the training window
  that runs through 2223 (used to bet 2324) and onward. This mirrors
  actual Excel model history, not a new decision made here.

TODAY'S STRUCTURAL DECISIONS (applied at EVERY walk-forward step, not
just the current live model -- see fit_model.py for the reasoning):
  - possD dropped from the regression entirely.
  - strtD enters as a natural cubic B-spline (df=6, knots recomputed
    fresh from each training window's own strtD quantiles -- never
    reuses the live model's knots, since a smaller/different training
    set has a different strtD distribution).
  - [0.3, 0.7] probability-band betting restriction applied, and the
    15% fractional Kelly stake size, same as production.
  - Bankroll resets to STARTING_BANKROLL at the start of each backtested
    season and compounds chronologically within that season (matching
    settle_bets.py's per-season reset convention) -- NOT carried between
    backtested seasons.

Known limitation: this is a "would today's methodology have worked"
check, not a claim that the coefficients found in an early, tiny
training window (e.g. 760 rows for the 1920-only window) are reliable
-- they aren't, and 2021's backtest performance should be read with that
in mind.

SETUP:
    pip install pandas numpy scipy statsmodels patsy sqlalchemy psycopg2-binary --break-system-packages

Set DATABASE_URL the same way as the other scripts.
"""

import os
import json
import math

import numpy as np
import pandas as pd
import patsy
import statsmodels.api as sm
import statsmodels.formula.api as smf
from sqlalchemy import create_engine, text

DATABASE_URL = os.environ["DATABASE_URL"]
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=280)

STARTING_BANKROLL = 2176.93
KELLY_FRACTION = 0.15
MIN_GAMES_PLAYED = 5
PROB_BAND_LOW, PROB_BAND_HIGH = 0.3, 0.7
TEAM_DUMMIES_FROM_SEASON = 2324  # first BET season whose training window gets C(team_code), when enabled
USE_TEAM_EFFECTS = False  # 2026-11-08: no team effects at any step; see backtest_team_effects.py

_TEAM_EFFECTS_NOTE = (
    f"team dummies added starting the {TEAM_DUMMIES_FROM_SEASON} training window (matching original Excel formula evolution)"
    if USE_TEAM_EFFECTS else
    "NO team effects at any step (matching the live model; walk-forward comparison 2026-11-08)"
)
NOTES = (
    "Walk-forward backtest: refit per season using only prior seasons' data, "
    f"{_TEAM_EFFECTS_NOTE}, possD dropped and strtD splined at every step per the 2026-09-03 "
    "model decision, current [0.3,0.7] probability band and 15% fractional Kelly applied "
    f"throughout. Bankroll resets to ${STARTING_BANKROLL:.2f} at the start of each backtested "
    "season, matching production convention (settle_bets.py resets per-season too)."
)


def get_completed_seasons(engine):
    with engine.connect() as conn:
        rows = conn.execute(
            text("select season from matches group by season having bool_and(status = 'completed') order by season")
        ).fetchall()
    return [r[0] for r in rows]


def load_all_seasons(engine, seasons):
    query = text("""
        select
            m.id as match_id, v.team_id, v.is_home, t.code as team_code, m.season,
            case when v.is_home then (m.home_goals > m.away_goals)
                 else (m.away_goals > m.home_goals) end as win,
            v.avgatt, v.xgfpgd, v.xgapgd, v.gkpgd, v.possd, v.strtd, v.bertd, v.stmsd, v.formcd
        from v_match_model_features v
        join matches m on m.id = v.match_id
        join teams t on t.id = v.team_id
        where m.season = :season
    """)
    frames = []
    with engine.connect() as conn:
        for season in seasons:
            print(f"  loading season {season}...", flush=True)
            frames.append(pd.read_sql(query, conn, params={"season": season}))
    df = pd.concat(frames, ignore_index=True)
    df["win"] = df["win"].astype(int)  # NOT bool -- a bool response flips the predicted
                                        # class in patsy/statsmodels formula GLM. Learned
                                        # this the hard way; do not "simplify" back to bool.
    return df.dropna()


def load_historical_odds(engine):
    with engine.connect() as conn:
        rows = conn.execute(
            text("select match_id, home_odds, away_odds from odds where source = 'migrated_data_tab'")
        ).fetchall()
    odds = pd.DataFrame(rows, columns=["match_id", "home_odds", "away_odds"])
    # The odds columns come back from Postgres as decimal.Decimal, which can't be mixed with the float model
    # probabilities (TypeError in compute_min_edge_threshold). fit_model.py avoids this because pd.read_sql converts
    # to float; do the same here.
    for col in ("home_odds", "away_odds"):
        odds[col] = pd.to_numeric(odds[col], errors="coerce").astype(float)
    return odds


def load_match_dates(engine, seasons):
    with engine.connect() as conn:
        rows = conn.execute(
            text("select id as match_id, match_date from matches where season = any(:seasons)"),
            {"seasons": seasons},
        ).fetchall()
    return pd.DataFrame(rows, columns=["match_id", "match_date"])


def moneyline_to_implied_prob(ml):
    if ml is None or pd.isna(ml):
        return None
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)


def moneyline_to_net_odds(ml):
    return ml / 100 if ml > 0 else -100 / ml


def build_formula(strtd_knots, lb, ub, team_dummies):
    f = ("win ~ avgatt + xgfpgd + xgapgd + gkpgd + "
         f"bs(strtd, knots={strtd_knots!r}, degree=3, lower_bound={lb!r}, upper_bound={ub!r}, include_intercept=False) + "
         "bertd + stmsd + formcd")
    if team_dummies:
        f += " + C(team_code)"
    return f


def spline_basis(value, cfg):
    value = min(max(value, cfg["lower_bound"]), cfg["upper_bound"])
    f = (f"bs(x, knots={cfg['knots']!r}, degree={cfg['degree']}, "
         f"lower_bound={cfg['lower_bound']!r}, upper_bound={cfg['upper_bound']!r}, include_intercept=False) - 1")
    return list(patsy.dmatrix(f, {"x": [value]})[0])


def compute_probability(coefs, team_code, row, spline_cfg, team_dummies):
    logit = coefs.get("Intercept", 0.0)
    for name in ["avgatt", "xgfpgd", "xgapgd", "gkpgd"]:
        logit += coefs.get(name, 0.0) * row[name]
    for i, bv in enumerate(spline_basis(row["strtd"], spline_cfg)):
        logit += coefs.get(f"strtd_bs{i}", 0.0) * bv
    for name in ["bertd", "stmsd", "formcd"]:
        logit += coefs.get(name, 0.0) * row[name]
    if team_dummies:
        logit += coefs.get(f"C(team_code)[T.{team_code}]", 0.0)
    return 1 / (1 + math.exp(-logit))


def fit_window(train_df, team_dummies):
    strtd_knots = train_df["strtd"].quantile([0.25, 0.5, 0.75]).tolist()
    lb, ub = float(train_df["strtd"].min()), float(train_df["strtd"].max())
    formula = build_formula(strtd_knots, lb, ub, team_dummies)
    result = smf.glm(formula=formula, data=train_df, family=sm.families.Binomial()).fit()

    rename = {}
    for i in range(6):
        old = (f"bs(strtd, knots={strtd_knots!r}, degree=3, "
               f"lower_bound={lb!r}, upper_bound={ub!r}, include_intercept=False)[{i}]")
        rename[old] = f"strtd_bs{i}"
    coefs = {rename.get(k, k): float(result.params[k]) for k in result.params.index}
    spline_cfg = {"knots": strtd_knots, "degree": 3, "lower_bound": lb, "upper_bound": ub}
    return coefs, spline_cfg, result.fittedvalues


def compute_min_edge_threshold(train_df, fitted, odds_df):
    merged = train_df.copy()
    merged["fitted_prob"] = fitted.values
    merged = merged.merge(odds_df, on="match_id", how="inner")
    merged["market_odds"] = merged.apply(lambda r: r["home_odds"] if r["is_home"] else r["away_odds"], axis=1)
    merged["implied_prob"] = merged["market_odds"].apply(moneyline_to_implied_prob)
    merged = merged.dropna(subset=["implied_prob"])
    favored = merged[merged["fitted_prob"] > merged["implied_prob"]]
    if len(favored) == 0:
        return None
    return float((favored["fitted_prob"] - favored["implied_prob"]).mean())


def backtest_season(df, odds_df, dates_df, seasons_order, bet_season):
    i = seasons_order.index(bet_season)
    train_seasons = seasons_order[:i]
    team_dummies = USE_TEAM_EFFECTS and bet_season >= TEAM_DUMMIES_FROM_SEASON

    train_df = df[df["season"].isin(train_seasons)].copy()
    bet_df = df[df["season"] == bet_season].copy()

    coefs, spline_cfg, fitted = fit_window(train_df, team_dummies)
    edge_threshold = compute_min_edge_threshold(train_df, fitted, odds_df)

    bet_df = bet_df.merge(dates_df, on="match_id", how="left")
    bet_df = bet_df.merge(odds_df[["match_id", "home_odds", "away_odds"]], on="match_id", how="left")
    bet_df["ml"] = np.where(bet_df["is_home"], bet_df["home_odds"], bet_df["away_odds"])
    bet_df["model_prob"] = bet_df.apply(
        lambda r: compute_probability(coefs, r["team_code"], r, spline_cfg, team_dummies), axis=1
    )
    bet_df["implied_prob"] = bet_df["ml"].apply(moneyline_to_implied_prob)

    bet_df = bet_df.sort_values(["match_date", "match_id"]).reset_index(drop=True)
    games_played_counter, games_played_list = {}, []
    for _, r in bet_df.iterrows():
        gp = games_played_counter.get(r["team_code"], 0)
        games_played_list.append(gp)
        games_played_counter[r["team_code"]] = gp + 1
    bet_df["games_played"] = games_played_list

    bankroll = STARTING_BANKROLL
    rows_out = []
    for _, r in bet_df.iterrows():
        model_prob, ml, implied_prob = r["model_prob"], r["ml"], r["implied_prob"]
        status, stake = None, 0.0

        if model_prob is None or pd.isna(model_prob):
            status = "no_prediction"
        elif r["games_played"] < MIN_GAMES_PLAYED:
            status = "too_early"
        elif ml is None or pd.isna(ml):
            status = "no_odds"
        elif not (PROB_BAND_LOW <= model_prob <= PROB_BAND_HIGH):
            status = "outside_prob_band"
        else:
            b = moneyline_to_net_odds(ml)
            kf = model_prob - (1 - model_prob) / b
            if edge_threshold is None or kf < edge_threshold * 2:
                status = "pass"
            else:
                status = "bet"
                stake = kf * bankroll * KELLY_FRACTION

        outcome, profit = None, 0.0
        if status == "bet":
            won = bool(r["win"])
            profit = (stake * (ml / 100) if ml > 0 else stake * (100 / -ml)) if won else -stake
            outcome = "win" if won else "loss"
            bankroll += profit

        rows_out.append({"match_id": r["match_id"], "team_id": r["team_id"], "ml": ml,
                         "status": status, "stake": stake, "profit": profit, "outcome": outcome,
                         "model_prob": model_prob, "implied_prob": implied_prob, "win": r["win"]})

    result_df = pd.DataFrame(rows_out)
    placed = result_df[result_df["status"] == "bet"]
    wins = int((placed["outcome"] == "win").sum())
    losses = int((placed["outcome"] == "loss").sum())
    wagered = float(placed["stake"].sum())
    profit = float(placed["profit"].sum())
    return_pct = (profit / wagered) if wagered else None

    evaluated = result_df[result_df["status"] != "no_prediction"].dropna(subset=["model_prob"])
    y = evaluated["win"].astype(float)
    p = evaluated["model_prob"].clip(1e-6, 1 - 1e-6)
    logloss = float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean())

    mkt = evaluated.dropna(subset=["implied_prob"])
    ym, pm = mkt["win"].astype(float), mkt["implied_prob"].clip(1e-6, 1 - 1e-6)
    market_logloss = float(-(ym * np.log(pm) + (1 - ym) * np.log(1 - pm)).mean())

    def number(v):
        return None if v is None or pd.isna(v) else float(v)

    games = [{"season": int(bet_season), "match_id": str(g["match_id"]), "team_id": str(g["team_id"]),
              "model_prob": number(g["model_prob"]), "moneyline": number(g["ml"]),
              "market_prob": number(g["implied_prob"]), "status": g["status"], "stake": float(g["stake"]),
              "outcome": g["outcome"], "profit": float(g["profit"])} for g in rows_out]

    return {"season": bet_season, "games": games, "bets": len(placed), "wins": wins, "losses": losses,
            "wagered": wagered, "profit": profit, "return_pct": return_pct,
            "logloss": logloss, "market_logloss": market_logloss,
            "n_train_observations": len(train_df), "min_edge_threshold": edge_threshold}


def print_comparison(engine, summaries):
    """Shows whether this run reproduces the totals currently stored (and shown on the dashboard)."""
    with engine.connect() as conn:
        old = {r[0]: (r[1], float(r[2])) for r in conn.execute(
            text("select season, bets, profit from season_backtests")).fetchall()}
    print("\nComparison with the totals stored before this run:")
    for s in summaries:
        prev = old.get(s["season"])
        if prev is None:
            print(f"  {s['season']}: new season")
        elif prev[0] == s["bets"] and abs(prev[1] - s["profit"]) < 0.01:
            print(f"  {s['season']}: same ({s['bets']} bets, ${s['profit']:,.2f})")
        else:
            print(f"  {s['season']}: CHANGED -- was {prev[0]} bets, ${prev[1]:,.2f}; "
                  f"now {s['bets']} bets, ${s['profit']:,.2f}")


def store_results(engine, summaries, notes):
    games = [g for s in summaries for g in s["games"]]
    with engine.begin() as conn:
        # Game rows are replaced wholesale for the seasons just run, so no stale row can linger.
        conn.execute(text("delete from backtest_games where season = any(:seasons)"),
                     {"seasons": [int(s["season"]) for s in summaries]})
        conn.execute(
            text("""
                insert into backtest_games
                    (season, match_id, team_id, model_prob, moneyline, market_prob, status, stake, outcome, profit)
                select season, match_id, team_id, model_prob, moneyline, market_prob, status, stake, outcome, profit
                from jsonb_to_recordset(cast(:games as jsonb)) as x(
                    season int, match_id uuid, team_id uuid, model_prob numeric, moneyline numeric,
                    market_prob numeric, status text, stake numeric, outcome text, profit numeric)
            """),
            {"games": json.dumps(games, allow_nan=False)},
        )
        for s in summaries:
            conn.execute(
                text("""
                    insert into season_backtests
                        (season, bets, wins, losses, wagered, profit, return_pct, logloss,
                         market_logloss, n_train_observations, min_edge_threshold, notes)
                    values
                        (:season, :bets, :wins, :losses, :wagered, :profit, :return_pct, :logloss,
                         :market_logloss, :n_train_observations, :min_edge_threshold, :notes)
                    on conflict (season) do update set
                        bets = excluded.bets, wins = excluded.wins, losses = excluded.losses,
                        wagered = excluded.wagered, profit = excluded.profit,
                        return_pct = excluded.return_pct, logloss = excluded.logloss,
                        market_logloss = excluded.market_logloss,
                        n_train_observations = excluded.n_train_observations,
                        min_edge_threshold = excluded.min_edge_threshold,
                        computed_at = now(), notes = excluded.notes
                """),
                {**{k: v for k, v in s.items() if k != "games"}, "notes": notes},
            )


if __name__ == "__main__":
    seasons = get_completed_seasons(engine)
    print(f"Completed seasons: {seasons}")
    if len(seasons) < 2:
        raise SystemExit("Need at least 2 completed seasons to backtest anything.")

    print("Loading all seasons' match features...")
    df = load_all_seasons(engine, seasons)
    print(f"  {len(df)} rows total")

    print("Loading historical odds...")
    odds_df = load_historical_odds(engine)
    print(f"  {len(odds_df)} matches with odds")

    dates_df = load_match_dates(engine, seasons)

    summaries = []
    for bet_season in seasons[1:]:  # first season has no prior data to train on
        print(f"\nBacktesting {bet_season}...")
        s = backtest_season(df, odds_df, dates_df, seasons, bet_season)
        print(f"  bets={s['bets']}, record={s['wins']}-{s['losses']}, wagered=${s['wagered']:,.2f}, "
              f"profit=${s['profit']:,.2f}, logloss={s['logloss']:.3f} vs market {s['market_logloss']:.3f}")
        summaries.append(s)

    print_comparison(engine, summaries)
    print(f"\nStoring {len(summaries)} season backtest results and their game rows...")
    store_results(engine, summaries, NOTES)
    print("Done. generate_dashboard.py will pick these up next run.")
