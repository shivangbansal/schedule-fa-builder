"""Build Schedule FA ``--valuation-inputs`` JSON from market-data files.

Converts a published FX series, a daily price series, and a reviewed dividend schedule into the
schema-validated valuation-inputs document the engine consumes. It never computes Schedule FA
values. Network access happens only with an explicit ``--fetch-sbi`` or ``--fetch-yahoo`` flag;
every downloaded or supplied source is recorded with its SHA-256.

Examples:
  python -m itr_engine.tools.fa_valuation_inputs --year 2025 --security-id EXAMPLECO \\
      --fx-sbi-csv sbi.csv --prices-csv prices.csv --dividends-csv dividends.csv \\
      --dividend-source "Issuer dividend history page" --reviewed-by "Your Name" \\
      --reviewed-at 2026-07-01 --out valuation-inputs.json
"""

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import sys
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..schedules.base import validate_against_schema

SBI_USD_URL = (
    "https://raw.githubusercontent.com/sahilgupta/sbi-fx-ratekeeper/main/csv_files/"
    "SBI_REFERENCE_RATES_%s.csv"
)
YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/%s?period1=%d&period2=%d"
    "&interval=1d&events=history"
)


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "itr-deterministic-engine"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _decimal(text: str, label: str) -> Decimal:
    try:
        value = Decimal(str(text).replace(",", "").strip())
    except InvalidOperation:
        raise ValueError("%s is not a decimal" % label)
    if not value.is_finite():
        raise ValueError("%s is not finite" % label)
    return value


SAME_DAY_RULES = ("first", "last", "reject")


def sbi_rates(raw: bytes, same_day_rule: str = "first") -> Tuple[List[Dict[str, str]], int]:
    """One TT BUY rate per date from the SBI archive, chosen by an explicit same-day rule.

    SBI can publish more than one card on a day. ``first`` keeps the earliest positive rate,
    ``last`` the latest, and ``reject`` fails when same-day rates differ. Zero rates are ignored.
    Returns the rates and the number of dates that had differing same-day rates.
    """
    if same_day_rule not in SAME_DAY_RULES:
        raise ValueError("Unknown same-day rule")
    published: Dict[str, List[Tuple[str, Decimal]]] = {}
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        stamp = row["DATE"].strip()
        value = _decimal(row["TT BUY"] or "0", "TT BUY")
        if value > 0:
            published.setdefault(dt.date.fromisoformat(stamp[:10]).isoformat(), []).append((stamp, value))
    rates, revised = [], 0
    for day in sorted(published):
        ordered = sorted(published[day], key=lambda item: item[0])
        if len({value for _, value in ordered}) > 1:
            revised += 1
            if same_day_rule == "reject":
                raise ValueError("SBI published differing rates on %s" % day)
            by_stamp: Dict[str, set] = {}
            for stamp, value in ordered:
                by_stamp.setdefault(stamp, set()).add(value)
            if any(len(values) > 1 for values in by_stamp.values()):
                raise ValueError("SBI published differing rates at the same timestamp on %s" % day)
        chosen = ordered[0][1] if same_day_rule == "first" else ordered[-1][1]
        rates.append({"date": day, "rate": str(chosen)})
    return rates, revised


def csv_prices(raw: bytes, year: int) -> List[Dict[str, str]]:
    """CSV with columns Date, Close, High (case-insensitive)."""
    prices = []
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        fields = {key.strip().lower(): value for key, value in row.items()}
        day = dt.date.fromisoformat(fields["date"][:10])
        if day.year != year:
            continue
        prices.append(
            {
                "close": str(_decimal(fields["close"], "Close")),
                "date": day.isoformat(),
                "high": str(_decimal(fields["high"], "High")),
            }
        )
    return sorted(prices, key=lambda item: item["date"])


def yahoo_prices(
    raw: bytes, year: int, currency: str, symbol: Optional[str] = None
) -> List[Dict[str, str]]:
    result = json.loads(raw.decode("utf-8"), parse_float=Decimal)["chart"]["result"][0]
    meta = result.get("meta", {})
    if meta.get("currency") != currency:
        raise ValueError("price series currency does not match --currency")
    if symbol is not None and meta.get("symbol") != symbol:
        raise ValueError("price series symbol does not match the requested symbol")
    quote = result["indicators"]["quote"][0]
    prices = []
    for index, stamp in enumerate(result["timestamp"]):
        day = dt.datetime.fromtimestamp(int(stamp), dt.timezone.utc).date()
        if day.year != year or quote["close"][index] is None or quote["high"][index] is None:
            continue
        prices.append(
            {
                "close": str(Decimal(str(quote["close"][index]))),
                "date": day.isoformat(),
                "high": str(Decimal(str(quote["high"][index]))),
            }
        )
    return sorted(prices, key=lambda item: item["date"])


def csv_dividends(raw: bytes) -> List[Dict[str, str]]:
    """CSV with columns ex_date, pay_date, per_share."""
    rows = []
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        rows.append(
            {
                "ex_date": dt.date.fromisoformat(row["ex_date"].strip()).isoformat(),
                "pay_date": dt.date.fromisoformat(row["pay_date"].strip()).isoformat(),
                "per_share": str(_decimal(row["per_share"], "per_share")),
            }
        )
    return sorted(rows, key=lambda item: item["ex_date"])


def csv_manual_rates(raw: bytes, reviewed_by: str, reviewed_at: str) -> List[Dict[str, str]]:
    """CSV with columns date, rate, source (one row per reviewed manual FX rate)."""
    return [
        {
            "date": dt.date.fromisoformat(row["date"].strip()).isoformat(),
            "rate": str(_decimal(row["rate"], "rate")),
            "reviewed_at": reviewed_at,
            "reviewed_by": reviewed_by,
            "source": row["source"].strip(),
        }
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    ]


def csv_dates(raw: bytes) -> List[str]:
    """CSV with a 'date' column (other columns, such as a holiday name, are ignored)."""
    return sorted(
        {dt.date.fromisoformat(row["date"].strip()).isoformat() for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))}
    )


def _source(args_path: Optional[str], url: Optional[str]) -> Tuple[bytes, str]:
    if args_path:
        path = Path(args_path).expanduser()
        return path.read_bytes(), "file:%s" % path.name
    return _fetch(url), url


def build(args) -> dict:
    fx_raw, fx_source = _source(args.fx_sbi_csv, SBI_USD_URL % args.currency if args.fetch_sbi else None)
    rates, revised = sbi_rates(fx_raw, args.sbi_same_day)
    if args.prices_csv:
        price_raw, price_source = _source(args.prices_csv, None)
        prices = csv_prices(price_raw, args.year)
    else:
        start = int(dt.datetime(args.year, 1, 1, tzinfo=dt.timezone.utc).timestamp())
        end = int(dt.datetime(args.year + 1, 1, 2, tzinfo=dt.timezone.utc).timestamp())
        url = YAHOO_CHART_URL % (args.fetch_yahoo, start, end) if args.fetch_yahoo else None
        price_raw, price_source = _source(args.prices_yahoo_json, url)
        prices = yahoo_prices(price_raw, args.year, args.currency, args.fetch_yahoo or args.expect_symbol)
    dividend_raw = Path(args.dividends_csv).expanduser().read_bytes() if args.dividends_csv else b"ex_date,pay_date,per_share\n"
    holidays_raw = Path(args.exchange_holidays_csv).expanduser().read_bytes()
    document = {
        "fx": {
            "currency": args.currency,
            "rates": rates,
            "same_day_revised_dates": revised,
            "series": "SBI telegraphic-transfer buying rate (%s positive published rate per date)"
            % args.sbi_same_day,
            "source": fx_source,
            "source_sha256": hashlib.sha256(fx_raw).hexdigest(),
        },
        "max_lookback_days": args.max_lookback_days,
        "securities": [
            {
                "currency": args.currency,
                "dividend_source": args.dividend_source,
                "dividends": csv_dividends(dividend_raw),
                "exchange_holidays": [day for day in csv_dates(holidays_raw) if day.startswith(str(args.year))],
                "exchange_holidays_source": args.exchange_holidays_source,
                "no_dividends_declared": bool(args.no_dividends),
                "dividends_reviewed_at": args.reviewed_at,
                "dividends_reviewed_by": args.reviewed_by,
                "price_source": price_source,
                "price_source_sha256": hashlib.sha256(price_raw).hexdigest(),
                "prices": prices,
                "security_id": args.security_id,
            }
        ],
        "version": "schedule-fa-valuation-inputs-v1",
    }
    if args.manual_fx_csv:
        document["fx"]["manual_rates"] = csv_manual_rates(
            Path(args.manual_fx_csv).expanduser().read_bytes(), args.reviewed_by, args.reviewed_at
        )
    validate_against_schema(
        json.loads(json.dumps(document)), "schedule-fa-valuation-inputs.schema.json", "valuation inputs"
    )
    return document


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m itr_engine.tools.fa_valuation_inputs", description=__doc__.split("\n\n")[0])
    parser.add_argument("--year", type=int, required=True, help="Schedule FA calendar year")
    parser.add_argument("--security-id", required=True)
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--max-lookback-days", type=int, default=7)
    fx = parser.add_mutually_exclusive_group(required=True)
    fx.add_argument("--fx-sbi-csv", metavar="PATH", help="SBI reference-rate CSV (DATE, TT BUY)")
    fx.add_argument("--fetch-sbi", action="store_true", help="download the SBI rate archive (network)")
    prices = parser.add_mutually_exclusive_group(required=True)
    prices.add_argument("--prices-csv", metavar="PATH", help="CSV with Date, Close, High")
    prices.add_argument("--prices-yahoo-json", metavar="PATH", help="saved Yahoo chart JSON")
    prices.add_argument("--fetch-yahoo", metavar="SYMBOL", help="download daily prices (network)")
    dividends = parser.add_mutually_exclusive_group(required=True)
    dividends.add_argument("--dividends-csv", metavar="PATH", help="ex_date, pay_date, per_share")
    dividends.add_argument("--no-dividends", action="store_true", help="declare no dividends paid in the year")
    parser.add_argument("--sbi-same-day", choices=SAME_DAY_RULES, required=True,
                        help="which SBI rate to keep when a date has several differing cards: "
                        "first, last, or reject (an explicit, reviewed choice)")
    parser.add_argument("--expect-symbol", help="symbol the saved price JSON must report")
    parser.add_argument("--exchange-holidays-csv", metavar="PATH", required=True,
                        help="CSV with a 'date' column listing the exchange's full-day closures")
    parser.add_argument("--exchange-holidays-source", required=True)
    parser.add_argument("--dividend-source", required=True)
    parser.add_argument("--manual-fx-csv", metavar="PATH", help="reviewed date, rate, source rows")
    parser.add_argument("--reviewed-by", required=True)
    parser.add_argument("--reviewed-at", required=True)
    parser.add_argument("--out", required=True)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        document = build(args)
    except (ValueError, KeyError, OSError) as error:
        sys.stderr.write("valuation inputs not built: %s\n" % (error if not isinstance(error, OSError) else type(error).__name__))
        return 2
    Path(args.out).expanduser().write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    sys.stdout.write(
        json.dumps(
            {
                "dividends": len(document["securities"][0]["dividends"]),
                "fx_rates": len(document["fx"]["rates"]),
                "exchange_holidays": len(document["securities"][0]["exchange_holidays"]),
                "manual_fx_rates": len(document["fx"].get("manual_rates", [])),
                "same_day_revised_dates": document["fx"]["same_day_revised_dates"],
                "prices": len(document["securities"][0]["prices"]),
            },
            sort_keys=True,
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
