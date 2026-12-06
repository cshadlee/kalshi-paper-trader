# Kalshi commodities paper trader

This repo paper-trades one strategy on Kalshi with fake money and publishes the results to a dashboard.
**It never places real orders and uses no API key.** It only reads Kalshi's public market data.

**Dashboard:** `https://<your-username>.github.io/<repo-name>/`. It's live once GitHub Pages is turned on (see Setup).

## The strategy being tested

The backtest in the research report (Kalshi trade data, March to December 2026) found one pocket that stayed positive after fees:

> Rest limit **bids on the favorite side**, priced 65¢ to 96¢, of Kalshi **commodity** markets
> (oil, metals, natural gas, power, grains) that **close within 24 hours**. Cap the risk per event.

**Since 6 Dec 2026 it trades only the 15-minute markets** (oil, natural gas and metals "up in the next 15 minutes" markets).
Hourly, daily and weekly markets lost money in the first day of paper trading (hourly −17% per event), so they were stopped.
Their past results stay in `data/` and appear on the dashboard as "Stopped"; the headline numbers count 15-minute markets only.
To trade other types again, set `PAPER_KINDS` in the workflow file (for example `fifteen_min,hourly`).

The backtest made **+5.3% per event** (90% range +1.9% to +8.3%) across 195 events, and 80% of events were profitable.
That result could be luck or could fade, so this repo tests the rule on live markets before any real money goes in.

## How it works

A GitHub Actions workflow (`.github/workflows/paper-trade.yml`) runs `paper_trader.py` every 15 minutes. Each run:

1. **Checks fills.** For each virtual bid that was resting, it reads the real trades since the last run. It counts a fill when someone sold that side at our price or lower. If we joined an existing bid instead of improving it, the size already queued ahead of us has to trade first.
2. **Settles.** Markets we hold are marked won or lost once Kalshi posts the result.
3. **Re-quotes.** It places, re-prices or cancels virtual bids: 1¢ above the best bid, never crossing the ask, and only while the bid stays between 65¢ and 96¢.
   Each bid expires 45 minutes after the last run that refreshed it, as a live bot's orders would. If GitHub starts a run late, fills on stale bids aren't counted.
4. **Sizes.** At most $200 at risk per event (2% of a $10,000 paper bankroll), split evenly across the event's qualifying strikes.
5. **Saves.** It commits the results to `data/` and the dashboard data to `docs/data.json`.

The Kalshi maker fee (1.75% × contracts × price × (1 − price), rounded up per fill) is charged on every fill.

## When to decide

The dashboard's **Go-live check** turns positive only when all three of these are true:

- at least 50 events have settled,
- at least 4 weeks have passed,
- the 90% range for return per event is above zero.

If the average is below zero after 50 events, don't trade it.
Even if it passes, start small: 1–2% of bankroll per event, limit orders only.
Expect live results to be somewhat worse than paper, because real bids compete with fast bots.

## Setup (one time)

1. **Turn on GitHub Pages.** In Settings → Pages, set Source to "Deploy from a branch", choose branch `main` and folder `/docs`, and save.
2. **Check that runs appear** in the Actions tab. To start one right away, open the Actions tab, choose **paper-trade**, then **Run workflow**.

## Controls

- **Pause or stop:** in the Actions tab, choose **paper-trade**, open the **⋯** menu and choose **Disable workflow**. Enable it the same way to resume.
- **Change size:** edit `PAPER_BANKROLL` and `PAPER_EVENT_CAP` in the workflow file.
- **Change market types:** edit `PAPER_KINDS` in the workflow file (Kalshi series frequencies: `fifteen_min`, `hourly`, `daily`, `weekly`, `monthly`).
- **Re-enabling after 60 days:** GitHub can pause scheduled workflows in repos with no activity for 60 days. The trader's own commits should prevent that; if it happens, re-enable the workflow in the Actions tab.

## Run it yourself

This needs Python 3.9+ and nothing else (standard library only).

```bash
python3 paper_trader.py              # one cycle
python3 paper_trader.py dashboard    # rebuild docs/data.json only
python3 -m unittest discover tests   # tests for the fill model, quotes and fees
```

## Files

| Path | What it is |
|---|---|
| `paper_trader.py` | the engine: fills, settlement, quotes, dashboard data |
| `docs/index.html` | the dashboard page (reads `docs/data.json`) |
| `data/fills.jsonl` | every paper fill: market, side, price, contracts, fee, time |
| `data/markets.json` | details and results for markets we hold or quote |
| `data/state.json` | resting virtual bids and counters |
| `data/cycles.jsonl` | one line per run: markets seen, bids, fills, errors |
| `tests/test_fills.py` | unit tests |

Not financial advice. The backtest and this paper test can both be wrong.
