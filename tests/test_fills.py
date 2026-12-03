"""Unit tests for the fill model and fee math. Run: python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import paper_trader as pt  # noqa: E402


def tr(ts, taker_side, yes_price, count, tid=None):
    return {"ts": ts, "trade_id": tid or f"t{ts}", "taker_side": taker_side, "yes_price": yes_price,
            "no_price": round(1 - yes_price, 2), "count": count}


class FillModel(unittest.TestCase):
    def order(self, side="yes", price=0.80, remaining=10, queue=0):
        return {"side": side, "price": price, "remaining": remaining, "queue_ahead": queue}

    def test_yes_bid_filled_by_taker_selling_yes(self):
        o = self.order()
        fills = pt.apply_trades(o, [tr(1, "no", 0.80, 4), tr(2, "no", 0.79, 3)])
        self.assertEqual([x["qty"] for x in fills], [4, 3])
        self.assertAlmostEqual(o["remaining"], 3)

    def test_takers_buying_our_side_do_not_fill(self):
        o = self.order()
        self.assertEqual(pt.apply_trades(o, [tr(1, "yes", 0.81, 50), tr(2, "yes", 0.80, 50)]), [])

    def test_prints_above_our_bid_do_not_fill(self):
        o = self.order()
        self.assertEqual(pt.apply_trades(o, [tr(1, "no", 0.81, 50)]), [])

    def test_queue_ahead_must_trade_first_at_our_price(self):
        o = self.order(queue=5)
        fills = pt.apply_trades(o, [tr(1, "no", 0.80, 3), tr(2, "no", 0.80, 4), tr(3, "no", 0.78, 2)])
        self.assertEqual([x["qty"] for x in fills], [2, 2])   # 3 then 2 of the next print eat the queue
        self.assertAlmostEqual(o["remaining"], 6)

    def test_no_side_bid(self):
        o = self.order(side="no", price=0.85)  # NO bid at 85c == YES ask at 15c; a YES print at 14c is NO at 86c (above us)
        fills = pt.apply_trades(o, [tr(1, "yes", 0.15, 2), tr(2, "yes", 0.14, 9), tr(3, "no", 0.15, 9)])
        self.assertEqual([x["qty"] for x in fills], [2])

    def test_fill_capped_at_order_size(self):
        o = self.order(remaining=3)
        fills = pt.apply_trades(o, [tr(1, "no", 0.70, 100), tr(2, "no", 0.70, 100)])
        self.assertEqual([x["qty"] for x in fills], [3])
        self.assertEqual(o["remaining"], 0)

    def test_chronological_order(self):
        o = self.order(remaining=2)
        fills = pt.apply_trades(o, [tr(9, "no", 0.80, 2, "late"), tr(1, "no", 0.80, 2, "early")])
        self.assertEqual(fills[0]["trade_id"], "early")


class Quote(unittest.TestCase):
    def mk(self, yb, ya, bsz=10, asz=20):
        return {"yes_bid_dollars": str(yb), "yes_ask_dollars": str(ya),
                "yes_bid_size_fp": str(bsz), "yes_ask_size_fp": str(asz)}

    def test_improves_bid_by_a_cent(self):
        q = pt.favorite_quote(self.mk(0.80, 0.84))
        self.assertEqual((q["side"], q["price"], q["queue_ahead"]), ("yes", 0.81, 0))

    def test_joins_when_spread_is_one_cent(self):
        q = pt.favorite_quote(self.mk(0.80, 0.81, bsz=12))
        self.assertEqual((q["price"], q["queue_ahead"]), (0.80, 12))

    def test_no_side_favorite(self):
        q = pt.favorite_quote(self.mk(0.10, 0.14, asz=7))   # NO bid 0.86, NO ask 0.90
        self.assertEqual((q["side"], q["price"]), ("no", 0.87))

    def test_band(self):
        self.assertIsNone(pt.favorite_quote(self.mk(0.50, 0.60)))   # 0.51 < 0.65
        self.assertIsNone(pt.favorite_quote(self.mk(0.97, 0.99)))   # 0.98 >= 0.97
        self.assertIsNone(pt.favorite_quote(self.mk(0.0, 0.03)))    # empty bid


class Fees(unittest.TestCase):
    def test_maker_fee_rounds_up_per_fill(self):
        self.assertEqual(pt.maker_fee(1, 0.80), 0.01)
        self.assertEqual(pt.maker_fee(100, 0.80), 0.28)
        self.assertEqual(pt.maker_fee(4, 0.50), 0.02)

    def test_parse_ts(self):
        self.assertEqual(pt.parse_ts("2026-12-03T22:24:35.038634Z"), pt.parse_ts("2026-12-03T22:24:35.038634+00:00"))
        self.assertEqual(int(pt.parse_ts("2026-12-04T22:00:00Z")), 1796421600)


if __name__ == "__main__":
    unittest.main()
