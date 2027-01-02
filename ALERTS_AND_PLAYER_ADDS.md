# Bet alerts, automatic player adds and ESPN xG

Added 2026-12-28. Times are relative to kickoff (T-50 = 50 minutes before).

## Bet alerts (Telegram)

Sent by `scripts/bet_alert.py`, the last step of the "Generate dashboard" workflow. It uses the dashboard's own
rules for probability, edge, probability band and stake.

**Price check.** Only DraftKings is scraped, so each side the model likes (model % above market %) is also priced
one step worse and one step better, using the DraftKings lines scraped so far as the steps. The dashboard shows all
three stakes; alerts list them. A side is alerted if it is a bet at the scraped line or one step better. In the
second case the message is headed "ONLY AT <price> OR BETTER". A worse price can never create a bet, so it adds no
alerts. Only a bet at the scraped line is recorded in `bets` and counted in the record and bankroll.

**Percentages.** Every moneyline in an alert is followed by its implied probability. Each bet also gives the most
to pay on Kalshi or Polymarket US, in cents per $1 contract:
- A resting limit order: the implied probability of the lowest line worth taking (no fee on EPL matches).
- Buying instantly: less, because of the taker fee (`KALSHI_FEE`, `POLYMARKET_FEE` in `bet_alert.py`, checked
  2027-01-02; Polymarket's is its lowest volume tier).

Buy "team wins" (a draw loses, as in the model), not "No" on the opponent. Cancel unfilled orders before kickoff.

| Message | When |
|---|---|
| BET | From T-50, once nothing is missing: both lineups with 11 starters, the lineup-release moneyline, and a rating for every player |
| BET (flags below) | From T-17 (the Worker triggers a run at T-15), if it looks worth betting and was not alerted. Lists what is missing or out of date |
| CHECK BY HAND | From T-17, if the model cannot price the match at all (no lineups or no moneyline) |
| STAKE CHANGED | The stake moved by at least $5 and at least 15%, or an alerted bet now needs a better price than the scraped one |
| BET CANCELLED | An alerted bet is no longer a bet |
| BET BACK ON | A cancelled bet qualifies again |
| LINE MOVED | The T-5 line is at least 1 point of implied probability from the alerted line. Says if it is now worse than the lowest line worth taking |

Limits:
- The dashboard records the bet at the lineup-release line, even if you bet at a later price.
- A change to a team sheet after the first lineup capture is not detected.
- A bet alerted off an opening line (because the lineup-release capture failed) is not recorded on the dashboard.
- GitHub can start runs late, so an alert can arrive a few minutes after the time above.

## Player characteristics

`scripts/auto_add_players.py` ("Add new player ratings" workflow) runs after each lineup capture and once a day.

| Field | How it is set |
|---|---|
| Identity | The ESPN athlete listed under that name in that club's lineup. Possible namesakes and duplicates go to you |
| Club | The club whose lineup he appeared in |
| position | ESPN: g, d, m or f (his earlier position if ESPN has none) |
| age | Age on 1 August 2026, from ESPN's date of birth. No date of birth: goes to you |
| rating_l | Last season's rating_a from the database. None for last season: his final FC 26 rating (sofifa first). No FC 26 rating: an older rating_a, or 55 |
| rating_a | His EA FC 27 base rating. No card found but age confirmed: same as rating_l (the message says so) |
| rating_p | Left blank |
| Transferred within this season | His existing 2026-27 row is copied to the new club |
| prev_season_minshare, new-to-team | Worked out by the database from last season's appearances, as before |

Cost limits:
- Under 18 on 1 August 2026: rating_a = rating_l (55 if never rated), no search.
- Transfer windows (1 Jan to 15 Feb, 10 Jun to 15 Sep): no searches. New players go on your list; run
  `add_player_ratings.py` once and the age, position and date of birth are filled in. Players held in a window
  stay yours; they are not searched later. Until you add them they are left out of the lineup averages, and
  their match alerts wait until T-17 and carry a flag.
- At most 8 searched players per run and 20 per month (`MONTHLY_SEARCH_CAP`).
- A player is searched once. A failed search is retried once, at least an hour later.

The search goes to sofifa first and uses other sites only for what it lacks. It takes the latest update of each
game, so for FC 26 the end-of-season figure, not the launch one. Pages users made ("Customized") are rejected. The
message shows where an FC 26 figure came from and its date, and says so if it may not be the final one. sofifa
pages cannot be opened directly, so the search works from what the search engine returns.

Under-18s and players held in a transfer window are not searched: look up their FC 26 rating yourself if they have
one.

ESPN sometimes lists the wrong profile for a player (seen with Juan Angulo), so the search is not told ESPN's date
of birth and has to find the age itself:
- Age found does not match ESPN's: goes to you, and none of ESPN's age, position or date of birth is used.
- A card is accepted when the search returned it from a known ratings site, its age is within a year of ESPN's, and
  its club or nationality matches.
- No card: rating_l is copied only when a page confirms his age. Otherwise he goes to you.

The under-18 rule runs before any search, so it relies on ESPN's date of birth alone.

## xG

`scripts/espn_xg.py` runs inside the "ESPN results ingest" workflow (same live switch, `ESPN_RESULTS_LIVE`). It
fills blank xG only, never changes a stored value, treats 0.00 with shots as not yet published, and retries on
every later run. `enter_xg.py` still works for anything ESPN never publishes.

## Settings (GitHub repository > Settings > Secrets and variables > Actions)

| Name | Type | Purpose |
|---|---|---|
| TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID | secret | Alerts and player summaries |
| ANTHROPIC_API_KEY | secret | Rating searches |
| ALERTS_LIVE | variable | `true` to send alerts |
| PLAYER_ADDS_LIVE | variable | `true` to search and write ratings |
| MONTHLY_SEARCH_CAP | variable, optional | Default 20 |
| RESEARCH_MODEL | variable, optional | Default claude-haiku-5-5 |

The T-15 check needs the Cloudflare Worker redeployed once: in the `worker` folder, `npx wrangler deploy`.

## Database

Two new tables, already created: `bet_alerts` (what was sent) and `player_auto_resolutions` (what was decided for
each player, with sources and token use). Definitions are in `sql/alerts_and_player_adds.sql`.
