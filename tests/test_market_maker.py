"""Unit tests for passive HIP-4 outcome market maker edge cases."""

import importlib.util
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

for _top, _submods in (
    ("httpx", ()),
    (
        "hyperliquid",
        (
            "hyperliquid.exchange",
            "hyperliquid.info",
            "hyperliquid.utils",
            "hyperliquid.utils.constants",
            "hyperliquid.utils.signing",
        ),
    ),
    ("eth_account", ("eth_account.signers", "eth_account.signers.local")),
    ("dotenv", ()),
    ("rich", ("rich.console",)),
):
    if importlib.util.find_spec(_top) is None:
        for _m in (_top, *_submods):
            sys.modules.setdefault(_m, mock.MagicMock())

from bot import market_maker as mm


class _FakeExchange:
    def __init__(self) -> None:
        self.orders: list[tuple[str, bool, float, float]] = []
        self.cancels: list[tuple[str, int]] = []
        self._next_oid = 100

    def order(self, coin: str, *, is_buy: bool, sz: float, limit_px: float, order_type: dict) -> dict:
        self._next_oid += 1
        self.orders.append((coin, is_buy, sz, limit_px))
        return {"response": {"data": {"statuses": [{"resting": {"oid": self._next_oid}}]}}}

    def cancel(self, coin: str, oid: int) -> None:
        self.cancels.append((coin, oid))


class TestHip4MarketMaker(unittest.TestCase):
    def test_empty_book_uses_complement_fair_value_instead_of_050(self) -> None:
        self.assertIsNone(mm.fair_from_book(None, None))
        self.assertAlmostEqual(mm.fair_from_book(0.88, 0.92), 0.90)

        cfg = SimpleNamespace(base_url="http://127.0.0.1:8085", address="0x" + "1" * 40)
        ex = _FakeExchange()
        st = mm.OutcomeMM(5915)

        # YES book is 0.88 / 0.92 (fair 0.90), while NO book is temporarily empty (None / None).
        # NO quotes must anchor around 1.0 - 0.90 = 0.10 (BUY @ 0.06), NOT 0.50 (BUY @ 0.46).
        books = {"#59150": (0.88, 0.92), "#59151": (None, None)}
        with (
            mock.patch.object(mm, "fetch_open_oids", return_value=set()),
            mock.patch.object(mm, "fetch_book", side_effect=lambda _u, c: books[c]),
            mock.patch.object(mm, "position_for", return_value=0.0),
        ):
            mm.quote_outcome(
                cfg,
                info=mock.MagicMock(),
                exchange=ex,
                state=st,
                half_spread=0.04,
                quote_notional=12.0,
                max_inventory=30.0,
                repost_threshold=0.005,
            )

        no_buys = [o for o in ex.orders if o[0] == "#59151" and o[1] is True]
        self.assertEqual(len(no_buys), 1)
        self.assertAlmostEqual(no_buys[0][3], 0.06, places=3)

        # Boundary case: YES at 0.95 / 0.97 (fair 0.96 -> NO fair 0.04 -> NO bid 0.001)
        # must size from actual bid_px (0.001) so notional >= $10 USDH.
        ex_low = _FakeExchange()
        st_low = mm.OutcomeMM(5915)
        books_low = {"#59150": (0.95, 0.97), "#59151": (None, None)}
        with (
            mock.patch.object(mm, "fetch_open_oids", return_value=set()),
            mock.patch.object(mm, "fetch_book", side_effect=lambda _u, c: books_low[c]),
            mock.patch.object(mm, "position_for", return_value=0.0),
        ):
            mm.quote_outcome(
                cfg,
                info=mock.MagicMock(),
                exchange=ex_low,
                state=st_low,
                half_spread=0.04,
                quote_notional=12.0,
                max_inventory=30.0,
                repost_threshold=0.005,
            )
        no_low_buys = [o for o in ex_low.orders if o[0] == "#59151" and o[1] is True]
        self.assertEqual(len(no_low_buys), 1)
        self.assertAlmostEqual(no_low_buys[0][3], 0.001, places=3)
        self.assertGreaterEqual(no_low_buys[0][2] * no_low_buys[0][3], mm.MIN_ORDER_NOTIONAL_USDH)

    def test_both_books_empty_skips_quoting(self) -> None:
        cfg = SimpleNamespace(base_url="http://127.0.0.1:8085", address="0x" + "1" * 40)
        ex = _FakeExchange()
        st = mm.OutcomeMM(5915)

        with (
            mock.patch.object(mm, "fetch_open_oids", return_value=set()),
            mock.patch.object(mm, "fetch_book", return_value=(None, None)),
            mock.patch.object(mm, "position_for", return_value=0.0),
        ):
            mm.quote_outcome(
                cfg,
                info=mock.MagicMock(),
                exchange=ex,
                state=st,
                half_spread=0.04,
                quote_notional=12.0,
                max_inventory=30.0,
                repost_threshold=0.005,
            )
        self.assertEqual(ex.orders, [])

    def test_filled_resting_order_reconciled_via_open_orders_and_sub10_dust_skipped(self) -> None:
        cfg = SimpleNamespace(base_url="http://127.0.0.1:8085", address="0x" + "1" * 40)
        ex = _FakeExchange()
        st = mm.OutcomeMM(5915)

        # Tick 1: Resting BUY placed on YES (#59150 -> oid 101) and NO (#59151 -> oid 102)
        with (
            mock.patch.object(mm, "fetch_open_oids", return_value=set()),
            mock.patch.object(mm, "fetch_book", return_value=(0.48, 0.52)),
            mock.patch.object(mm, "position_for", return_value=0.0),
        ):
            mm.quote_outcome(cfg, mock.MagicMock(), ex, st, 0.04, 12.0, 30.0, 0.005)
        self.assertEqual(st.sides[(0, True)].open_oid, 101)
        self.assertEqual(len(ex.orders), 2)

        # Tick 2: YES BUY (oid 101) filled passively into 3.0 residual shares ($1.62 < $10 min notional),
        # while NO BUY (oid 102) is still resting and book mid hasn't moved.
        # YES BUY must immediately re-post, NO BUY stays untouched, and 3.0-share dust SELL (<$10) is skipped!
        with (
            mock.patch.object(mm, "fetch_open_oids", return_value={102}),
            mock.patch.object(mm, "fetch_book", return_value=(0.48, 0.52)),
            mock.patch.object(
                mm,
                "position_for",
                side_effect=lambda _u, _a, bc: 3.0 if bc == "+59150" else 0.0,
            ),
        ):
            mm.quote_outcome(cfg, mock.MagicMock(), ex, st, 0.04, 12.0, 30.0, 0.005)

        self.assertEqual(len(ex.orders), 3)
        self.assertEqual(ex.orders[-1][0], "#59150")
        self.assertTrue(ex.orders[-1][1])
        self.assertEqual(ex.cancels, [])


if __name__ == "__main__":
    unittest.main()
