"""Alpaca option chains and Yahoo index quotes (added 2026-12-09, when Cboe's CDN began answering automated requests with 403)."""
import datetime as dt
import json
import os
import sys
import unittest

from tests import helpers as h  # noqa: F401  (sets sys.path)
import alpaca_options as alp
import chain as chain_mod
import data_feed as df
from tests.test_data_feed import FakeHttp

UTC = dt.timezone.utc
SESSION = dt.date(2026, 12, 9)
NOW = dt.datetime(2026, 12, 9, 21, 25, tzinfo=UTC)          # 16:25 ET


def snap(bid, ask, delta, iv=0.2, trade="2026-12-09T20:55:00Z"):
    return {"latestQuote": {"bp": bid, "ap": ask, "t": "2026-12-09T20:59:00Z"}, "latestTrade": {"p": (bid + ask) / 2, "t": trade},
            "greeks": {"delta": delta}, "impliedVolatility": iv, "dailyBar": {"v": 10}}


class FakeAlpaca:
    """Stands in for the alpaca_options module."""

    def __init__(self, keys=True, rows=None, und=None, fail=None):
        self._keys, self.fail, self.calls = keys, fail, []
        snaps = rows if rows is not None else {
            "SPY261218C00720000": snap(9.0, 9.2, 0.52), "SPY261218P00720000": snap(6.0, 6.2, -0.48),
            "SPY261218C00760000": snap(0.5, 0.55, 0.10), "SPY261218P00650000": snap(0.4, 0.45, -0.06),
            "SPYW261218C00720000": snap(1.0, 1.1, 0.5)}
        self.rows = [r for r in (alp.row_from_snapshot(k, v) for k, v in snaps.items()) if r]
        self.und = und if und is not None else {"latestTrade": {"p": 722.0, "t": "2026-12-09T20:59:59.5Z"}, "latestQuote": {"bp": 721.9, "ap": 722.1}}

    def have_keys(self):
        return self._keys

    def source_tag(self):
        return "alpaca-indicative"

    def chain(self, symbol, **kw):
        self.calls.append(("chain", symbol, kw))
        if self.fail:
            raise alp.AlpacaError(self.fail)
        return list(self.rows)

    def stock_snapshot(self, symbol):
        return self.und


def nasdaq_closes(rows):
    return h.nasdaq_json(rows)


class AlpacaChain(unittest.TestCase):
    def test_alpaca_first_with_official_close(self):
        http = FakeHttp(("finance/chart/SPY", df.FeedError("yahoo down")),
                        ("api.nasdaq.com", nasdaq_closes([(SESSION, 722.36), (dt.date(2026, 12, 8), 724.36)])))
        fa = FakeAlpaca()
        f = df.Feed(http=http, sleep=lambda s: None, alpaca=fa)
        ch = f.chain("SPY", SESSION, NOW)
        self.assertEqual(ch.meta["source"], "alpaca-indicative")
        self.assertEqual(ch.meta["spot_src"], "close")
        self.assertAlmostEqual(ch.spot, 722.36)
        self.assertEqual(ch.meta["close_src"], "nasdaq")
        self.assertIsNone(chain_mod.snapshot_stale(ch.meta, SESSION, True))
        self.assertEqual(ch.meta["n_raw"], 4)                    # the SPYW row is filtered out before cleaning
        self.assertTrue(ch.has_expiry(dt.date(2026, 12, 18)))
        self.assertFalse(any("cdn.cboe.com" in u for u, _ in http.calls))
        kw = fa.calls[0][2]
        self.assertEqual(kw["exp_gte"], SESSION)

    def test_without_official_close_uses_last_and_snapshot_is_stale_before_close(self):
        http = FakeHttp(("finance/chart", df.FeedError("x")), ("api.nasdaq.com", df.FeedError("x")), ("stooq", df.FeedError("x")))
        fa = FakeAlpaca(und={"latestTrade": {"p": 721.5, "t": "2026-12-09T20:30:00Z"}})     # 15:30 ET
        ch = df.Feed(http=http, sleep=lambda s: None, alpaca=fa).chain("SPY", SESSION, NOW)
        self.assertEqual(ch.meta["spot_src"], "last")
        self.assertEqual(ch.meta["close_src"], "none")
        self.assertTrue(chain_mod.snapshot_stale(ch.meta, SESSION, True).startswith("pre_close_snapshot"))

    def test_falls_back_to_cboe_and_names_both_errors(self):
        http = FakeHttp(("delayed_quotes/options/SPY", df.FeedError("HTTP Error 403: Forbidden")))
        f = df.Feed(http=http, sleep=lambda s: None, alpaca=FakeAlpaca(fail="Alpaca HTTP 401"))
        with self.assertRaises(df.FeedError) as cm:
            f.chain("SPY", SESSION, NOW)
        self.assertIn("403", str(cm.exception))
        self.assertIn("alpaca: Alpaca HTTP 401", str(cm.exception))

    def test_no_keys_goes_straight_to_cboe(self):
        http = FakeHttp(("delayed_quotes/options/SPY", df.FeedError("403")))
        fa = FakeAlpaca(keys=False)
        with self.assertRaises(df.FeedError) as cm:
            df.Feed(http=http, sleep=lambda s: None, alpaca=fa).chain("SPY", SESSION, NOW)
        self.assertEqual(fa.calls, [])
        self.assertIn("alpaca: no keys set", str(cm.exception))


class YahooIndexQuote(unittest.TestCase):
    def test_yahoo_first(self):
        ts = int(dt.datetime(2026, 12, 9, 21, 15, tzinfo=UTC).timestamp())        # 16:15 ET
        body = json.dumps({"chart": {"result": [{"meta": {"regularMarketPrice": 17.3, "regularMarketTime": ts}}]}})
        http = FakeHttp(("%5EVIX", body))
        q = df.Feed(http=http, sleep=lambda s: None, alpaca=None).index_quote("VIX")
        self.assertEqual(q["value"], 17.3)
        self.assertEqual(q["source"], "yahoo")
        self.assertEqual(dt.datetime.fromisoformat(q["last_trade_et"]).date(), SESSION)
        self.assertEqual(q["last_trade_et"][11:16], "16:15")
        self.assertEqual(len(http.calls), 1)

    def test_both_fail(self):
        http = FakeHttp(("%5EGVZ", df.FeedError("yahoo 404")), ("quotes/_GVZ.json", df.FeedError("HTTP Error 403")))
        with self.assertRaises(df.FeedError) as cm:
            df.Feed(http=http, sleep=lambda s: None, alpaca=None).index_quote("GVZ")
        self.assertIn("403", str(cm.exception))
        self.assertIn("yahoo", str(cm.exception))


class AlpacaClientOffline(unittest.TestCase):
    """The shared client's own offline tests, run under unittest."""

    def test_shared_client_suite(self):
        sys.path.insert(0, os.path.dirname(__file__))
        import test_alpaca_options as t
        for name in [n for n in dir(t) if n.startswith("test_")]:
            t.setup_function()
            try:
                getattr(t, name)()
            finally:
                t.teardown_function()


if __name__ == "__main__":
    unittest.main()
