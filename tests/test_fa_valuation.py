import unittest
from datetime import date, timedelta
from decimal import Decimal

from itr_engine.compute import fa_valuation as fv

D = Decimal


def _weekday_prices(start, end, close="10", high="11"):
    points, day = [], start
    while day <= end:
        if day.weekday() < 5:
            points.append(fv.PricePoint(day, D(close), D(high)))
        day += timedelta(days=1)
    return points


def _weekday_rates(start, end, rate="80"):
    return [fv.FxRate(point.observed_on, D(rate)) for point in _weekday_prices(start, end)]


YEAR_START, YEAR_END = date(2025, 1, 1), date(2025, 12, 31)


class FxTableTests(unittest.TestCase):
    def test_on_or_before_within_lookback_only(self):
        table = fv.FxTable([fv.FxRate(date(2025, 3, 7), D("80.5"))], max_lookback_days=3)
        self.assertEqual(table.rate_on(date(2025, 3, 10)), D("80.5"))
        self.assertIsNone(table.rate_on(date(2025, 3, 11)))
        self.assertIsNone(table.rate_on(date(2025, 3, 6)))

    def test_conflicting_rates_for_one_date_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Conflicting FX rates"):
            fv.FxTable(
                [fv.FxRate(date(2025, 3, 7), D("80")), fv.FxRate(date(2025, 3, 7), D("81"))], 3
            )


class ValueLotsTests(unittest.TestCase):
    def _value(self, lots, prices=None, rates=None, dividends=(), entitlement=fv.ENTITLED_ON_OR_BEFORE_EX_DATE, holidays=()):
        prices = prices if prices is not None else _weekday_prices(YEAR_START, YEAR_END)
        rates = rates if rates is not None else _weekday_rates(date(2024, 1, 1), YEAR_END)
        return fv.value_lots(
            2025, lots, {"SEC": prices}, {"SEC": list(dividends)},
            fv.FxTable(rates, 4), entitlement, holidays,
        )

    def test_hand_computed_lot(self):
        prices = _weekday_prices(YEAR_START, YEAR_END)
        prices[100] = fv.PricePoint(prices[100].observed_on, D("12.345"), D("13"))
        lot = fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("3"), D("25"))
        dividend = fv.DividendEvent(date(2025, 2, 20), date(2025, 3, 13), D("0.5"))
        (valued,), gaps = self._value([lot], prices=prices, dividends=[dividend])
        self.assertEqual(gaps, ())
        self.assertEqual(valued.initial_value, D("2000"))  # 25 x 80
        self.assertEqual(valued.closing_value, D("2400"))  # 3 x 10 x 80
        self.assertEqual(valued.gross_income, D("120"))  # 3 x 0.5 x 80
        peak = max(item.closing_value for item in valued.peak_observations)
        self.assertEqual(peak, D("2963"))  # 3 x 12.345 x 80 = 2962.80 -> half-up 2963

    def test_lots_acquired_after_year_end_are_skipped(self):
        lot = fv.LotFact("lot-1", "SEC", date(2026, 1, 15), D("1"), D("10"))
        self.assertEqual(self._value([lot]), ((), ()))

    def test_one_missing_session_blocks_but_a_listed_holiday_does_not(self):
        lot = fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("1"), D("10"))
        missing_day = date(2025, 7, 16)
        prices = [p for p in _weekday_prices(YEAR_START, YEAR_END) if p.observed_on != missing_day]
        valued, gaps = self._value([lot], prices=prices)
        self.assertEqual((valued, [gap.code for gap in gaps]), ((), ["price-session-missing"]))
        valued, gaps = self._value([lot], prices=prices, holidays=[missing_day])
        self.assertEqual((len(valued), gaps), (1, ()))

    def test_year_end_value_is_a_peak_candidate_when_31_december_is_closed(self):
        lot = fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("1"), D("10"))
        prices = [p for p in _weekday_prices(YEAR_START, YEAR_END) if p.observed_on != YEAR_END]
        rates = _weekday_rates(date(2024, 1, 1), YEAR_END)[:-1] + [fv.FxRate(YEAR_END, D("90"))]
        (valued,), gaps = self._value([lot], prices=prices, rates=rates, holidays=[YEAR_END])
        self.assertEqual(gaps, ())
        self.assertEqual(valued.closing_value, D("900"))  # last close 10 x 31 December FX 90
        self.assertEqual(max(o.closing_value for o in valued.peak_observations), D("900"))

    def test_quotes_on_closed_days_or_with_invalid_values_block(self):
        lot = fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("1"), D("10"))
        prices = _weekday_prices(YEAR_START, YEAR_END)
        _, gaps = self._value([lot], prices=prices, holidays=[YEAR_END])
        self.assertIn("price-on-closed-day", [gap.code for gap in gaps])
        prices[-1] = fv.PricePoint(YEAR_END, D("10"), D("9"))
        _, gaps = self._value([lot], prices=prices)
        self.assertIn("price-invalid", [gap.code for gap in gaps])

    def test_quantity_reconciliation_is_context_independent(self):
        import decimal

        with decimal.localcontext() as context:
            context.prec = 6
            self.assertTrue(fv.quantity_matches([D("10.0004"), D("3.9996")], "14.000000"))
            self.assertFalse(fv.quantity_matches([D("10"), D("4.001")], "14.000"))

    def test_dividends_count_in_the_year_they_are_paid(self):
        lot = fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("1"), D("10"))
        paid_next_year = fv.DividendEvent(date(2025, 12, 18), date(2026, 1, 8), D("1"))
        paid_this_year = fv.DividendEvent(date(2024, 12, 18), date(2025, 1, 8), D("1"))
        (valued,), _ = self._value([lot], dividends=[paid_next_year, paid_this_year])
        self.assertEqual(valued.gross_income, D("80"))

    def test_dividend_schedule_is_validated(self):
        for events, message in (
            ([fv.DividendEvent(date(2025, 3, 1), date(2025, 2, 1), D("1"))], "precedes"),
            ([fv.DividendEvent(date(2025, 3, 1), date(2025, 3, 9), D("1"))] * 2, "Duplicate"),
        ):
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                fv.validate_dividends(events)

    def test_missing_fx_for_acquisition_date_blocks(self):
        lot = fv.LotFact("lot-1", "SEC", date(2019, 7, 16), D("1"), D("10"))
        valued, gaps = self._value([lot])
        self.assertEqual(valued, ())
        self.assertEqual([gap.code for gap in gaps], ["fx-rate-missing"])

    def test_dividend_entitlement_rule_decides_ex_date_acquisitions(self):
        lot = fv.LotFact("lot-1", "SEC", date(2025, 2, 20), D("2"), D("20"))
        dividend = fv.DividendEvent(date(2025, 2, 20), date(2025, 3, 13), D("1"))
        (on_or_before,), _ = self._value([lot], dividends=[dividend])
        (before,), _ = self._value([lot], dividends=[dividend], entitlement=fv.ENTITLED_BEFORE_EX_DATE)
        self.assertEqual((on_or_before.gross_income, before.gross_income), (D("160"), D("0")))

    def test_lot_account_a2_uses_the_highest_day_total(self):
        prices = _weekday_prices(YEAR_START, YEAR_END)
        prices[50] = fv.PricePoint(prices[50].observed_on, D("20"), D("21"))
        lots = [
            fv.LotFact("lot-1", "SEC", date(2024, 6, 3), D("1"), D("10")),
            fv.LotFact("lot-2", "SEC", date(2024, 6, 3), D("2"), D("10")),
        ]
        valued, _ = self._value(lots, prices=prices)
        a2 = fv.lot_account_a2(valued, use_intraday_high=False)
        self.assertEqual(a2.peak_balance, D("4800"))  # 3 shares x 20 x 80
        self.assertEqual(a2.closing_balance, D("2400"))


class ValuationInputsToolTests(unittest.TestCase):
    def test_sbi_same_day_rule_is_explicit(self):
        from itr_engine.tools import fa_valuation_inputs as tool

        raw = (
            "DATE,PDF FILE,TT BUY,TT SELL\n2025-01-02 10:00,x,85.10,0\n2025-01-02 15:00,x,85.40,0\n"
        ).encode()
        self.assertEqual(tool.sbi_rates(raw, "first"), ([{"date": "2025-01-02", "rate": "85.10"}], 1))
        self.assertEqual(tool.sbi_rates(raw, "last"), ([{"date": "2025-01-02", "rate": "85.40"}], 1))
        with self.assertRaisesRegex(ValueError, "differing rates"):
            tool.sbi_rates(raw, "reject")
        repeated = raw + b"2025-01-02 10:00,x,85.10,0\n"
        self.assertEqual(tool.sbi_rates(repeated, "first"), ([{"date": "2025-01-02", "rate": "85.10"}], 1))
        tied = b"DATE,PDF FILE,TT BUY,TT SELL\n2025-01-02 10:00,x,85.10,0\n2025-01-02 10:00,x,85.40,0\n"
        with self.assertRaisesRegex(ValueError, "same timestamp"):
            tool.sbi_rates(tied, "first")

    def test_builds_schema_valid_inputs_with_first_positive_sbi_rate(self):
        import json
        import tempfile
        from pathlib import Path

        from itr_engine.tools import fa_valuation_inputs as tool

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sbi.csv").write_text(
                "DATE,PDF FILE,TT BUY,TT SELL\n"
                "2025-01-02 09:00,x,0.00,0\n"
                "2025-01-02 10:00,x,85.10,0\n"
                "2025-01-02 15:00,x,85.40,0\n"
                "2025-01-03 09:00,x,85.20,0\n"
            )
            (root / "prices.csv").write_text(
                "Date,Close,High\n2024-12-31,9,9.5\n2025-01-02,10,10.5\n2025-01-03,11,11.2\n"
            )
            (root / "dividends.csv").write_text("ex_date,pay_date,per_share\n2025-02-20,2025-03-13,0.5\n")
            (root / "holidays.csv").write_text("date,name\n2025-01-01,New Year\n2024-12-25,Christmas\n")
            out = root / "valuation-inputs.json"
            code = tool.main([
                "--year", "2025", "--security-id", "SEC", "--fx-sbi-csv", str(root / "sbi.csv"),
                "--prices-csv", str(root / "prices.csv"), "--dividends-csv", str(root / "dividends.csv"),
                "--sbi-same-day", "first",
                "--dividend-source", "synthetic", "--exchange-holidays-csv", str(root / "holidays.csv"),
                "--exchange-holidays-source", "synthetic", "--reviewed-by", "tester", "--reviewed-at",
                "2026-07-01", "--out", str(out),
            ])
            self.assertEqual(code, 0)
            document = json.loads(out.read_text())
        self.assertEqual(
            document["fx"]["rates"],
            [{"date": "2025-01-02", "rate": "85.10"}, {"date": "2025-01-03", "rate": "85.20"}],
        )
        self.assertEqual([p["date"] for p in document["securities"][0]["prices"]], ["2025-01-02", "2025-01-03"])
        self.assertEqual(document["securities"][0]["exchange_holidays"], ["2025-01-01"])
        self.assertEqual(document["fx"]["same_day_revised_dates"], 1)


if __name__ == "__main__":
    unittest.main()
