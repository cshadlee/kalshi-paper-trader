#!/usr/bin/env python3
"""Paper trader for the Kalshi Commodities favorite-side maker strategy.

It NEVER places real orders and needs no API key: it only reads Kalshi's public market data.

Rule being tested (from the backtest in the trading-research report):
  - Kalshi markets in the Commodities category (oil, metals, natural gas, power, grains...).
  - Markets closing within the next 24 hours.
  - Rest a limit BID on the FAVORITE side, priced 65c to 96c (1c above the best bid, never
    crossing the ask). Re-quote every run. Cancel when the market leaves the band.
  - Risk is capped per event (one underlying and date); the cap is split across its strikes.

One run of this script = one cycle:
  1. Fills. For every virtual order that was resting since the last run, read the real trade
     prints and count a fill whenever a taker SOLD our side at our price or lower. If we joined
     an existing bid instead of improving it, the size already queued ahead of us must trade first.
  2. Settlement. Markets we hold are marked won or lost once Kalshi posts the result.
  3. Quotes. Fetch open commodity markets closing within the window and place, re-price or cancel
     virtual orders.
  4. Write state under data/ and the dashboard payload docs/data.json.

Fees: the Kalshi maker fee (1.75% x C x P x (1-P), rounded up to the cent per fill) is charged on
every fill, which is conservative because not every series charges maker fees.
"""
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://api.elections.kalshi.com/trade-api/v2"
ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
DOCS = os.path.join(ROOT, "docs")

CONFIG = {
    "bankroll": float(os.environ.get("PAPER_BANKROLL", 10000)),
    "event_cap": float(os.environ.get("PAPER_EVENT_CAP", 200)),   # max $ at risk per event (2%)
    "band_lo": 0.65,
    "band_hi": 0.97,          # quote must satisfy band_lo <= q < band_hi
    "window_h": 24.0,
    "maker_fee_rate": 0.0175,
    "order_ttl_min": 45,      # a bid expires this long after the last run that refreshed it
    # Market types to trade (Kalshi series frequency). Since 2026-12-06 only 15-minute markets.
    "kinds": [k.strip() for k in os.environ.get("PAPER_KINDS", "fifteen_min").split(",") if k.strip()],
    "kinds_since": "2026-12-06",
}
# Backtest reference (Kalshi trade prints, Mar-Dec 2026, equal stake per event, maker fee charged).
BACKTEST = {"events": 195, "ret": 0.053, "lo": 0.019, "hi": 0.083, "win": 0.80,
            "by_kind": {"15-minute": {"events": 40, "ret": 0.100, "win": 0.85},
                        "Hourly": {"events": 24, "ret": -0.041, "win": 0.71},
                        "Daily": {"events": 30, "ret": 0.118, "win": 0.90},
                        "Weekly": {"events": 32, "ret": 0.055, "win": 0.88},
                        "Monthly": {"events": 17, "ret": 0.089, "win": 0.94},
                        "Annual": {"events": 7, "ret": 0.113, "win": 0.86}}}

MIN_GAP = 0.25            # seconds between API calls (about 4 per second)
_last_call = [0.0]


# ---------------------------------------------------------------- HTTP
def get(path, **params):
    params = {k: v for k, v in params.items() if v is not None}
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(10):
        wait = _last_call[0] + MIN_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "paper-trader/1.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(min(30, 1.5 * (attempt + 1)) + random.random())
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(2 + attempt)
    raise RuntimeError(f"GET failed after retries: {path}")


def paged(path, key, **params):
    out, cursor = [], None
    for _ in range(200):
        d = get(path, cursor=cursor, **params)
        out += d.get(key, [])
        cursor = d.get("cursor")
        if not cursor:
            break
    return out


# ---------------------------------------------------------------- helpers
def f(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def parse_ts(s):
    """ISO time from Kalshi -> epoch seconds (float)."""
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    if "." in s:  # trim fractional seconds to 6 digits for fromisoformat
        head, rest = s.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    return datetime.fromisoformat(s).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def maker_fee(contracts, price, rate=None):
    rate = CONFIG["maker_fee_rate"] if rate is None else rate
    raw = rate * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 6)) / 100.0


def series_of(m):
    return m.get("series_ticker") or (m.get("event_ticker") or "").split("-")[0]


def favorite_quote(m):
    """Favorite side, our bid, best bid/ask on that side and the size resting at the best bid."""
    yb, ya = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
    if yb is None or ya is None or ya <= 0 or yb <= 0 or ya <= yb:
        return None
    if (yb + ya) / 2 >= 0.5:
        side, bid, ask, bid_size = "yes", yb, ya, f(m.get("yes_bid_size_fp"), 0.0)
    else:  # a YES ask is a NO bid
        side, bid, ask, bid_size = "no", round(1 - ya, 4), round(1 - yb, 4), f(m.get("yes_ask_size_fp"), 0.0)
    q = round(min(bid + 0.01, ask - 0.01), 2)
    if not (CONFIG["band_lo"] <= q < CONFIG["band_hi"]):
        return None
    queue = bid_size if abs(q - bid) < 1e-9 else 0.0   # joined the existing best bid
    return {"side": side, "price": q, "best_bid": bid, "best_ask": ask, "queue_ahead": queue}


def apply_trades(order, trades):
    """Apply real taker prints to one virtual resting bid. Returns a list of fills.

    A taker SELLING our side shows up as taker_side == the other side. If that print's price on our
    side is below our bid, the seller would have hit us first: fill. If it is exactly our price,
    any size queued ahead of us must trade first. Fills happen at our limit price."""
    fills = []
    side, q = order["side"], order["price"]
    other = "no" if side == "yes" else "yes"
    for t in sorted(trades, key=lambda t: t["ts"]):
        if order["remaining"] <= 1e-9:
            break
        if t["taker_side"] != other:
            continue
        px = t["yes_price"] if side == "yes" else t["no_price"]
        qty = t["count"]
        if px > q + 1e-9:
            continue
        if abs(px - q) <= 1e-9 and order.get("queue_ahead", 0) > 1e-9:
            used = min(order["queue_ahead"], qty)
            order["queue_ahead"] -= used
            qty -= used
        if qty <= 1e-9:
            continue
        take = min(order["remaining"], qty)
        order["remaining"] = round(order["remaining"] - take, 6)
        fills.append({"ts": t["ts"], "trade_id": t["trade_id"], "qty": round(take, 6)})
    return fills


def norm_trade(t):
    return {"ts": parse_ts(t["created_time"]), "trade_id": t.get("trade_id"),
            "taker_side": t.get("taker_side"), "yes_price": f(t.get("yes_price_dollars")),
            "no_price": f(t.get("no_price_dollars")), "count": f(t.get("count_fp"), 0.0)}


# ---------------------------------------------------------------- state
def load_json(name, default):
    p = os.path.join(DATA, name)
    if os.path.exists(p):
        with open(p) as fh:
            return json.load(fh)
    return default


def save_json(name, obj, folder=None, compact=False):
    folder = folder or DATA
    os.makedirs(folder, exist_ok=True)
    p = os.path.join(folder, name)
    tmp = p + ".tmp"
    with open(tmp, "w") as fh:
        if compact:
            json.dump(obj, fh, separators=(",", ":"), sort_keys=True)
        else:
            json.dump(obj, fh, indent=1, sort_keys=True)
    os.replace(tmp, p)


def load_fills():
    p = os.path.join(DATA, "fills.jsonl")
    if not os.path.exists(p):
        return []
    with open(p) as fh:
        return [json.loads(l) for l in fh if l.strip()]


def append_jsonl(name, rows):
    if not rows:
        return
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, name), "a") as fh:
        for r in rows:
            fh.write(json.dumps(r, sort_keys=True) + "\n")


def commodity_series(state, now):
    cache = load_json("series.json", {})
    if cache.get("_fetched", 0) > now - 12 * 3600 and len(cache) > 1:
        return cache
    try:
        rows = get("/series", category="Commodities").get("series", [])
    except Exception as e:  # keep the old list if the refresh fails
        print("series refresh failed:", e)
        return cache
    out = {s["ticker"]: {"title": s.get("title", ""), "frequency": s.get("frequency", "")}
           for s in rows if s.get("category") == "Commodities"}
    if out:
        out["_fetched"] = now
        save_json("series.json", out)
        return out
    return cache


# ---------------------------------------------------------------- cycle
def fetch_universe(now, series):
    """Open commodity markets closing between 1 minute and window_h hours from now."""
    rows = paged("/markets", "markets", status="open", limit=1000, mve_filter="exclude",
                 min_close_ts=int(now) + 60, max_close_ts=int(now + CONFIG["window_h"] * 3600))
    return {m["ticker"]: m for m in rows if series_of(m) in series}


def run_cycle():
    t0 = time.time()
    state = load_json("state.json", {"working": {}, "counters": {}, "started_at": t0})
    markets = load_json("markets.json", {})
    fills_all = load_fills()
    seen_trade_ids = {(x["ticker"], x["trade_id"]) for x in fills_all}
    C = state.setdefault("counters", {})
    for k in ("cycles", "orders_placed", "requotes", "cancels", "fills", "errors", "trade_lookups"):
        C.setdefault(k, 0)
    working = state.setdefault("working", {})
    errors = []

    # 0. market snapshot (also tells us which markets traded since the last run)
    series = commodity_series(state, t0)
    t_snap = time.time()
    try:
        universe = fetch_universe(t_snap, series)
    except Exception as e:
        errors.append(f"universe: {e}")
        universe = None

    # 1. fills on orders that were resting since the last run
    new_fills = []
    for ticker, o in list(working.items()):
        if not o.get("expires_ts"):   # bids saved before expiry existed
            o["expires_ts"] = o["last_checked"] + CONFIG["order_ttl_min"] * 60
        stop = min(o["close_ts"], o["expires_ts"])
        snap = (universe or {}).get(ticker)
        vol_now = f(snap.get("volume_fp")) if snap else None
        if vol_now is not None and o.get("volume_seen") is not None and abs(vol_now - o["volume_seen"]) < 1e-9:
            o["last_checked"] = max(o["last_checked"], min(t_snap, stop))   # no trades since
        else:
            end = min(time.time(), stop)
            start = o["last_checked"]
            if end > start:
                try:
                    raw = paged("/markets/trades", "trades", ticker=ticker, limit=1000,
                                min_ts=int(start) - 1, max_ts=int(end) + 1)
                    C["trade_lookups"] += 1
                except Exception as e:
                    errors.append(f"trades {ticker}: {e}")
                    continue
                trades = [norm_trade(t) for t in raw]
                trades = [t for t in trades if t["ts"] and start < t["ts"] <= end
                          and (ticker, t["trade_id"]) not in seen_trade_ids]
                for fl in apply_trades(o, trades):
                    row = {"ticker": ticker, "event": o["event"], "series": o["series"], "side": o["side"],
                           "price": o["price"], "qty": fl["qty"], "fee": maker_fee(fl["qty"], o["price"]),
                           "ts": fl["ts"], "trade_id": fl["trade_id"], "placed_at": o["placed_at"]}
                    new_fills.append(row)
                    seen_trade_ids.add((ticker, fl["trade_id"]))
                o["last_checked"] = end
            if vol_now is not None:
                o["volume_seen"] = vol_now
        if stop <= time.time() or o["remaining"] <= 1e-9:   # closed, expired or fully filled
            del working[ticker]
    fills_all += new_fills
    C["fills"] += len(new_fills)
    for r in new_fills:
        meta = markets.setdefault(r["ticker"], {})
        meta.setdefault("event", r["event"])
        meta.setdefault("series", r["series"])

    # 2. settlement of markets we hold
    unsettled = sorted({r["ticker"] for r in fills_all if not markets.get(r["ticker"], {}).get("result")})
    settled_now = 0
    for i in range(0, len(unsettled), 50):
        batch = unsettled[i:i + 50]
        try:
            rows = get("/markets", tickers=",".join(batch), limit=1000).get("markets", [])
        except Exception as e:
            errors.append(f"settle batch: {e}")
            continue
        for m in rows:
            meta = markets.setdefault(m["ticker"], {})
            meta.update({"title": m.get("title", ""), "close_ts": parse_ts(m.get("close_time")),
                         "status": m.get("status"), "sub_yes": m.get("yes_sub_title", ""),
                         "sub_no": m.get("no_sub_title", "")})
            if m.get("result") in ("yes", "no") and m.get("status") in ("settled", "finalized", "determined"):
                meta["result"] = m["result"]
                meta["settled_at"] = parse_ts(m.get("settlement_ts")) or time.time()
                meta["expiration_value"] = m.get("expiration_value")
                settled_now += 1

    # 3. quotes
    qualifying = {}
    if universe is not None:
        for t, m in universe.items():
            if series.get(series_of(m), {}).get("frequency") not in CONFIG["kinds"]:
                continue   # market type not traded
            q = favorite_quote(m)
            if q:
                q.update({"event": m["event_ticker"], "series": series_of(m), "close_ts": parse_ts(m["close_time"]),
                          "title": m.get("title", ""), "volume": f(m.get("volume_fp")),
                          "sub": m.get("yes_sub_title") if q["side"] == "yes" else m.get("no_sub_title")})
                qualifying[t] = q
        filled_cost, ev_filled = {}, {}
        for r in fills_all:
            filled_cost[r["ticker"]] = filled_cost.get(r["ticker"], 0) + r["qty"] * r["price"]
            ev_filled[r["event"]] = ev_filled.get(r["event"], 0) + r["qty"] * r["price"]
        by_event = {}
        for t, q in qualifying.items():
            by_event.setdefault(q["event"], []).append(t)
        now = time.time()
        for ev, tickers in by_event.items():
            n = len(tickers)
            room = max(0.0, CONFIG["event_cap"] - ev_filled.get(ev, 0.0))
            for t in tickers:
                q = qualifying[t]
                budget = max(0.0, min(CONFIG["event_cap"] / n - filled_cost.get(t, 0.0), room / n))
                size = math.floor(budget / q["price"] + 1e-9)
                cur = working.get(t)
                if size < 1:
                    if cur:
                        del working[t]
                        C["cancels"] += 1
                    continue
                if cur and cur["side"] == q["side"] and abs(cur["price"] - q["price"]) < 1e-9:
                    cur["remaining"] = size      # resize in place and keep queue position
                    cur["expires_ts"] = now + CONFIG["order_ttl_min"] * 60
                    continue
                if cur:
                    C["requotes"] += 1
                working[t] = {"side": q["side"], "price": q["price"], "remaining": size, "size": size,
                              "queue_ahead": q["queue_ahead"], "placed_at": now, "last_checked": now,
                              "volume_seen": q["volume"], "expires_ts": now + CONFIG["order_ttl_min"] * 60, "event": ev, "series": q["series"], "close_ts": q["close_ts"]}
                C["orders_placed"] += 1
                meta = markets.setdefault(t, {})
                meta.update({"event": ev, "series": q["series"], "title": q["title"], "close_ts": q["close_ts"]})
                meta["sub_" + q["side"]] = q["sub"]
        for t in list(working):
            if t not in qualifying:
                del working[t]
                C["cancels"] += 1

    # keep metadata only for markets we hold or quote
    held = {r["ticker"] for r in fills_all}
    for t in list(markets):
        if t not in held and t not in working:
            del markets[t]

    C["cycles"] += 1
    C["errors"] += len(errors)
    state["last_run"] = time.time()
    state["config"] = CONFIG
    log = {"ts": round(t0), "secs": round(time.time() - t0, 1),
           "commodity_markets": len(universe) if universe is not None else None,
           "qualifying": len(qualifying), "events_quoted": len({q["event"] for q in qualifying.values()}),
           "working": len(working), "new_fills": len(new_fills), "settled": settled_now,
           "errors": errors[:5]}
    save_json("state.json", state)
    save_json("markets.json", markets)
    append_jsonl("fills.jsonl", new_fills)
    append_jsonl("cycles.jsonl", [log])
    build_dashboard(state, markets, fills_all, series)
    print(json.dumps(log))
    return log


# ---------------------------------------------------------------- dashboard payload
KIND = {"fifteen_min": "15-minute", "hourly": "Hourly", "daily": "Daily", "weekly": "Weekly",
        "monthly": "Monthly", "custom": "Event-driven"}


def boot_ci(vals, B=2000, seed=7):
    if len(vals) < 5:
        return None, None
    rng = random.Random(seed)
    n = len(vals)
    means = sorted(sum(rng.choice(vals) for _ in range(n)) / n for _ in range(B))
    return means[int(0.05 * B)], means[int(0.95 * B) - 1]


def build_dashboard(state, markets, fills, series):
    now = time.time()
    ev = {}
    for r in fills:
        e = ev.setdefault(r["event"], {"event": r["event"], "series": r["series"], "cost": 0.0, "fees": 0.0,
                                       "payout": 0.0, "contracts": 0.0, "fills": 0, "markets": set(),
                                       "open_markets": set(), "first_fill": r["ts"], "last_fill": r["ts"]})
        m = markets.get(r["ticker"], {})
        cost = r["qty"] * r["price"]
        e["cost"] += cost
        e["fees"] += r["fee"]
        e["contracts"] += r["qty"]
        e["fills"] += 1
        e["markets"].add(r["ticker"])
        e["first_fill"] = min(e["first_fill"], r["ts"])
        e["last_fill"] = max(e["last_fill"], r["ts"])
        e["close_ts"] = max(e.get("close_ts") or 0, m.get("close_ts") or 0)
        e.setdefault("title", m.get("title", ""))
        if m.get("result"):
            e["payout"] += r["qty"] * (1.0 if m["result"] == r["side"] else 0.0)
            e["settled_at"] = max(e.get("settled_at") or 0, m.get("settled_at") or 0)
        else:
            e["open_markets"].add(r["ticker"])
    events = []
    for e in ev.values():
        s = series.get(e["series"], {})
        settled = not e["open_markets"]
        pnl = e["payout"] - e["cost"] - e["fees"] if settled else None
        events.append({
            "event": e["event"], "series": e["series"], "name": s.get("title") or e["series"],
            "kind": KIND.get(s.get("frequency"), (s.get("frequency") or "other").replace("_", " ").title()),
            "close_ts": e.get("close_ts"), "settled_at": e.get("settled_at") if settled else None,
            "cost": round(e["cost"], 2), "fees": round(e["fees"], 2), "contracts": round(e["contracts"], 2),
            "fills": e["fills"], "markets": len(e["markets"]), "status": "settled" if settled else "open",
            "pnl": round(pnl, 2) if pnl is not None else None,
            "ret": round(pnl / e["cost"], 4) if pnl is not None and e["cost"] > 0 else None})
    events.sort(key=lambda x: (x["status"] != "open", -(x["settled_at"] or x["close_ts"] or 0)))

    active = sorted({KIND.get(k, k.replace("_", " ").title()) for k in CONFIG["kinds"]})
    bt = BACKTEST["by_kind"].get(active[0], BACKTEST) if len(active) == 1 else BACKTEST
    done_all = sorted([e for e in events if e["status"] == "settled"], key=lambda e: e["settled_at"] or 0)
    done = [e for e in done_all if e["kind"] in active]
    stopped = [e for e in done_all if e["kind"] not in active]
    rets = [e["ret"] for e in done if e["ret"] is not None]
    lo, hi = boot_ci(rets)
    pnl_total = sum(e["pnl"] for e in done)
    cost_total = sum(e["cost"] for e in done)
    openev = [e for e in events if e["status"] == "open" and e["kind"] in active]
    equity, cum, cum_cost = [], 0.0, 0.0
    for e in done:
        cum += e["pnl"]
        cum_cost += e["cost"]
        equity.append([round(e["settled_at"] or 0), round(cum, 2), round(cum_cost * bt["ret"], 2)])

    def group(key, rows_in):
        out = {}
        for e in rows_in:
            g = out.setdefault(e[key], {"group": e[key], "events": 0, "wins": 0, "pnl": 0.0, "cost": 0.0, "rets": []})
            g["events"] += 1
            g["wins"] += e["pnl"] > 0
            g["pnl"] += e["pnl"]
            g["cost"] += e["cost"]
            g["rets"].append(e["ret"])
        rows = []
        for g in out.values():
            rows.append({"group": g["group"], "events": g["events"], "win": round(g["wins"] / g["events"], 3),
                         "active": g["group"] in active if key == "kind" else True,
                         "pnl": round(g["pnl"], 2), "cost": round(g["cost"], 2),
                         "ret": round(sum(g["rets"]) / len(g["rets"]), 4)})
        return sorted(rows, key=lambda r: -r["events"])

    days = (now - state.get("started_at", now)) / 86400
    n = len(rets)
    mean = sum(rets) / n if n else None
    if n < 50 or days < 28:
        verdict = "collecting"
    elif lo is not None and lo > 0:
        verdict = "go"
    elif mean is not None and mean < 0:
        verdict = "stop"
    else:
        verdict = "unclear"

    cycles = []
    p = os.path.join(DATA, "cycles.jsonl")
    if os.path.exists(p):
        with open(p) as fh:
            cycles = [json.loads(l) for l in fh if l.strip()][-120:]

    kind_of = {e["event"]: e["kind"] for e in events}
    fills_active = [r for r in fills if kind_of.get(r["event"]) in active]
    recent = sorted(fills_active, key=lambda r: -r["ts"])[:25]
    payload = {
        "generated_at": round(now), "started_at": round(state.get("started_at", now)),
        "last_run": round(state.get("last_run", now)), "config": CONFIG,
        "backtest": {"events": bt["events"], "ret": bt["ret"], "win": bt["win"], "by_kind": BACKTEST["by_kind"],
                     "label": " and ".join(active)},
        "active_kinds": active,
        "stopped": {"events": len(stopped), "pnl": round(sum(e["pnl"] for e in stopped), 2),
                    "since": CONFIG["kinds_since"]},
        "counters": state.get("counters", {}), "days": round(days, 2),
        "summary": {"events_settled": n, "events_won": sum(1 for e in done if e["pnl"] > 0),
                    "mean_ret": round(mean, 4) if mean is not None else None,
                    "ci_lo": round(lo, 4) if lo is not None else None,
                    "ci_hi": round(hi, 4) if hi is not None else None,
                    "pnl": round(pnl_total, 2), "cost": round(cost_total, 2),
                    "fees": round(sum(e["fees"] for e in done), 2),
                    "roi": round(pnl_total / cost_total, 4) if cost_total else None,
                    "open_events": len(openev), "open_cost": round(sum(e["cost"] for e in openev), 2),
                    "working_orders": len(state.get("working", {})),
                    "working_events": len({o["event"] for o in state.get("working", {}).values()}),
                    "fills": len(fills_active), "verdict": verdict},
        "equity": equity, "events": [e for e in events if e["kind"] in active][:150],
        "events_total": sum(1 for e in events if e["kind"] in active),
        "by_kind": group("kind", done_all), "by_series": group("name", done),
        "recent_fills": [{"ts": round(r["ts"]), "ticker": r["ticker"], "side": r["side"], "price": r["price"],
                          "qty": r["qty"], "fee": r["fee"],
                          "sub": markets.get(r["ticker"], {}).get("sub_" + r["side"], ""),
                          "name": series.get(r["series"], {}).get("title", r["series"])} for r in recent],
        "cycles": [{"ts": c["ts"], "qualifying": c["qualifying"], "working": c["working"],
                    "new_fills": c["new_fills"], "events_quoted": c.get("events_quoted"),
                    "errors": len(c.get("errors", []))} for c in cycles],
    }
    save_json("data.json", payload, folder=DOCS, compact=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "dashboard":
        st = load_json("state.json", {"working": {}, "counters": {}, "started_at": time.time()})
        build_dashboard(st, load_json("markets.json", {}), load_fills(), load_json("series.json", {}))
    else:
        run_cycle()
