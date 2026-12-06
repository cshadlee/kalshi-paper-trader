"""Offline test of one full cycle with a fake Kalshi API: fills, bid expiry and re-quoting."""
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import paper_trader as pt  # noqa: E402

TICK = "KXTESTD-26DEC04-T90"


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class Cycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = (pt.DATA, pt.DOCS, pt.get)
        pt.DATA = os.path.join(self.tmp.name, "data")
        pt.DOCS = os.path.join(self.tmp.name, "docs")
        os.makedirs(pt.DATA)
        self.now = now = time.time()
        last = now - 3 * 3600   # the last run was 3 hours ago (a long outage)
        pt.save_json("series.json", {"KXTESTD": {"title": "Test 15-minute", "frequency": "fifteen_min"}, "_fetched": now})
        pt.save_json("state.json", {"started_at": last, "counters": {}, "working": {TICK: {
            "side": "yes", "price": 0.80, "remaining": 10, "size": 10, "queue_ahead": 0, "placed_at": last,
            "last_checked": last, "volume_seen": 100.0, "event": "KXTESTD-26DEC04", "series": "KXTESTD",
            "close_ts": now + 5 * 3600}}})
        self.trades = [  # newest first, like the API
            {"created_time": iso(now - 3600), "trade_id": "after-expiry", "taker_side": "no",
             "yes_price_dollars": "0.7500", "no_price_dollars": "0.2500", "count_fp": "5.00"},
            {"created_time": iso(last + 600), "trade_id": "before-expiry", "taker_side": "no",
             "yes_price_dollars": "0.7900", "no_price_dollars": "0.2100", "count_fp": "3.00"},
        ]

        def fake_get(path, **p):
            if path == "/markets/trades":
                return {"trades": self.trades}
            if path == "/markets" and p.get("tickers"):
                return {"markets": [{"ticker": TICK, "status": "active", "result": "", "title": "Test",
                                     "close_time": iso(now + 5 * 3600)}]}
            if path == "/markets":
                return {"markets": [{"ticker": TICK, "event_ticker": "KXTESTD-26DEC04", "status": "active",
                                     "close_time": iso(now + 5 * 3600), "yes_bid_dollars": "0.7000",
                                     "yes_ask_dollars": "0.7400", "yes_bid_size_fp": "50", "yes_ask_size_fp": "50",
                                     "volume_fp": "200.00", "title": "Test", "yes_sub_title": "Above 90"}]}
            raise AssertionError(path)
        pt.get = fake_get

    def tearDown(self):
        pt.DATA, pt.DOCS, pt.get = self.old
        self.tmp.cleanup()

    def test_fills_stop_at_expiry_and_bid_is_refreshed(self):
        log = pt.run_cycle()
        fills = pt.load_fills()
        self.assertEqual([(x["trade_id"], x["qty"], x["price"]) for x in fills], [("before-expiry", 3.0, 0.80)])
        self.assertEqual(log["new_fills"], 1)
        o = pt.load_json("state.json", {})["working"][TICK]
        self.assertEqual(o["price"], 0.71)                      # re-quoted 1c above the 70c bid
        self.assertGreater(o["expires_ts"], self.now + 40 * 60)
        d = json.load(open(os.path.join(pt.DOCS, "data.json")))
        self.assertEqual(d["summary"]["open_events"], 1)
        self.assertEqual(d["summary"]["fills"], 1)

    def test_other_market_types_are_not_traded(self):
        pt.save_json("series.json", {"KXTESTD": {"title": "Test Daily", "frequency": "daily"}, "_fetched": self.now})
        log = pt.run_cycle()
        self.assertEqual(log["qualifying"], 0)
        self.assertEqual(pt.load_json("state.json", {})["working"], {})    # old bid cancelled, none placed
        self.assertEqual(len(pt.load_fills()), 1)                         # fills before cancel still count


if __name__ == "__main__":
    unittest.main()
