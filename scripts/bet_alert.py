"""
EPL model: Telegram bet alerts.

Runs as the last step of generate_dashboard.yml, so it always sees what the dashboard just saw. It uses the
dashboard's own functions for probability, edge, probability band and stake, so it cannot disagree with it.
It looks at every scheduled match kicking off within FIRST_ALERT_MIN minutes.

A side is alerted if it is a bet at the scraped line or one price step better (other books may offer it); in the
second case the message says which price it needs. Only a bet at the scraped line is recorded on the dashboard.

  bet     first alert. Sent only when nothing is missing: both lineups posted with 11 starters, the line
          captured at lineup release (or later), and no player without a rating.
  late    from LATE_ALERT_MIN minutes before kickoff, a bet that has not been alerted is sent anyway, with what
          is missing or out of date listed in the message.
  check   from LATE_ALERT_MIN, if the model cannot price the match at all (no lineup or no line).
  stake   the recommended stake changed materially after an alert.
  cancel  an alerted bet is no longer a bet (the dashboard stops showing it too).
  line    the closing line (T-5) moved at least LINE_MOVE_MIN in implied probability from the alerted line.

Nothing is sent after kickoff. Each message is claimed in bet_alerts before it is sent (unique on match, team,
sequence), so two overlapping runs cannot send it twice; a failed send releases the claim for the next run.

Environment: DATABASE_URL, DRY_RUN (default true: prints the message, sends and writes nothing),
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TEST_MESSAGE (true: send one test message and exit).
"""

import html
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

import generate_dashboard as dash
from telegram_send import send_telegram

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
FIRST_ALERT_MIN = float(os.environ.get("FIRST_ALERT_MIN") or "52")
LATE_ALERT_MIN = float(os.environ.get("LATE_ALERT_MIN") or "17")
STAKE_CHANGE_MIN = float(os.environ.get("STAKE_CHANGE_MIN") or "5")      # dollars, and
STAKE_CHANGE_PCT = float(os.environ.get("STAKE_CHANGE_PCT") or "0.15")   # share of the alerted stake
LINE_MOVE_MIN = float(os.environ.get("LINE_MOVE_MIN") or "0.01")         # implied probability
CURRENT_LINES = ("lineup_release", "closing")
# Fee on an instant (taker) buy is coefficient x price x (1 - price) per $1 contract; a resting limit order on an
# EPL match pays none. Checked 2027-01-02: Kalshi's published schedule, and Polymarket US's lowest volume tier.
KALSHI_FEE = 0.07
POLYMARKET_FEE = 0.11


# --------------------------- formatting + math (pure) ---------------------------

def fmt_ml(ml):
    ml = int(round(float(ml)))
    return f"+{ml}" if ml > 0 else str(ml)


min_acceptable_moneyline = dash.min_acceptable_moneyline


def down(prob):
    """A limit as a percentage, rounded down so that it never lets in a price that is not a bet."""
    return math.floor(prob * 1000 + 1e-9) / 10


def priced(ml, limit=False):
    """'+150 (40.0%)': a moneyline with its implied probability. limit=True rounds the percentage down."""
    p = dash.moneyline_to_implied_prob(float(ml))
    return f"{fmt_ml(ml)} ({down(p) if limit else p * 100:.1f}%)"


def max_taker_price(all_in, fee):
    """Highest contract price whose cost including the fee, p + fee * p * (1 - p), is no more than all_in."""
    return ((1 + fee) - math.sqrt((1 + fee) ** 2 - 4 * fee * all_in)) / (2 * fee)


def exchange_line(floor):
    """The limits to use on Kalshi or Polymarket for a bet that is good down to the moneyline `floor`."""
    q = dash.moneyline_to_implied_prob(float(floor))
    return (f"Kalshi/Polymarket max: {down(q):.1f}c as a resting limit order. Buying instantly: "
            f"Kalshi {down(max_taker_price(q, KALSHI_FEE)):.1f}c, "
            f"Polymarket {down(max_taker_price(q, POLYMARKET_FEE)):.1f}c")


def material_stake_change(old, new):
    diff = abs(new - old)
    return diff >= STAKE_CHANGE_MIN and diff >= STAKE_CHANGE_PCT * old


def clock_et(dt):
    e = dt.astimezone(dash.EASTERN)
    return f"{e.hour % 12 or 12}:{e.minute:02d} {'AM' if e.hour < 12 else 'PM'} ET"


def day_clock_et(dt):
    e = dt.astimezone(dash.EASTERN)
    return f"{e.month}/{e.day} {clock_et(dt)}"


def header(match, now):
    mins = int((match["kickoff"] - now).total_seconds() // 60)
    return f"kickoff {clock_et(match['kickoff'])}, in about {max(mins, 0)} min"


def price_line(rungs):
    parts = []
    for name in ("worse", "at", "better"):
        r = rungs.get(name)
        if r is not None:
            amount = f"${r['stake']:,.0f}" if r["status"] == "bet" else "no bet"
            parts.append(f"{priced(r['moneyline'])}{', scraped' if name == 'at' else ''}: {amount}")
    return "\n".join(parts)


def format_bet(kind, side, match, rungs, bankroll, edge_threshold, warnings, now, note=None):
    esc = html.escape
    where = "vs" if side["is_home"] else "at"
    title = {"bet": "BET", "back": "BET BACK ON", "late": "BET (flags below)", "stake": "STAKE CHANGED"}[kind]
    ev, act = rungs["at"], dash.bet_to_make(rungs)
    p, mkt = ev["model_prob"], ev["implied_prob"]
    floor = min_acceptable_moneyline(p, edge_threshold)
    needs_better = act is not ev
    if needs_better:
        headline = (f"{title}, ONLY AT {fmt_ml(floor)} OR BETTER ({down(dash.moneyline_to_implied_prob(floor)):.1f}% "
                    f"OR LOWER): {side['code'].upper()}")
    else:
        headline = f"{title}: {side['code'].upper()} ML {priced(ev['moneyline'])}"
    lines = [f"<b>{headline}</b>", f"{where} {side['opp'].upper()}, {header(match, now)}"]
    if needs_better:
        lines.append(f"Not a bet at the scraped line, {priced(ev['moneyline'])}: check your other books")
    if note:
        lines.append(esc(note))
    at_price = f" at {priced(act['moneyline'])}" if needs_better else ""
    lines.append(f"Stake ${act['stake']:,.0f}{at_price} ({act['stake'] / bankroll:.1%} of ${bankroll:,.0f} bank)")
    lines.append(price_line(rungs))
    lines.append(f"Model {p:.1%} vs market {mkt:.1%} ({(p - mkt) * 100:+.1f} pts)")
    if floor is not None:
        if not needs_better:
            lines.append(f"Still a bet at {fmt_ml(floor)} or better "
                         f"({down(dash.moneyline_to_implied_prob(floor)):.1f}% or lower)")
        lines.append(exchange_line(floor))
    lines += [f"<b>Check:</b> {esc(w)}" for w in warnings]
    return "\n".join(lines)


def format_cancel(side, match, ev, last_ml, now):
    where = "vs" if side["is_home"] else "at"
    p, mkt = ev["model_prob"], ev["implied_prob"]
    why = ("model probability is outside the betting band" if ev["status"] == "outside_prob_band"
           else "the edge is below the threshold, even one price step better")
    return "\n".join([
        f"<b>BET CANCELLED: {side['code'].upper()} ML {priced(last_ml)}</b>",
        f"{where} {side['opp'].upper()}, {header(match, now)}",
        f"No longer a bet: {why}. Model {p:.1%} vs market {mkt:.1%} at {priced(ev['moneyline'])}.",
    ])


def format_line(side, match, old_ml, new_ml, floor, now):
    where = "vs" if side["is_home"] else "at"
    lines = [f"<b>LINE MOVED: {side['code'].upper()} {priced(old_ml)} to {priced(new_ml)}</b>",
             f"{where} {side['opp'].upper()}, {header(match, now)}"]
    if floor is None:
        lines.append("No price qualifies at the current model probability.")
    elif float(new_ml) >= floor:
        lines.append(f"Still worth taking: the lowest line worth taking is {priced(floor, limit=True)}.")
    else:
        lines.append(f"<b>Now worse than the lowest line worth taking, {priced(floor, limit=True)}.</b>")
    if floor is not None:
        lines.append(exchange_line(floor))
    return "\n".join(lines)


def format_check(match, warnings, now):
    lines = [f"<b>CHECK BY HAND: {match['home'].upper()} vs {match['away'].upper()}</b>",
             header(match, now), "The model cannot price this match yet, so I cannot say whether it is a bet."]
    lines += [html.escape(w) for w in warnings]
    return "\n".join(lines)


# --------------------------- sending, with a claim ---------------------------

def deliver(engine, match_id, team_id, stage, message, *, odds=None, prob=None, stake=None, seq=0):
    """Claim (match, team, seq), send, record. -> True if sent (or would be sent in a dry run)."""
    if DRY_RUN:
        print(f"[DRY RUN] would send ({stage}):\n---\n{message}\n---", flush=True)
        return True
    with engine.begin() as conn:
        claimed = conn.execute(text("""
            insert into bet_alerts (match_id, team_id, seq, stage, odds_used, predicted_prob, stake)
            values (:m, :t, :seq, :stage, :odds, :prob, :stake)
            on conflict do nothing returning id"""),
            {"m": match_id, "t": team_id, "seq": seq, "stage": stage, "odds": odds, "prob": prob,
             "stake": stake}).fetchone()
    if not claimed:
        print(f"  {stage}: another run already claimed this message", flush=True)
        return False
    try:
        message_id = send_telegram(message)
    except Exception:
        with engine.begin() as conn:
            conn.execute(text("delete from bet_alerts where id = :id"), {"id": claimed[0]})
        raise
    with engine.begin() as conn:
        conn.execute(text("update bet_alerts set telegram_message_id = :mid where id = :id"),
                     {"mid": message_id, "id": claimed[0]})
    print(f"  sent {stage} (message {message_id})", flush=True)
    return True


# --------------------------- database ---------------------------

def upcoming_matches(engine, now):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            select m.id, m.match_date, m.kickoff_time, ht.id, ht.code, at.id, at.code
              from matches m
              join teams ht on ht.id = m.home_team_id
              join teams at on at.id = m.away_team_id
             where m.season = :s and m.status = 'scheduled' and m.kickoff_time is not null
               and m.match_date between :d0 and :d1"""),
            {"s": dash.SEASON, "d0": now.date(), "d1": (now + timedelta(days=1)).date()}).fetchall()
    out = []
    for mid, match_date, kickoff, home_id, home, away_id, away in rows:
        ko = dash.kickoff_utc(match_date, kickoff)
        if now < ko <= now + timedelta(minutes=FIRST_ALERT_MIN):
            out.append({"id": mid, "date": match_date, "kickoff": ko, "home_id": home_id, "home": home,
                        "away_id": away_id, "away": away})
    return sorted(out, key=lambda m: (m["kickoff"], m["home"]))


def alert_history(engine, match_id):
    """{team_id (None for match-level messages): [rows, oldest first]}"""
    with engine.connect() as conn:
        rows = conn.execute(text("""select team_id, seq, stage, odds_used, predicted_prob, stake from bet_alerts
                                     where match_id = :m order by seq"""), {"m": match_id}).fetchall()
    out = {}
    for r in rows:
        out.setdefault(r.team_id, []).append(r)
    return out


def odds_captured_at(engine, match_id, line_type):
    with engine.connect() as conn:
        row = conn.execute(text("""select captured_at from odds where match_id = :m and source = 'espn_draftkings'
                                    and line_type = :lt order by captured_at desc limit 1"""),
                           {"m": match_id, "lt": line_type}).fetchone()
    return row[0] if row else None


def closing_odds(engine, match_id):
    with engine.connect() as conn:
        return conn.execute(text("""select home_odds, away_odds from odds where match_id = :m
                                     and source = 'espn_draftkings' and line_type = 'closing'
                                     order by captured_at desc limit 1"""), {"m": match_id}).fetchone()


def lineup_warnings(match, counts, missing):
    out = []
    for team_id, code in ((match["home_id"], match["home"]), (match["away_id"], match["away"])):
        n = counts.get((match["id"], team_id))
        if n is None:
            out.append(f"{code.upper()} lineup not posted")
            continue
        if n != 11:
            out.append(f"{code.upper()} shows {n} starters (expected 11)")
        gaps = missing.get((match["id"], team_id))
        if gaps:
            names = gaps["starters"] + [f"{x} (bench)" for x in gaps["bench"]]
            out.append(f"no rating for {code.upper()} {', '.join(names)}; left out of the lineup average")
    return out


# --------------------------- the scan ---------------------------

def process_match(engine, match, ctx, now):
    """-> list of stages sent for this match."""
    counts, missing = ctx["counts"], ctx["missing"]
    mid = match["id"]
    late = match["kickoff"] - now <= timedelta(minutes=LATE_ALERT_MIN)
    odds = dash.get_bet_odds(engine, mid)
    home_ml, away_ml, line_type = odds if odds else (None, None, None)
    history = alert_history(engine, mid)
    warnings = lineup_warnings(match, counts, missing)
    lineups_complete = not warnings
    line_current = line_type in CURRENT_LINES

    line_warnings = []
    if odds and not line_current:
        stamp = odds_captured_at(engine, mid, line_type)
        when = f" from {day_clock_et(stamp)}" if stamp else ""
        line_warnings.append(f"moneyline is out of date: this is the {line_type or 'stored'} line{when}. Check the "
                             "current price. The dashboard does not record a bet off this line")

    sent, unpriced = [], 0
    for team_id, code, opp, ml, is_home in (
            (match["home_id"], match["home"], match["away"], home_ml, True),
            (match["away_id"], match["away"], match["home"], away_ml, False)):
        side = {"code": code, "opp": opp, "is_home": is_home}
        features = dash.get_match_features(engine, mid, team_id)
        prob = (dash.compute_probability(ctx["coefs"], code, features, ctx["splines"]) if features else None)
        games = dash.get_games_played(engine, team_id, match["date"])
        # An out-of-date line is priced as if current here; the message says so. The dashboard will not.
        ev = dash.evaluate_side(prob, ml, "lineup_release" if ml is not None and not line_current else line_type,
                                ctx["bankroll"], ctx["edge"], games)
        print(f"  {code}: {ev['status']}" + (f", model {ev['model_prob']:.1%}" if ev.get("model_prob") else ""),
              flush=True)
        if ev["status"] in ("no_prediction", "no_odds"):
            unpriced += 1

        rungs = (dash.price_rungs(prob, ml, ev["line_type"], ctx["bankroll"], ctx["edge"], games, ctx["ladder"])
                 if ev["status"] in ("bet", "pass") else None)
        act = dash.bet_to_make(rungs) if rungs else None
        if act is not None and act is not rungs["at"]:
            print(f"    bet only at {fmt_ml(act['moneyline'])}", flush=True)

        rows = history.get(team_id, [])
        last = rows[-1] if rows else None
        is_open = last is not None and last.stage != "cancel"
        seq = len(rows)

        def send(stage, message, **kw):
            nonlocal seq
            if deliver(engine, mid, team_id, stage, message, seq=seq, **kw):
                sent.append(stage)
                seq += 1

        if not is_open:
            ready = lineups_complete and line_current
            if act is not None and (ready or late):
                stage = "bet" if ready else "late"
                kind = "back" if last is not None else stage
                send(stage, format_bet(kind, side, match, rungs, ctx["bankroll"], ctx["edge"],
                                       warnings + line_warnings, now),
                     odds=ev["moneyline"], prob=ev["model_prob"], stake=act["stake"])
            continue

        told = [r for r in rows if r.stage in ("bet", "late", "stake")][-1]   # what you were last told to bet
        if act is None and ev["status"] in ("pass", "outside_prob_band"):
            send("cancel", format_cancel(side, match, ev, float(told.odds_used), now),
                 odds=ev["moneyline"], prob=ev["model_prob"], stake=0)
            continue
        if act is None:
            continue

        # What you were last told needed a better price if its scraped line was not itself a bet.
        told_needed_better = dash.evaluate_side(
            float(told.predicted_prob), float(told.odds_used), "lineup_release", ctx["bankroll"], ctx["edge"],
            dash.MIN_GAMES_PLAYED)["status"] != "bet"
        now_needs_better = act is not rungs["at"]
        if material_stake_change(float(told.stake), act["stake"]) or (now_needs_better and not told_needed_better):
            send("stake", format_bet("stake", side, match, rungs, ctx["bankroll"], ctx["edge"],
                                     warnings + line_warnings, now,
                                     note=f"Was ${float(told.stake):,.0f} with the scraped line at "
                                          f"{priced(told.odds_used)}"),
                 odds=ev["moneyline"], prob=ev["model_prob"], stake=act["stake"])

        closing = closing_odds(engine, mid)
        last_bet_at = max(r.seq for r in rows if r.stage in ("bet", "late"))
        already = any(r.stage == "line" and r.seq > last_bet_at for r in rows)
        if closing and not already:
            new_ml = closing[0] if is_home else closing[1]
            old_ml = float(told.odds_used)
            if new_ml is not None and abs(dash.moneyline_to_implied_prob(float(new_ml))
                                          - dash.moneyline_to_implied_prob(old_ml)) >= LINE_MOVE_MIN - 1e-9:
                floor = min_acceptable_moneyline(ev["model_prob"], ctx["edge"])
                send("line", format_line(side, match, old_ml, float(new_ml), floor, now),
                     odds=float(new_ml), prob=ev["model_prob"], stake=act["stake"])

    # Nothing to price at all, close to kickoff: say so once rather than stay silent.
    if late and unpriced == 2 and not history:
        notes = warnings + ([] if odds else ["no moneyline captured"])
        if not notes:
            notes = ["model inputs are missing for this match"]
        if deliver(engine, mid, None, "check", format_check(match, notes, now), seq=0):
            sent.append("check")
    return sent


def scan(engine, now=None):
    now = now or datetime.now(timezone.utc)
    matches = upcoming_matches(engine, now)
    print(f"bet_alert DRY_RUN={DRY_RUN}: {len(matches)} match(es) within {FIRST_ALERT_MIN:.0f} min of kickoff",
          flush=True)
    if not matches:
        return 0
    version, coefs = dash.get_latest_model(engine)
    splines = version[3] or {}
    if isinstance(splines, str):
        splines = json.loads(splines)
    ctx = {"coefs": coefs, "splines": splines, "edge": float(version[2]),
           "bankroll": dash.get_current_bankroll(engine), "ladder": dash.get_odds_ladder(engine),
           "counts": dash.get_starter_counts(engine, dash.SEASON),
           "missing": dash.get_lineup_missing_ratings(engine, dash.SEASON)}
    failures = 0
    for match in matches:
        print(f"{match['home']} vs {match['away']} ({clock_et(match['kickoff'])})", flush=True)
        try:
            process_match(engine, match, ctx, now)
        except Exception as e:  # noqa: BLE001  one match must not stop the others
            failures += 1
            print(f"  ERROR: {e}", flush=True)
    return failures


def main():
    if os.environ.get("TEST_MESSAGE", "").strip().lower() == "true":
        send_telegram(f"EPL alerts test. Sent {day_clock_et(datetime.now(timezone.utc))}. "
                      f"Live alerts are {'OFF (dry run)' if DRY_RUN else 'ON'}.")
        print("Test message sent.")
        return
    if scan(dash.engine):
        sys.exit(1)


if __name__ == "__main__":
    main()
