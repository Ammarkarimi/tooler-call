"""Finance tools: currency exchange rates, crypto prices and local financial calculations.

* ``Currency_Exchange_Tool``: the European Central Bank's euro foreign exchange reference rates through Frankfurter
  (https://api.frankfurter.dev/v1, no key). About 30 currencies, published on working days around 16:00 CET;
  weekends and holidays return the previous business day; history starts 1999-01-04. No crypto, no RUB since 2022.
* ``Crypto_Price_Tool``: the CoinGecko public API (https://api.coingecko.com/api/v3, no key). The public API allows
  roughly 5-30 calls a minute per IP address, so every response is cached for 60 seconds and one call makes at most a
  few requests. If ``COINGECKO_API_KEY`` (a free CoinGecko demo key) is set it is sent as ``x-cg-demo-api-key``, which
  raises the limit; nothing else needs it.
* ``Financial_Calculator_Tool``: loans and amortization, compound interest, present value, NPV, IRR, CAGR, ROI,
  break-even, depreciation, inflation and savings goals, computed locally with ``Decimal``; no network.

Rates and prices are informational; none of these results is financial advice.
"""

from __future__ import annotations

import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Dict, List, Optional, Tuple, Union

from ..base import BaseTool
from ._common import ToolError, error_result, http_get

NOT_ADVICE = "Not financial advice."


# --------------------------------------------------------------------------- #
# Shared parsing helpers
# --------------------------------------------------------------------------- #
def _flatten(value: Any, pattern: str = r"[,;|\n]+") -> List[str]:
    """A list or a delimited string as a list of non-empty strings (quotes and brackets removed)."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items: List[str] = []
        for item in list(value)[:200]:
            items.extend(_flatten(item, pattern))
        return items
    text = str(value)[:2000].strip().strip("[]")
    return [part.strip().strip("'\"").strip() for part in re.split(pattern, text) if part.strip().strip("'\"").strip()]


def _unique(items: List[str]) -> List[str]:
    seen: Dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)


def _to_decimal(value: Any, name: str) -> Optional[Decimal]:
    """Parse a number from the model: 1500, "1,500", "$1.5k", "5%", "(200)" for -200. None if empty."""
    if value is None or isinstance(value, bool):
        if isinstance(value, bool):
            raise ToolError(f"{name} must be a number, not {value}.")
        return None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ToolError(f"{name} must be a finite number.")
        number = Decimal(repr(value))
    else:
        text = str(value).strip().lower()
        if not text:
            return None
        if len(text) > 60:
            raise ToolError(f"{name} is too long to be a number.")
        negative = text.startswith("(") and text.endswith(")")
        text = text.strip("()").replace("\u2212", "-")
        text = re.sub(r"[\s,_$€£¥₹]|usd|eur|gbp", "", text).rstrip("%")
        multiplier = Decimal(1)
        for suffix, factor in (("bn", 10 ** 9), ("b", 10 ** 9), ("mm", 10 ** 6), ("m", 10 ** 6), ("k", 10 ** 3)):
            if text.endswith(suffix) and text[: -len(suffix)]:
                text, multiplier = text[: -len(suffix)], Decimal(factor)
                break
        try:
            number = Decimal(text) * multiplier
        except InvalidOperation:
            raise ToolError(f"{name} must be a number, not '{value}'.") from None
        if negative:
            number = -number
    if not number.is_finite():
        raise ToolError(f"{name} must be a finite number.")
    if abs(number) > Decimal("1e15"):
        raise ToolError(f"{name} is too large (at most 1e15).")
    return number


def _parse_day(value: Any, name: str) -> Optional[date]:
    """An ISO date, or None for empty/'latest'/'today'."""
    text = str(value or "").strip().lower()
    if text in ("", "latest", "today", "now", "none"):
        return None
    try:
        day = date.fromisoformat(text[:10])
    except ValueError:
        raise ToolError(f"{name} must be a date like 2024-01-15, not '{value}'.") from None
    return day


# --------------------------------------------------------------------------- #
# Currency_Exchange_Tool
# --------------------------------------------------------------------------- #
FRANKFURTER = "https://api.frankfurter.dev/v1"
FRANKFURTER_SOURCE = "https://frankfurter.dev (European Central Bank reference rates)"
FIRST_ECB_DAY = date(1999, 1, 4)
ECB_NOTE = ("ECB reference rates, published on working days around 16:00 CET; weekends and holidays show the "
            "previous business day. Indicative mid rates, not what a bank or card charges. " + NOT_ADVICE)
CURRENCY_ALIASES = {
    "$": "USD", "US$": "USD", "DOLLAR": "USD", "US DOLLAR": "USD", "U.S. DOLLAR": "USD", "BUCK": "USD",
    "€": "EUR", "EURO": "EUR", "£": "GBP", "POUND": "GBP", "POUND STERLING": "GBP", "STERLING": "GBP",
    "BRITISH POUND": "GBP", "¥": "JPY", "YEN": "JPY", "JAPANESE YEN": "JPY", "RMB": "CNY", "YUAN": "CNY",
    "RENMINBI": "CNY", "SWISS FRANC": "CHF", "FRANC": "CHF", "₹": "INR", "RUPEE": "INR", "INDIAN RUPEE": "INR",
    "WON": "KRW", "₩": "KRW", "REAL": "BRL", "C$": "CAD", "CANADIAN DOLLAR": "CAD", "A$": "AUD",
    "AUSTRALIAN DOLLAR": "AUD", "ZLOTY": "PLN", "ZŁOTY": "PLN", "LIRA": "TRY", "RAND": "ZAR", "FORINT": "HUF",
    "KORUNA": "CZK", "BAHT": "THB", "RINGGIT": "MYR", "SHEKEL": "ILS", "LEU": "RON",
}
CRYPTO_TICKERS = {"BTC", "XBT", "ETH", "USDT", "USDC", "BNB", "SOL", "XRP", "DOGE", "ADA", "LTC", "DOT", "TRX",
                  "XMR", "SHIB", "AVAX", "LINK", "TON", "BCH", "XLM", "DAI", "UNI", "SUI", "PEPE"}
MAX_SERIES_DAYS = 3660       # ten years for up to five target currencies
MAX_SERIES_DAYS_ALL = 366    # one year when every currency is requested
CURRENCY_ACTIONS = {
    "convert": "convert", "conversion": "convert", "exchange": "convert", "latest": "latest", "rates": "latest",
    "rate": "latest", "current": "latest", "historical": "historical", "history": "historical",
    "date": "historical", "on_date": "historical", "timeseries": "timeseries", "time_series": "timeseries",
    "series": "timeseries", "range": "timeseries", "trend": "timeseries", "currencies": "currencies",
    "list": "currencies", "list_currencies": "currencies", "symbols": "currencies", "supported": "currencies",
}


def _round_money(value: Decimal) -> float:
    quantum = Decimal("0.01") if abs(value) >= 1 else Decimal("0.000001")
    return float(value.quantize(quantum, rounding=ROUND_HALF_UP))


class Currency_Exchange_Tool(BaseTool):
    tool_category = "Finance"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Currency_Exchange_Tool",
            tool_description="Converts amounts between fiat currencies and looks up exchange rates (latest, on a past "
                             "date, or a time series with min/max/% change) from the European Central Bank's "
                             "reference rates via Frankfurter, for about 30 major currencies since 1999. For "
                             "cryptocurrencies use Crypto_Price_Tool; for loan or interest math use "
                             "Financial_Calculator_Tool.",
            tool_version="1.0.0",
            input_types={
                "action": "str - 'convert' (default when to_currency is given), 'latest' (rates for a base), "
                          "'historical' (rates on `date`), 'timeseries' (from start_date to end_date, summarized) "
                          "or 'currencies' (list the supported codes).",
                "amount": "float - Amount of from_currency to convert (default 1).",
                "from_currency": "str - Base currency as an ISO code, e.g. 'USD' (default EUR for latest/"
                                 "historical/timeseries; required for convert).",
                "to_currency": "str - Target currency code, or several comma-separated: 'EUR' or 'EUR,GBP,JPY'. "
                               "Optional for latest/historical/timeseries (all currencies).",
                "date": "str - Past date YYYY-MM-DD for 'historical' or a historical 'convert' (default latest).",
                "start_date": "str - First day YYYY-MM-DD of a 'timeseries'.",
                "end_date": "str - Last day YYYY-MM-DD of a 'timeseries' (default: latest).",
            },
            output_type="dict - convert/latest/historical: {'base', 'date', 'rates': {code: rate}, 'converted': "
                        "{code: amount}, ...}; timeseries: {'series': {code: {'start', 'end', 'min', 'max', "
                        "'change_pct', ...}}}; currencies: {'currencies': {code: name}}; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(action="convert", amount=250, from_currency="USD", '
                            'to_currency="EUR,GBP")',
                 "description": "Convert 250 US dollars to euros and pounds at the latest ECB rates."},
                {"command": 'execution = tool.execute(action="historical", from_currency="EUR", to_currency="USD", '
                            'date="2024-01-15")',
                 "description": "The EUR/USD reference rate on 15 January 2024."},
                {"command": 'execution = tool.execute(action="timeseries", from_currency="GBP", to_currency="USD", '
                            'start_date="2024-01-01", end_date="2024-03-31")',
                 "description": "How GBP/USD moved in Q1 2024: start, end, min, max and % change."},
                {"command": 'execution = tool.execute(action="currencies")',
                 "description": "List the currency codes that have ECB rates."},
            ],
            user_metadata={
                "limitation": "Only the ~30 currencies the ECB publishes (no crypto, no RUB since 2022, no exotic "
                              "currencies). One rate a day, set around 16:00 CET on working days; weekends and "
                              "holidays return the previous business day, so there are no intraday rates. Rates are "
                              "indicative mid-market reference rates, not what a bank or card will charge. "
                              + NOT_ADVICE,
                "best_practice": "Use ISO codes (USD, EUR, JPY). Put several targets in one call "
                                 "(to_currency='EUR,GBP,JPY'). For a trend use 'timeseries', which returns a summary "
                                 "instead of every daily rate. Check the returned 'date': it may be the previous "
                                 "business day.",
            },
        )

    # -- helpers ------------------------------------------------------- #
    def _get(self, path: str, params: Optional[Dict[str, Any]] = None, ttl: float = 600.0) -> Any:
        try:
            return http_get(f"{FRANKFURTER}/{path}", params=params, cache_ttl=ttl)
        except ToolError as exc:
            message = str(exc)
            if "404" in message or "422" in message:
                raise ToolError(self._explain_missing(params or {})) from None
            raise

    def _currencies(self) -> Dict[str, str]:
        data = http_get(f"{FRANKFURTER}/currencies", cache_ttl=86400.0)
        if not isinstance(data, dict):
            raise ToolError("Frankfurter returned an unexpected currency list.")
        return {str(code): str(name) for code, name in data.items()}

    def _explain_missing(self, params: Dict[str, Any]) -> str:
        codes = [params.get("base", "")] + str(params.get("symbols", "")).split(",")
        codes = [code for code in codes if code]
        try:
            known = self._currencies()
        except ToolError:
            return "Frankfurter has no rates for that request (unknown currency or a date without ECB data)."
        unknown = [code for code in codes if code not in known]
        if unknown:
            return (f"The ECB publishes no rate for {', '.join(unknown)}. Supported codes: {', '.join(sorted(known))}."
                    " For crypto use Crypto_Price_Tool.")
        return (f"No ECB rates for that date. Rates exist from {FIRST_ECB_DAY} to the latest working day "
                "(published around 16:00 CET).")

    def _code(self, raw: str) -> str:
        text = re.sub(r"\s+", " ", raw.strip().strip("'\"").upper())
        if text in CURRENCY_ALIASES:
            return CURRENCY_ALIASES[text]
        if text.endswith("S") and text[:-1] in CURRENCY_ALIASES:  # "dollars", "euros"
            return CURRENCY_ALIASES[text[:-1]]
        if text in CRYPTO_TICKERS:
            raise ToolError(f"{text} is a cryptocurrency; ECB rates cover only fiat currencies. Use Crypto_Price_Tool.")
        if re.fullmatch(r"[A-Z]{3}", text):
            return text
        if not text or len(text) > 40:
            raise ToolError(f"'{raw}' is not a currency. Use a three-letter ISO code such as USD, EUR or JPY.")
        known = self._currencies()
        for code, name in known.items():
            if name.upper() == text:
                return code
        matches = [code for code, name in known.items() if text in name.upper()]
        if len(matches) == 1:
            return matches[0]
        hint = f" It could be {', '.join(f'{c} ({known[c]})' for c in matches[:6])}." if matches else ""
        raise ToolError(f"Unknown currency '{raw}'. Use a three-letter ISO code such as USD, EUR or JPY.{hint}")

    def _codes(self, value: Any) -> List[str]:
        chunks = _flatten(value, r"[,;|/+\n]+")
        parts: List[str] = []
        for chunk in chunks:
            words = chunk.split()
            if len(words) > 1 and all(re.fullmatch(r"[A-Za-z]{3}", w) for w in words) \
                    and chunk.upper() not in CURRENCY_ALIASES:
                parts.extend(words)
            else:
                parts.append(chunk)
        if len(parts) > 40:
            raise ToolError("Give at most 40 currencies.")
        return _unique([self._code(part) for part in parts])

    @staticmethod
    def _check_day(day: Optional[date], name: str) -> None:
        if day is None:
            return
        if day < FIRST_ECB_DAY:
            raise ToolError(f"{name} {day} is before {FIRST_ECB_DAY}, when ECB reference rates start.")
        if day > datetime.now(timezone.utc).date() + timedelta(days=1):
            raise ToolError(f"{name} {day} is in the future; rates exist only up to the latest working day.")

    # -- actions ------------------------------------------------------- #
    def _rates(self, action: str, amount: Decimal, base: str, targets: List[str], day: Optional[date],
               requested: str) -> Dict[str, Any]:
        others = [code for code in targets if code != base]
        if targets and not others:
            rates: Dict[str, Any] = {}
            result_day = str(day) if day else "latest"
        else:
            params: Dict[str, Any] = {"base": base}
            if others:
                params["symbols"] = ",".join(others)
            data = self._get(str(day) if day else "latest", params, ttl=86400.0 if day else 600.0)
            rates = dict(data.get("rates") or {})
            result_day = str(data.get("date") or day or "")
        if base in targets:
            rates[base] = 1.0
        if targets:
            rates = {code: rates[code] for code in targets if code in rates}
        result: Dict[str, Any] = {"action": action, "base": base, "date": result_day}
        if action == "convert" or amount != 1:
            result["amount"] = float(amount)
            result["converted"] = {code: _round_money(Decimal(str(rate)) * amount) for code, rate in rates.items()}
        result["rates"] = rates
        if action == "convert":
            result["inverse_rates"] = {code: float(f"{1 / rate:.6g}") for code, rate in rates.items() if rate}
            if result.get("converted"):
                first = next(iter(result["converted"]))
                result["summary"] = (f"{float(amount):,.2f} {base} = {result['converted'][first]:,} {first} "
                                     f"(rate {rates[first]}, {result_day})")
        if day and result_day and result_day != str(day) and result_day != "latest":
            result["date_note"] = (f"No ECB rates were published on {day} (weekend or holiday); these are from "
                                   f"{result_day}, the previous business day.")
        if requested:
            result["requested_date"] = requested
        result["note"] = ECB_NOTE
        result["source"] = FRANKFURTER_SOURCE
        return result

    def _timeseries(self, base: str, targets: List[str], start: date, end: Optional[date]) -> Dict[str, Any]:
        last = end or datetime.now(timezone.utc).date()
        if last < start:
            raise ToolError("end_date is before start_date.")
        others = [code for code in targets if code != base]
        if targets and not others:
            raise ToolError("Give a target currency different from the base, e.g. to_currency='USD'.")
        span = (last - start).days
        limit = MAX_SERIES_DAYS if others and len(others) <= 5 else MAX_SERIES_DAYS_ALL
        if span > limit:
            raise ToolError(f"That range is {span} days; the limit is {limit} days"
                            + (" for up to five target currencies." if limit == MAX_SERIES_DAYS
                               else " without to_currency (or with more than five targets). Name the target "
                                    "currencies to get up to ten years."))
        params: Dict[str, Any] = {"base": base}
        if others:
            params["symbols"] = ",".join(others)
        path = f"{start}..{end or ''}"
        data = self._get(path, params, ttl=86400.0 if end else 600.0)
        by_day = data.get("rates") or {}
        if not isinstance(by_day, dict) or not by_day:
            raise ToolError("Frankfurter returned no rates for that range.")
        days = sorted(by_day)
        codes = others or sorted({code for values in by_day.values() for code in values})
        series: Dict[str, Any] = {}
        for code in codes:
            points = [(d, float(by_day[d][code])) for d in days if code in by_day[d]]
            if not points:
                continue
            first, final = points[0], points[-1]
            low = min(points, key=lambda p: p[1])
            high = max(points, key=lambda p: p[1])
            entry: Dict[str, Any] = {
                "start": {"date": first[0], "rate": first[1]},
                "end": {"date": final[0], "rate": final[1]},
                "min": {"date": low[0], "rate": low[1]},
                "max": {"date": high[0], "rate": high[1]},
                "change_pct": round((final[1] - first[1]) / first[1] * 100, 3) if first[1] else None,
                "mean": float(f"{sum(p[1] for p in points) / len(points):.6g}"),
                "points": len(points),
            }
            if len(codes) <= 3:
                step = max(1, math.ceil(len(points) / 12))
                samples = points[::step]
                if samples[-1] != final:
                    samples.append(final)
                entry["samples"] = [[d, r] for d, r in samples]
            series[code] = entry
        return {"action": "timeseries", "base": base, "start_date": data.get("start_date", days[0]),
                "end_date": data.get("end_date", days[-1]), "series": series,
                "note": "Rates are per 1 unit of the base currency, one per ECB working day. " + ECB_NOTE,
                "source": FRANKFURTER_SOURCE}

    def execute(self, action: str = "", amount: Any = 1, from_currency: str = "", to_currency: Any = "",
                date: str = "", start_date: str = "", end_date: str = "") -> Dict[str, Any]:
        try:
            key = re.sub(r"[\s-]+", "_", str(action or "").strip().lower())
            if not key:
                key = "timeseries" if start_date else ("convert" if to_currency and from_currency else "latest")
            if key not in CURRENCY_ACTIONS:
                return error_result(f"Unknown action '{action}'. Use one of: convert, latest, historical, "
                                    "timeseries, currencies.")
            key = CURRENCY_ACTIONS[key]
            if key == "currencies":
                currencies = self._currencies()
                return {"action": "currencies", "count": len(currencies), "currencies": currencies,
                        "note": "Only currencies with ECB reference rates; no crypto (use Crypto_Price_Tool).",
                        "source": FRANKFURTER_SOURCE}
            value = _to_decimal(amount, "amount")
            value = Decimal(1) if value is None else value
            if value < 0:
                return error_result("amount cannot be negative.")
            bases = self._codes(from_currency) if from_currency else []
            if len(bases) > 1:
                return error_result("Give one from_currency (the base), and the others in to_currency.")
            targets = self._codes(to_currency) if to_currency else []
            if key == "timeseries":
                start = _parse_day(start_date, "start_date")
                if start is None:
                    return error_result("A timeseries needs start_date (YYYY-MM-DD), e.g. start_date='2024-01-01'.")
                end = _parse_day(end_date, "end_date")
                self._check_day(start, "start_date")
                self._check_day(end, "end_date")
                return self._timeseries(bases[0] if bases else "EUR", targets, start, end)
            day = _parse_day(date, "date")
            self._check_day(day, "date")
            if key == "historical" and day is None:
                return error_result("A historical lookup needs date (YYYY-MM-DD), e.g. date='2024-01-15'.")
            if key == "convert":
                if not bases or not targets:
                    return error_result("To convert, give from_currency and to_currency, e.g. amount=100, "
                                        "from_currency='USD', to_currency='EUR'.")
            base = bases[0] if bases else "EUR"
            return self._rates(key, value, base, targets, day, str(date or "").strip() if day else "")
        except ToolError as exc:
            return error_result(str(exc))


# --------------------------------------------------------------------------- #
# Crypto_Price_Tool
# --------------------------------------------------------------------------- #
COINGECKO = "https://api.coingecko.com/api/v3"
COINGECKO_SOURCE = "https://www.coingecko.com (CoinGecko public API)"
PRICE_TTL = 60.0
SEARCH_TTL = 3600.0
MAX_COINS = 25
MAX_VS = 5
MAX_SEARCHES = 3
RATE_LIMIT_MESSAGE = ("CoinGecko's free public API is rate limiting this server (it allows roughly 5-30 calls a "
                      "minute). Wait a minute and try again with fewer coins in one call; the server admin can set "
                      "COINGECKO_API_KEY (a free CoinGecko demo key) to raise the limit.")
COMMON_COINS = {
    "btc": "bitcoin", "xbt": "bitcoin", "eth": "ethereum", "ether": "ethereum", "usdt": "tether",
    "bnb": "binancecoin", "sol": "solana", "xrp": "ripple", "usdc": "usd-coin", "ada": "cardano",
    "doge": "dogecoin", "trx": "tron", "ton": "the-open-network", "dot": "polkadot", "avax": "avalanche-2",
    "link": "chainlink", "ltc": "litecoin", "bch": "bitcoin-cash", "xlm": "stellar", "xmr": "monero",
    "atom": "cosmos", "shib": "shiba-inu", "dai": "dai", "uni": "uniswap", "etc": "ethereum-classic",
    "near": "near", "apt": "aptos", "arb": "arbitrum", "op": "optimism", "fil": "filecoin", "sui": "sui",
    "pepe": "pepe", "hbar": "hedera-hashgraph", "icp": "internet-computer", "algo": "algorand",
    "pol": "polygon-ecosystem-token", "wbtc": "wrapped-bitcoin", "polkadot": "polkadot", "avalanche": "avalanche-2",
    "xrp ledger": "ripple", "binance coin": "binancecoin", "bnb coin": "binancecoin", "toncoin": "the-open-network",
    "usd coin": "usd-coin", "hedera": "hedera-hashgraph", "internet computer": "internet-computer",
    "shiba inu": "shiba-inu", "wrapped bitcoin": "wrapped-bitcoin",
}
VS_ALIASES = {"$": "usd", "€": "eur", "£": "gbp", "¥": "jpy", "dollar": "usd", "dollars": "usd", "euro": "eur",
              "euros": "eur", "bitcoin": "btc", "ether": "eth", "ethereum": "eth"}
CRYPTO_ACTIONS = {"price": "price", "prices": "price", "quote": "price", "simple": "price", "search": "search",
                  "lookup": "search", "find": "search", "history": "history", "chart": "history",
                  "market_chart": "history", "historical": "history", "top": "top", "markets": "top",
                  "top_coins": "top", "ranking": "top"}
SLUG = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,80}$")


class _CoinNotFound(ToolError):
    pass


def _iso(ms: Any, with_time: bool = True) -> str:
    try:
        moment = datetime.fromtimestamp(float(ms) / (1000 if float(ms) > 1e11 else 1), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return moment.strftime("%Y-%m-%dT%H:%MZ" if with_time else "%Y-%m-%d")


def _sig(value: Any, digits: int = 8) -> Any:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return float(f"{number:.{digits}g}")


def _big(value: Any) -> Any:
    number = _sig(value, 15)
    return None if number is None else int(round(number))


class Crypto_Price_Tool(BaseTool):
    tool_category = "Finance"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Crypto_Price_Tool",
            tool_description="Current cryptocurrency prices with market cap, 24 h volume and 24 h change, price "
                             "history over N days (summarized: start, end, min, max, % change), the top coins by "
                             "market cap, and name/symbol-to-id search, from CoinGecko's free public API. For fiat "
                             "exchange rates (USD/EUR...) use Currency_Exchange_Tool.",
            tool_version="1.0.0",
            input_types={
                "action": "str - 'price' (default), 'history' (one coin over `days`), 'top' (largest coins by "
                          "market cap) or 'search' (find CoinGecko ids for a name or symbol).",
                "coins": "str - Coins as CoinGecko ids, names or symbols, comma-separated, e.g. 'bitcoin,ETH,solana' "
                         "(at most 25). For 'history' one coin; for 'search' the text to look up.",
                "vs_currencies": "str - Quote currencies, comma-separated, e.g. 'usd' (default) or 'usd,eur,btc' "
                                 "(at most 5). 'history' and 'top' use the first.",
                "days": "int - Days of history for 'history': 1 to 365 (default 30).",
                "limit": "int - Number of coins for 'top' (default 10, at most 50) or results for 'search' "
                         "(default 10, at most 25).",
            },
            output_type="dict - price: {'coins': [{'id', 'symbol', 'usd': {'price', 'market_cap', 'volume_24h', "
                        "'change_24h_pct'}, 'last_updated'}], 'warnings'}; history: {'summary': {...}, 'samples': "
                        "[[time, price]]}; top: {'coins': [...]}; search: {'results': [...]}; {'error': ...} on "
                        "failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(coins="bitcoin,ethereum", vs_currencies="usd,eur")',
                 "description": "Bitcoin and Ether prices in USD and EUR with market cap and 24 h change."},
                {"command": 'execution = tool.execute(action="history", coins="solana", days=90)',
                 "description": "How Solana's USD price moved over the last 90 days."},
                {"command": 'execution = tool.execute(action="top", limit=10)',
                 "description": "The ten largest cryptocurrencies by market cap."},
                {"command": 'execution = tool.execute(action="search", coins="UNI")',
                 "description": "Find the CoinGecko ids of coins called or ticker-named UNI."},
            ],
            user_metadata={
                "limitation": "CoinGecko's public API is rate limited (roughly 5-30 calls a minute for the whole "
                              "server), so a call can fail with a rate-limit message; results are cached for 60 s "
                              "and may be up to a few minutes old. History is limited to the past 365 days and is "
                              "returned as a summary plus about 12 sample points, not every data point. Ticker "
                              "symbols are ambiguous (many tokens share one); check 'resolved' and 'warnings'. "
                              "Crypto prices are volatile. " + NOT_ADVICE,
                "best_practice": "Put all coins in one call instead of one call per coin. Prefer CoinGecko ids "
                                 "('bitcoin', 'ethereum', 'the-open-network'); if a symbol is ambiguous use "
                                 "action='search' first and pass the id. Use Currency_Exchange_Tool to convert "
                                 "fiat amounts.",
            },
        )

    # -- requests ------------------------------------------------------ #
    @staticmethod
    def _headers() -> Optional[Dict[str, str]]:
        key = os.getenv("COINGECKO_API_KEY", "").strip()
        return {"x-cg-demo-api-key": key} if key else None

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None, ttl: float = PRICE_TTL) -> Any:
        try:
            return http_get(f"{COINGECKO}/{path}", params=params, headers=self._headers(), cache_ttl=ttl)
        except ToolError as exc:
            message = str(exc)
            if "429" in message:
                raise ToolError(RATE_LIMIT_MESSAGE) from None
            if "404" in message:
                raise _CoinNotFound(message) from None
            if "401" in message or "403" in message:
                raise ToolError("CoinGecko refused the request (" + message + "). Its public API sometimes blocks "
                                "shared server addresses or limits an endpoint; try again later, or set "
                                "COINGECKO_API_KEY (a free demo key).") from None
            raise

    def _search(self, query: str) -> List[Dict[str, Any]]:
        data = self._get("search", {"query": query}, ttl=SEARCH_TTL)
        coins = data.get("coins") if isinstance(data, dict) else None
        return [c for c in (coins or []) if isinstance(c, dict) and c.get("id")]

    @staticmethod
    def _pick(token: str, coins: List[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """The best search hit for ``token`` and a warning when the choice is a guess or ambiguous."""
        low = token.lower()

        def rank(coin: Dict[str, Any]) -> int:
            return coin.get("market_cap_rank") or 10 ** 9

        exact = [c for c in coins if c["id"] == low or str(c.get("name", "")).lower() == low]
        by_symbol = sorted((c for c in coins if str(c.get("symbol", "")).lower() == low), key=rank)
        if exact and not (token.isupper() and by_symbol):
            return sorted(exact, key=rank)[0], None
        if by_symbol:
            chosen = by_symbol[0]
            if len(by_symbol) > 1:
                others = ", ".join(f"{c['id']} (#{c.get('market_cap_rank') or '-'})" for c in by_symbol[1:5])
                return chosen, (f"Symbol {token.upper()} is ambiguous: used {chosen['id']} (market cap rank "
                                f"#{chosen.get('market_cap_rank') or '-'}); others with that symbol: {others}. "
                                "Pass a CoinGecko id to choose another.")
            return chosen, None
        if coins:
            chosen = coins[0]
            return chosen, (f"No coin is named exactly '{token}'; used the closest search match {chosen['id']} "
                            f"({chosen.get('name')}, {str(chosen.get('symbol', '')).upper()}).")
        return None, None

    @staticmethod
    def _tokens(value: Any) -> List[str]:
        tokens: List[str] = []
        for chunk in _flatten(value):
            words = chunk.split()
            if len(words) > 1 and (all(re.fullmatch(r"[A-Z0-9]{2,8}", w) for w in words)
                                   or all(w.lower() in COMMON_COINS for w in words)) \
                    and chunk.lower() not in COMMON_COINS:
                tokens.extend(words)
            else:
                tokens.append(chunk)
        return _unique([t for t in tokens if len(t) <= 80])

    @staticmethod
    def _guess(token: str) -> Tuple[Optional[str], bool]:
        """(id guess, is_known): a known symbol, a slug to try directly, or None when it must be searched."""
        low = re.sub(r"\s+", " ", token.lower()).strip()
        if low in COMMON_COINS:
            return COMMON_COINS[low], True
        if token.isupper() and re.fullmatch(r"[A-Z0-9]{2,8}", token):
            return None, False  # a ticker symbol: search for it
        slug = low.replace(" ", "-")
        return (slug, False) if SLUG.match(slug) else (None, False)

    def _resolve_by_search(self, token: str, resolved: Dict[str, str], warnings: List[str],
                           unresolved: List[str]) -> Optional[str]:
        coins = self._search(token)
        chosen, warning = self._pick(token, coins)
        if warning:
            warnings.append(warning)
        if not chosen:
            unresolved.append(token)
            return None
        resolved[token] = chosen["id"]
        return chosen["id"]

    def _vs(self, value: Any) -> List[str]:
        codes = [VS_ALIASES.get(v.lower(), v.lower()) for v in _flatten(value or "usd", r"[,;|/\s]+")]
        codes = _unique([c for c in codes if re.fullmatch(r"[a-z0-9]{2,10}", c)])
        if not codes:
            raise ToolError("vs_currencies must be currency codes such as 'usd' or 'usd,eur'.")
        return codes[:MAX_VS]

    # -- actions ------------------------------------------------------- #
    def _price(self, tokens: List[str], vs: List[str]) -> Dict[str, Any]:
        resolved: Dict[str, str] = {}
        warnings: List[str] = []
        unresolved: List[str] = []
        to_search: List[str] = []
        guesses: Dict[str, str] = {}
        for token in tokens:
            guess, known = self._guess(token)
            if guess is None:
                to_search.append(token)
            elif known:
                resolved[token] = guess
            else:
                guesses[token] = guess
        params = {"vs_currencies": ",".join(vs), "include_market_cap": "true", "include_24hr_vol": "true",
                  "include_24hr_change": "true", "include_last_updated_at": "true"}
        data: Dict[str, Any] = {}
        first_ids = _unique(list(resolved.values()) + list(guesses.values()))
        if first_ids:
            data = self._get("simple/price", {"ids": ",".join(first_ids), **params}) or {}
        for token, guess in guesses.items():
            if guess in data:
                resolved[token] = guess
            else:
                to_search.append(token)
        searches = 0
        for token in to_search:
            if searches >= MAX_SEARCHES:
                unresolved.append(token)
                continue
            searches += 1
            try:
                self._resolve_by_search(token, resolved, warnings, unresolved)
            except ToolError as exc:
                warnings.append(f"Could not look up '{token}': {exc}")
                unresolved.append(token)
                break
        missing = _unique([cid for cid in resolved.values() if cid not in data])
        if missing:
            try:
                data.update(self._get("simple/price", {"ids": ",".join(missing), **params}) or {})
            except ToolError as exc:
                if not data:
                    raise
                warnings.append(f"Some prices could not be fetched: {exc}")
        if searches >= MAX_SEARCHES and len(to_search) > MAX_SEARCHES:
            warnings.append(f"Only {MAX_SEARCHES} names or symbols are looked up per call to respect CoinGecko's "
                            "rate limit; pass CoinGecko ids for the rest.")
        coins: List[Dict[str, Any]] = []
        for token in tokens:
            cid = resolved.get(token)
            if not cid:
                continue
            values = data.get(cid)
            if values is None:
                unresolved.append(token)
                continue
            entry: Dict[str, Any] = {"id": cid, "query": token}
            for cur in vs:
                if cur not in values:
                    continue
                entry[cur] = {"price": _sig(values.get(cur)),
                              "market_cap": _big(values.get(f"{cur}_market_cap")),
                              "volume_24h": _big(values.get(f"{cur}_24h_vol")),
                              "change_24h_pct": None if values.get(f"{cur}_24h_change") is None
                              else round(float(values[f"{cur}_24h_change"]), 2)}
            missing_vs = [cur for cur in vs if cur not in values]
            if missing_vs and len(missing_vs) == len(vs):
                warnings.append(f"CoinGecko returned no {', '.join(missing_vs)} price for {cid}; check the "
                                "currency codes (e.g. usd, eur, gbp, jpy, btc, eth).")
            if values.get("last_updated_at"):
                entry["last_updated"] = _iso(values["last_updated_at"])
            coins.append(entry)
        if not coins:
            raise ToolError(f"CoinGecko found no coin for {', '.join(tokens)}. Use action='search' to find the "
                            "CoinGecko id (e.g. 'bitcoin', 'ethereum').")
        result: Dict[str, Any] = {"action": "price", "vs_currencies": vs, "coins": coins,
                                  "resolved": {t: resolved[t] for t in tokens if t in resolved and t != resolved[t]}}
        unresolved = _unique([t for t in unresolved if t not in resolved or resolved[t] not in data])
        if unresolved:
            result["not_found"] = unresolved
        if warnings:
            result["warnings"] = _unique(warnings)
        result["note"] = "Prices may be cached for up to 60 s. " + NOT_ADVICE
        result["source"] = COINGECKO_SOURCE
        return result

    def _history(self, token: str, vs: str, days: int) -> Dict[str, Any]:
        warnings: List[str] = []
        guess, _ = self._guess(token)
        params = {"vs_currency": vs, "days": str(days)}
        chart = None
        cid = guess
        if guess:
            try:
                chart = self._get(f"coins/{guess}/market_chart", params)
            except _CoinNotFound:
                chart = None
        if chart is None:
            resolved: Dict[str, str] = {}
            unresolved: List[str] = []
            cid = self._resolve_by_search(token, resolved, warnings, unresolved)
            if not cid:
                raise ToolError(f"CoinGecko found no coin for '{token}'. Use action='search' to find its id.")
            try:
                chart = self._get(f"coins/{cid}/market_chart", params)
            except _CoinNotFound:
                raise ToolError(f"CoinGecko has no price history for {cid}.") from None
        prices = [p for p in (chart.get("prices") or []) if isinstance(p, list) and len(p) == 2 and p[1] is not None]
        if not prices:
            raise ToolError(f"CoinGecko returned no {vs} prices for {cid}; check vs_currencies.")
        first, last = prices[0], prices[-1]
        low = min(prices, key=lambda p: p[1])
        high = max(prices, key=lambda p: p[1])

        def point(p: List[Any]) -> Dict[str, Any]:
            return {"time": _iso(p[0]), "price": _sig(p[1])}

        summary: Dict[str, Any] = {
            "start": point(first), "end": point(last), "min": point(low), "max": point(high),
            "change_pct": round((last[1] - first[1]) / first[1] * 100, 2) if first[1] else None,
            "points": len(prices),
            "granularity": "about 5-minute" if days <= 1 else ("hourly" if days <= 90 else "daily"),
        }
        caps = chart.get("market_caps") or []
        volumes = chart.get("total_volumes") or []
        if caps and isinstance(caps[-1], list):
            summary["market_cap_end"] = _big(caps[-1][1])
        if volumes and isinstance(volumes[-1], list):
            summary["volume_24h_end"] = _big(volumes[-1][1])
        step = max(1, math.ceil(len(prices) / 12))
        samples = prices[::step]
        if samples[-1] is not last:
            samples.append(last)
        result: Dict[str, Any] = {"action": "history", "id": cid, "vs_currency": vs, "days": days,
                                  "summary": summary, "samples": [[_iso(p[0]), _sig(p[1])] for p in samples]}
        if token != cid:
            result["resolved"] = {token: cid}
        if warnings:
            result["warnings"] = warnings
        result["note"] = "Times are UTC. " + NOT_ADVICE
        result["source"] = COINGECKO_SOURCE
        return result

    def _top(self, vs: str, limit: int) -> Dict[str, Any]:
        rows = self._get("coins/markets", {"vs_currency": vs, "order": "market_cap_desc", "per_page": limit,
                                           "page": 1, "sparkline": "false", "price_change_percentage": "24h,7d"})
        if not isinstance(rows, list):
            raise ToolError("CoinGecko returned an unexpected market list.")
        coins = []
        for row in rows[:limit]:
            if not isinstance(row, dict):
                continue
            change_7d = row.get("price_change_percentage_7d_in_currency")
            change_24h = row.get("price_change_percentage_24h_in_currency", row.get("price_change_percentage_24h"))
            coins.append({"rank": row.get("market_cap_rank"), "id": row.get("id"),
                          "symbol": str(row.get("symbol") or "").upper(), "name": row.get("name"),
                          "price": _sig(row.get("current_price")), "market_cap": _big(row.get("market_cap")),
                          "volume_24h": _big(row.get("total_volume")),
                          "change_24h_pct": None if change_24h is None else round(float(change_24h), 2),
                          "change_7d_pct": None if change_7d is None else round(float(change_7d), 2)})
        return {"action": "top", "vs_currency": vs, "count": len(coins), "coins": coins,
                "note": "Ranked by market cap; cached for up to 60 s. " + NOT_ADVICE, "source": COINGECKO_SOURCE}

    def _search_action(self, query: str, limit: int) -> Dict[str, Any]:
        coins = self._search(query)
        results = [{"id": c["id"], "name": c.get("name"), "symbol": str(c.get("symbol") or "").upper(),
                    "market_cap_rank": c.get("market_cap_rank")} for c in coins[:limit]]
        result: Dict[str, Any] = {"action": "search", "query": query, "results": results,
                                  "source": COINGECKO_SOURCE}
        same_symbol = [c for c in coins if str(c.get("symbol", "")).lower() == query.lower()]
        if len(same_symbol) > 1:
            result["warning"] = (f"{len(same_symbol)} coins use the symbol {query.upper()}: "
                                 + ", ".join(c["id"] for c in same_symbol[:8]) + ". Pass the id you mean.")
        if not results:
            result["note"] = "No coins matched; try the full name or another spelling."
        return result

    def execute(self, action: str = "price", coins: Any = "", vs_currencies: Any = "usd", days: Any = 30,
                limit: Any = 10) -> Dict[str, Any]:
        try:
            key = re.sub(r"[\s-]+", "_", str(action or "price").strip().lower())
            if key not in CRYPTO_ACTIONS:
                return error_result(f"Unknown action '{action}'. Use one of: price, history, top, search.")
            key = CRYPTO_ACTIONS[key]
            vs = self._vs(vs_currencies)
            try:
                count = int(float(limit)) if str(limit).strip() else 10
            except (TypeError, ValueError):
                return error_result(f"limit must be a whole number, not '{limit}'.")
            if key == "top":
                return self._top(vs[0], max(1, min(count, 50)))
            tokens = self._tokens(coins)
            if not tokens:
                return error_result("Give coins, e.g. coins='bitcoin' or coins='bitcoin,ETH,solana'.")
            if key == "search":
                return self._search_action(" ".join(_flatten(coins))[:80], max(1, min(count, 25)))
            if key == "history":
                text = str(days).strip().lower()
                capped = text == "max"
                try:
                    number = 365 if capped else int(float(re.sub(r"\s*d(ays?)?$", "", text) or 30))
                except ValueError:
                    return error_result(f"days must be a number from 1 to 365, not '{days}'.")
                if number > 365:
                    capped = True
                result = self._history(tokens[0], vs[0], max(1, min(number, 365)))
                notes = []
                if capped:
                    notes.append("CoinGecko's public API serves at most the past 365 days, so days was set to 365.")
                if len(tokens) > 1:
                    notes.append(f"History covers one coin per call; showing {tokens[0]} only.")
                if notes:
                    result["warnings"] = notes + result.get("warnings", [])
                return result
            if len(tokens) > MAX_COINS:
                return error_result(f"Give at most {MAX_COINS} coins per call.")
            return self._price(tokens, vs)
        except ToolError as exc:
            return error_result(str(exc))


# --------------------------------------------------------------------------- #
# Financial_Calculator_Tool
# --------------------------------------------------------------------------- #
CENT = Decimal("0.01")
CALCULATIONS = {
    "loan": "loan", "loan_payment": "loan", "mortgage": "loan", "amortization": "loan", "amortisation": "loan",
    "payment": "loan", "future_value": "future_value", "fv": "future_value", "compound_interest": "future_value",
    "compound": "future_value", "investment": "future_value", "present_value": "present_value",
    "pv": "present_value", "discount": "present_value", "npv": "npv", "net_present_value": "npv", "irr": "irr",
    "internal_rate_of_return": "irr", "cagr": "cagr", "growth_rate": "cagr", "roi": "roi",
    "return_on_investment": "roi", "break_even": "break_even", "breakeven": "break_even",
    "break_even_point": "break_even", "depreciation": "depreciation", "inflation": "inflation",
    "inflation_adjustment": "inflation", "real_value": "inflation", "purchasing_power": "inflation",
    "savings_goal": "savings_goal", "savings": "savings_goal", "goal": "savings_goal",
    "required_contribution": "savings_goal", "sinking_fund": "savings_goal",
}
FREQUENCIES = {"annually": 1, "annual": 1, "yearly": 1, "year": 1, "semiannually": 2, "semiannual": 2,
               "semi_annually": 2, "semi_annual": 2, "half_yearly": 2, "quarterly": 4, "quarter": 4, "monthly": 12,
               "month": 12, "semimonthly": 24, "semi_monthly": 24, "biweekly": 26, "fortnightly": 26,
               "weekly": 52, "week": 52, "daily": 365, "day": 365}
FREQUENCY_NAMES = {1: "year", 2: "half-year", 4: "quarter", 12: "month", 24: "half-month", 26: "two weeks",
                   52: "week", 365: "day"}
Frequency = Union[int, str]


def _money(value: Decimal) -> float:
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _pct(fraction: Decimal, places: int = 4) -> float:
    return float((fraction * 100).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


def _frequency(value: Any, name: str, allow_continuous: bool) -> Optional[Frequency]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    text = re.sub(r"[\s-]+", "_", str(value).strip().lower())
    if text in ("continuous", "continuously", "continual"):
        if not allow_continuous:
            raise ToolError(f"{name} cannot be continuous; give a number of payments per year such as 12.")
        return "continuous"
    if text in FREQUENCIES:
        return FREQUENCIES[text]
    try:
        number = int(float(text))
    except ValueError:
        raise ToolError(f"{name} must be a frequency such as 'monthly', 'quarterly', 'annually', 'daily'"
                        f"{', continuous' if allow_continuous else ''} or a number per year, not '{value}'.") from None
    if not 1 <= number <= 365:
        raise ToolError(f"{name} must be between 1 and 365 times a year.")
    return number


def _growth(rate: Decimal, compounding: Frequency, years: Decimal) -> Decimal:
    """(1 + r/m)^(m·t), or e^(r·t) for continuous compounding."""
    if compounding == "continuous":
        return (rate * years).exp()
    m = Decimal(compounding)
    base = 1 + rate / m
    if base <= 0:
        raise ToolError("The rate per period must be above -100%.")
    exponent = m * years
    return base ** int(exponent) if exponent == exponent.to_integral_value() else base ** exponent


def _period_rate(rate: Decimal, compounding: Frequency, periods: int) -> Decimal:
    """The effective rate per payment period when compounding and payment frequencies differ."""
    if compounding == "continuous":
        return (rate / Decimal(periods)).exp() - 1
    if compounding == periods:
        return rate / Decimal(periods)
    base = 1 + rate / Decimal(compounding)
    if base <= 0:
        raise ToolError("The rate per period must be above -100%.")
    return base ** (Decimal(compounding) / Decimal(periods)) - 1


def _annuity_fv_factor(i: Decimal, n: int, beginning: bool) -> Decimal:
    """Future value of 1 paid per period for n periods: ((1+i)^n − 1)/i, times (1+i) for payments in advance."""
    if n <= 0:
        return Decimal(0)
    factor = Decimal(n) if i == 0 else ((1 + i) ** n - 1) / i
    return factor * (1 + i) if beginning else factor


def _annuity_pv_factor(i: Decimal, n: int, beginning: bool) -> Decimal:
    if n <= 0:
        return Decimal(0)
    factor = Decimal(n) if i == 0 else (1 - (1 + i) ** -n) / i
    return factor * (1 + i) if beginning else factor


def _npv(rate: float, flows: List[float]) -> float:
    total = 0.0
    base = 1.0 + rate
    for t, flow in enumerate(flows):
        total += flow / base ** t
    return total


def _irr_roots(flows: List[float]) -> List[float]:
    """Every rate in (-99%, 1000%] where NPV changes sign, found by a grid scan, bisection and a Newton polish."""
    grid = [-0.99 + 0.01 * k for k in range(199)] + [1.0 + 0.05 * k for k in range(181)]
    values: List[Tuple[float, float]] = []
    for rate in grid:
        try:
            values.append((rate, _npv(rate, flows)))
        except (OverflowError, ZeroDivisionError):
            continue
    roots: List[float] = []
    for (r0, v0), (r1, v1) in zip(values, values[1:], strict=False):
        if v0 == 0:
            roots.append(r0)
            continue
        if (v0 < 0) == (v1 < 0):
            continue
        low, high, f_low = r0, r1, v0
        for _ in range(200):
            mid = (low + high) / 2
            f_mid = _npv(mid, flows)
            if f_mid == 0 or high - low < 1e-13:
                low = high = mid
                break
            if (f_mid < 0) == (f_low < 0):
                low, f_low = mid, f_mid
            else:
                high = mid
        root = (low + high) / 2
        for _ in range(5):  # Newton polish, kept only while it stays inside the bracket
            derivative = sum(-t * flow / (1 + root) ** (t + 1) for t, flow in enumerate(flows))
            if derivative == 0:
                break
            step = root - _npv(root, flows) / derivative
            if not r0 <= step <= r1:
                break
            root = step
        roots.append(root)
    if values and values[-1][1] == 0:
        roots.append(values[-1][0])
    deduped: List[float] = []
    for root in sorted(roots):
        if not deduped or abs(root - deduped[-1]) > 1e-7:
            deduped.append(root)
    return deduped


def _sign_changes(flows: List[float]) -> int:
    signs = [flow > 0 for flow in flows if flow != 0]
    return sum(1 for a, b in zip(signs, signs[1:], strict=False) if a != b)


class Financial_Calculator_Tool(BaseTool):
    tool_category = "Finance"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Financial_Calculator_Tool",
            tool_description="Exact personal-finance and corporate-finance calculations, done locally with decimal "
                             "arithmetic and returned with the formula used: loan/mortgage payments and amortization "
                             "(with extra payments), compound interest and future value with regular contributions, "
                             "present value, NPV, IRR, CAGR, ROI, break-even point, depreciation schedules, inflation "
                             "adjustment and the monthly saving needed for a goal. Use it instead of writing Python "
                             "for these formulas; it needs no network. For exchange rates use Currency_Exchange_Tool.",
            tool_version="1.0.0",
            input_types={
                "calculation": "str - One of: loan (alias mortgage/amortization), future_value (alias "
                               "compound_interest), present_value, npv, irr, cagr, roi, break_even, depreciation, "
                               "inflation, savings_goal.",
                "principal": "float - Loan amount (loan); starting balance (future_value, savings_goal); amount to "
                             "adjust (inflation).",
                "annual_rate": "float - Yearly rate in PERCENT, e.g. 6.5 for 6.5%: interest (loan, future_value, "
                               "savings_goal), discount rate per period (present_value, npv), inflation rate "
                               "(inflation).",
                "years": "float - Term or horizon in years: loan term, investment period, CAGR/ROI holding period, "
                         "useful life (depreciation, whole years).",
                "periods_per_year": "int - Payments or contributions per year (default 12 for loan and "
                                    "savings_goal; 12 for future_value with a contribution, else 1).",
                "compounding": "str - Compounding frequency: 'annually', 'semiannually', 'quarterly', 'monthly', "
                               "'daily', 'continuous' or a number per year (default: same as periods_per_year).",
                "contribution": "float - Regular deposit per period (future_value) or regular payment received per "
                                "period (present_value).",
                "timing": "str - 'end' (default, ordinary annuity) or 'beginning' (annuity due) of each period.",
                "extra_payment": "float - Extra principal paid with every loan payment (loan).",
                "cash_flows": "list[float] - Cash flows per period starting at time 0, e.g. [-10000, 3000, 4200, "
                              "6800] (npv, irr).",
                "initial_value": "float - Starting value or cost (cagr, roi) or the asset's cost (depreciation).",
                "final_value": "float - Ending value (cagr, roi) or the future amount to discount (present_value).",
                "target_amount": "float - Savings target (savings_goal) or target profit (break_even, optional).",
                "fixed_costs": "float - Fixed costs for the period (break_even).",
                "price_per_unit": "float - Selling price per unit (break_even).",
                "variable_cost_per_unit": "float - Variable cost per unit (break_even).",
                "salvage_value": "float - Value at the end of the useful life (depreciation, default 0).",
                "method": "str - Depreciation method: 'straight_line' (default), 'declining_balance' (uses factor, "
                          "default 2 = double declining) or 'sum_of_years_digits'.",
                "factor": "float - Declining-balance factor (default 2).",
            },
            output_type="dict - The result fields (e.g. 'payment', 'total_interest', 'future_value', 'npv', "
                        "'irr_pct'), 'formula', 'assumptions', schedules where relevant and 'warnings'; money is "
                        "rounded to cents, rates are percentages; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(calculation="loan", principal=350000, annual_rate=6.5, '
                            'years=30)',
                 "description": "Monthly payment, total interest and amortization of a 30-year mortgage."},
                {"command": 'execution = tool.execute(calculation="loan", principal=350000, annual_rate=6.5, '
                            'years=30, extra_payment=200)',
                 "description": "How much interest and time an extra 200 a month saves."},
                {"command": 'execution = tool.execute(calculation="future_value", principal=10000, annual_rate=7, '
                            'years=20, contribution=500, periods_per_year=12)',
                 "description": "Balance after 20 years of 500 monthly contributions at 7% a year."},
                {"command": 'execution = tool.execute(calculation="irr", cash_flows=[-10000, 3000, 4200, 6800])',
                 "description": "Internal rate of return of an investment."},
                {"command": 'execution = tool.execute(calculation="npv", annual_rate=8, cash_flows=[-10000, 3000, '
                            '4200, 6800])',
                 "description": "Net present value at an 8% discount rate."},
                {"command": 'execution = tool.execute(calculation="depreciation", initial_value=50000, '
                            'salvage_value=5000, years=5, method="declining_balance")',
                 "description": "Double-declining-balance depreciation schedule."},
                {"command": 'execution = tool.execute(calculation="savings_goal", target_amount=50000, '
                            'principal=5000, annual_rate=4, years=5)',
                 "description": "Monthly saving needed to reach 50,000 in five years."},
            ],
            user_metadata={
                "limitation": "Textbook formulas with constant rates; no taxes, fees, insurance, variable rates or "
                              "regional loan conventions (e.g. Canadian semi-annual mortgage compounding unless you "
                              "set compounding). Loan schedules round each payment to cents. IRR may have several "
                              "solutions when cash flows change sign more than once (all are reported with a "
                              "warning). annual_rate is always a percentage: 0.05 means 0.05%, not 5%. "
                              + NOT_ADVICE,
                "best_practice": "Pass numbers, not expressions. State compounding and periods_per_year when they "
                                 "matter (monthly payments, quarterly compounding). Check 'assumptions' in the "
                                 "result. Combine with Currency_Exchange_Tool to express results in another "
                                 "currency.",
            },
        )

    # -- input helpers ------------------------------------------------- #
    @staticmethod
    def _need(value: Optional[Decimal], name: str, calculation: str, positive: bool = False) -> Decimal:
        if value is None:
            raise ToolError(f"{calculation} needs {name}.")
        if positive and value <= 0:
            raise ToolError(f"{name} must be greater than 0.")
        return value

    @staticmethod
    def _rate(raw: Any, warnings: List[str], name: str = "annual_rate") -> Optional[Decimal]:
        value = _to_decimal(raw, name)
        if value is None:
            return None
        if value <= -100:
            raise ToolError(f"{name} must be above -100%.")
        if value > 1000:
            raise ToolError(f"{name} is in percent and must be at most 1000.")
        if 0 < abs(value) < 1 and not (isinstance(raw, str) and "%" in raw):
            warnings.append(f"{name}={raw} was read as {value}% a year. If you meant {value * 100}%, pass "
                            f"{name}={value * 100}.")
        return value / 100

    @staticmethod
    def _years(raw: Any, calculation: str, maximum: int = 100) -> Decimal:
        value = _to_decimal(raw, "years")
        if value is None:
            raise ToolError(f"{calculation} needs years.")
        if value <= 0 or value > maximum:
            raise ToolError(f"years must be greater than 0 and at most {maximum}.")
        return value

    # -- calculations -------------------------------------------------- #
    def _loan(self, principal: Decimal, rate: Decimal, years: Decimal, per_year: int, extra: Decimal,
              assumptions: List[str]) -> Dict[str, Any]:
        n = int((years * per_year).to_integral_value(rounding=ROUND_HALF_UP))
        if n < 1:
            raise ToolError("The loan term is shorter than one payment period.")
        r = rate / per_year
        if r == 0:
            exact = principal / n
        else:
            exact = principal * r / (1 - (1 + r) ** -n)
        payment = exact.quantize(CENT, rounding=ROUND_HALF_UP)
        if r > 0 and payment <= (principal * r).quantize(CENT, rounding=ROUND_HALF_UP):
            raise ToolError("The payment does not cover the interest; check the rate and term.")

        def simulate(extra_each: Decimal) -> Dict[str, Any]:
            balance = principal
            rows: List[Dict[str, Any]] = []
            yearly: Dict[int, Dict[str, Decimal]] = {}
            total_interest = Decimal(0)
            total_paid = Decimal(0)
            for k in range(1, n + 1):
                interest = (balance * r).quantize(CENT, rounding=ROUND_HALF_UP)
                scheduled = payment + extra_each
                if k == n or scheduled - interest >= balance:
                    principal_part = balance
                else:
                    principal_part = scheduled - interest
                paid = principal_part + interest
                balance -= principal_part
                total_interest += interest
                total_paid += paid
                rows.append({"period": k, "payment": _money(paid), "principal": _money(principal_part),
                             "interest": _money(interest), "balance": _money(balance)})
                year = (k - 1) // per_year + 1
                bucket = yearly.setdefault(year, {"paid": Decimal(0), "principal": Decimal(0),
                                                  "interest": Decimal(0)})
                bucket["paid"] += paid
                bucket["principal"] += principal_part
                bucket["interest"] += interest
                bucket["end_balance"] = balance
                if balance <= 0:
                    break
            return {"rows": rows, "yearly": yearly, "interest": total_interest, "paid": total_paid}

        base = simulate(Decimal(0))
        plan = simulate(extra) if extra > 0 else base
        rows = plan["rows"]
        schedule = rows if len(rows) <= 6 else rows[:3] + rows[-3:]
        result: Dict[str, Any] = {
            "calculation": "loan",
            "payment": _money(payment),
            "payment_frequency": f"{per_year} per year (every {FREQUENCY_NAMES.get(per_year, f'1/{per_year} year')})",
            "number_of_payments": n,
            "total_paid": _money(base["paid"]),
            "total_interest": _money(base["interest"]),
            "principal": _money(principal),
            "annual_rate_pct": _pct(rate),
            "formula": "M = P·r / (1 − (1 + r)^−n), r = annual_rate/periods_per_year, n = years·periods_per_year; "
                       "each period: interest = balance·r (rounded to cents), principal = M − interest",
        }
        if extra > 0:
            saved_periods = len(base["rows"]) - len(rows)
            result["with_extra_payment"] = {
                "extra_per_payment": _money(extra),
                "payments_needed": len(rows),
                "payoff_time": f"{len(rows) // per_year} years {len(rows) % per_year} periods",
                "total_paid": _money(plan["paid"]),
                "total_interest": _money(plan["interest"]),
                "interest_saved": _money(base["interest"] - plan["interest"]),
                "payments_saved": saved_periods,
                "time_saved_years": float((Decimal(saved_periods) / per_year).quantize(CENT)),
            }
        result["schedule_first_and_last"] = schedule
        result["yearly_totals"] = [
            {"year": year, "paid": _money(v["paid"]), "principal": _money(v["principal"]),
             "interest": _money(v["interest"]), "end_balance": _money(v["end_balance"])}
            for year, v in sorted(plan["yearly"].items())]
        if extra > 0:
            result["schedule_note"] = "The schedule and yearly totals include the extra payments."
        result["assumptions"] = assumptions + ["Fixed rate, level payments at the end of each period; the final "
                                               "payment absorbs rounding."]
        return result

    def _future_value(self, principal: Decimal, rate: Decimal, years: Decimal, per_year: int,
                      compounding: Frequency, contribution: Decimal, beginning: bool,
                      assumptions: List[str]) -> Dict[str, Any]:
        i = _period_rate(rate, compounding, per_year)
        n_exact = years * per_year
        n = int(n_exact.to_integral_value(rounding=ROUND_HALF_UP))
        if contribution and n_exact != n:
            assumptions.append(f"years·periods_per_year = {n_exact} was rounded to {n} contributions.")

        def balance_at(t: Decimal, periods: int) -> Decimal:
            return principal * _growth(rate, compounding, t) + contribution * _annuity_fv_factor(i, periods, beginning)

        fv = balance_at(years, n)
        contributed = contribution * n
        invested = principal + contributed
        whole_years = int(years)
        step = max(1, math.ceil(whole_years / 40)) if whole_years else 1
        yearly = [{"year": y, "balance": _money(balance_at(Decimal(y), y * per_year))}
                  for y in range(step, whole_years + 1, step)]
        if years != whole_years or (yearly and yearly[-1]["year"] != whole_years):
            yearly.append({"year": float(years), "balance": _money(fv)})
        apy = (_growth(rate, compounding, Decimal(1)) - 1)
        growth_text = "P·e^(r·t)" if compounding == "continuous" else "P·(1 + r/m)^(m·t)"
        formula = f"FV = {growth_text}"
        if contribution:
            formula += " + C·((1 + i)^N − 1)/i" + ("·(1 + i)" if beginning else "")
            formula += (", i = effective rate per contribution period, N = years·periods_per_year"
                        if compounding != per_year else ", i = r/m, N = m·t")
        result = {
            "calculation": "future_value",
            "future_value": _money(fv),
            "principal": _money(principal),
            "total_contributions": _money(contributed),
            "total_invested": _money(invested),
            "interest_earned": _money(fv - invested),
            "effective_annual_rate_pct": _pct(apy),
            "compounding": compounding if compounding == "continuous" else f"{compounding} per year",
            "formula": formula,
            "yearly_balances": yearly,
            "assumptions": assumptions,
        }
        if contribution:
            result["contribution"] = {"amount": _money(contribution), "per_year": per_year, "count": n,
                                      "timing": "beginning" if beginning else "end"}
        return result

    def _present_value(self, future: Decimal, rate: Decimal, years: Decimal, per_year: int,
                       compounding: Frequency, payment: Decimal, beginning: bool,
                       assumptions: List[str]) -> Dict[str, Any]:
        growth = _growth(rate, compounding, years)
        pv_lump = future / growth
        i = _period_rate(rate, compounding, per_year)
        n = int((years * per_year).to_integral_value(rounding=ROUND_HALF_UP))
        pv_payments = payment * _annuity_pv_factor(i, n, beginning)
        growth_text = "e^(r·t)" if compounding == "continuous" else "(1 + r/m)^(m·t)"
        formula = f"PV = FV / {growth_text}"
        if payment:
            formula += " + C·(1 − (1 + i)^−N)/i" + ("·(1 + i)" if beginning else "")
        result: Dict[str, Any] = {"calculation": "present_value", "present_value": _money(pv_lump + pv_payments),
                                  "discount_factor": float(f"{1 / growth:.8g}"), "formula": formula}
        if future:
            result["pv_of_future_amount"] = _money(pv_lump)
        if payment:
            result["pv_of_payments"] = _money(pv_payments)
            result["payments"] = {"amount": _money(payment), "per_year": per_year, "count": n,
                                  "timing": "beginning" if beginning else "end"}
        result["assumptions"] = assumptions
        return result

    @staticmethod
    def _flows(raw: Any) -> List[Decimal]:
        if isinstance(raw, (list, tuple)):  # keep "3,000" whole inside a list
            values = [v for v in list(raw)[:1001] if not (isinstance(v, str) and not v.strip())]
        else:
            values = _flatten(raw, r"[,;\s|\n]+")
        if len(values) < 2:
            raise ToolError("Give at least two cash flows, starting at time 0, e.g. cash_flows=[-1000, 300, 400, 500].")
        if len(values) > 1000:
            raise ToolError("Give at most 1000 cash flows.")
        flows = []
        for k, value in enumerate(values):
            number = _to_decimal(value, f"cash_flows[{k}]")
            flows.append(Decimal(0) if number is None else number)
        return flows

    def _irr(self, flows: List[Decimal]) -> Tuple[Optional[float], List[float], List[str]]:
        floats = [float(f) for f in flows]
        warnings: List[str] = []
        changes = _sign_changes(floats)
        if changes == 0:
            raise ToolError("IRR needs at least one negative and one positive cash flow.")
        roots = _irr_roots(floats)
        if not roots:
            return None, [], ["No IRR between -99% and 1000% (NPV never reaches zero in that range)."]
        best = min(roots, key=lambda r: abs(r - 0.1))
        if len(roots) > 1:
            warnings.append(f"The cash flows change sign {changes} times and have {len(roots)} IRRs: "
                            + ", ".join(f"{r * 100:.4f}%" for r in roots)
                            + ". IRR is ambiguous here; judge the project by NPV at your discount rate.")
        elif changes > 1:
            warnings.append(f"The cash flows change sign {changes} times, so more than one IRR can exist; only one "
                            "was found between -99% and 1000%.")
        return best, roots, warnings

    def _depreciation(self, cost: Decimal, salvage: Decimal, life: int, method: str, factor: Decimal
                      ) -> Dict[str, Any]:
        if salvage < 0 or salvage >= cost:
            raise ToolError("salvage_value must be at least 0 and below the asset cost.")
        base = cost - salvage
        rows: List[Dict[str, Any]] = []
        book = cost
        accumulated = Decimal(0)
        key = re.sub(r"[\s-]+", "_", (method or "straight_line").strip().lower())
        if key in ("straight_line", "straight", "sl", "linear"):
            name = "straight_line"
            formula = "D = (cost − salvage) / life each year"
        elif key in ("declining_balance", "double_declining", "double_declining_balance", "ddb", "db",
                     "reducing_balance", "declining"):
            name = "declining_balance"
            formula = (f"D = book value · factor/life (factor {factor}); switches to straight-line on the remaining "
                       "depreciable amount when that is larger, never below salvage")
        elif key in ("sum_of_years_digits", "sum_of_the_years_digits", "syd", "sum_of_years"):
            name = "sum_of_years_digits"
            formula = "D_y = (cost − salvage) · (life − y + 1) / (life·(life + 1)/2)"
        else:
            raise ToolError(f"Unknown method '{method}'. Use straight_line, declining_balance or sum_of_years_digits.")
        syd = Decimal(life * (life + 1) // 2)
        for year in range(1, life + 1):
            remaining = book - salvage
            if year == life:
                charge = remaining
            elif name == "straight_line":
                charge = (base / life).quantize(CENT, rounding=ROUND_HALF_UP)
            elif name == "sum_of_years_digits":
                charge = (base * (life - year + 1) / syd).quantize(CENT, rounding=ROUND_HALF_UP)
            else:
                declining = book * factor / life
                straight = remaining / (life - year + 1)
                charge = min(max(declining, straight), remaining).quantize(CENT, rounding=ROUND_HALF_UP)
            charge = min(charge, remaining)
            book -= charge
            accumulated += charge
            rows.append({"year": year, "depreciation": _money(charge), "accumulated": _money(accumulated),
                         "book_value": _money(book)})
        shown = rows if len(rows) <= 30 else rows[:10] + rows[-5:]
        result: Dict[str, Any] = {"calculation": "depreciation", "method": name, "cost": _money(cost),
                                  "salvage_value": _money(salvage), "useful_life_years": life,
                                  "depreciable_amount": _money(base), "formula": formula, "schedule": shown}
        if name == "declining_balance":
            result["rate_pct"] = _pct(factor / life, 2)
        if len(rows) > 30:
            result["schedule_note"] = "Showing the first 10 and last 5 years."
        return result

    def _calculate(self, calc: str, a: Dict[str, Any]) -> Dict[str, Any]:
        warnings: List[str] = []
        assumptions: List[str] = []
        num = _to_decimal
        timing = str(a["timing"] or "end").strip().lower()
        if timing not in ("end", "beginning", "begin", "start", "due", "advance"):
            raise ToolError("timing must be 'end' or 'beginning'.")
        beginning = timing != "end"
        per_year_given = _frequency(a["periods_per_year"], "periods_per_year", allow_continuous=False)
        compounding_given = _frequency(a["compounding"], "compounding", allow_continuous=True)

        if calc == "loan":
            principal = self._need(num(a["principal"], "principal"), "principal (the loan amount)", "loan", True)
            rate = self._need(self._rate(a["annual_rate"], warnings), "annual_rate (percent)", "loan")
            if rate < 0:
                raise ToolError("A loan rate cannot be negative.")
            years = self._years(a["years"], "loan", maximum=50)
            per_year = int(per_year_given or 12)
            if per_year_given is None:
                assumptions.append("Monthly payments (periods_per_year=12).")
            if compounding_given not in (None, per_year):
                if compounding_given == "continuous":
                    raise ToolError("Loan payments use periodic compounding; leave compounding empty.")
                rate = _period_rate(rate, compounding_given, per_year) * per_year
                assumptions.append(f"Rate compounded {compounding_given}×/year, converted to the equivalent "
                                   f"rate per payment period.")
            extra = num(a["extra_payment"], "extra_payment") or Decimal(0)
            if extra < 0:
                raise ToolError("extra_payment cannot be negative.")
            result = self._loan(principal, rate, years, per_year, extra, assumptions)

        elif calc in ("future_value", "savings_goal", "present_value"):
            rate = self._need(self._rate(a["annual_rate"], warnings), "annual_rate (percent)", calc)
            years = self._years(a["years"], calc)
            contribution = num(a["contribution"], "contribution") or Decimal(0)
            if calc == "savings_goal":
                default_per_year = 12
            elif calc == "future_value":
                default_per_year = 12 if contribution else 1
            else:
                default_per_year = 12 if contribution and compounding_given is None else 1
            per_year = int(per_year_given or (compounding_given if isinstance(compounding_given, int)
                                              and not contribution and calc != "savings_goal" else default_per_year))
            compounding: Frequency = compounding_given or per_year
            if per_year_given is None and (contribution or calc == "savings_goal"):
                assumptions.append(f"Contributions {per_year}× a year (set periods_per_year to change).")
            if compounding_given is None:
                assumptions.append(f"Interest compounded {per_year}× a year (set compounding to change).")
            if calc == "future_value":
                principal = num(a["principal"], "principal") or Decimal(0)
                if principal == 0 and contribution == 0:
                    raise ToolError("future_value needs principal and/or contribution.")
                result = self._future_value(principal, rate, years, per_year, compounding, contribution, beginning,
                                            assumptions)
            elif calc == "present_value":
                future = num(a["final_value"], "final_value") or Decimal(0)
                if future == 0 and contribution == 0:
                    raise ToolError("present_value needs final_value (the future amount) and/or contribution "
                                    "(a regular payment).")
                result = self._present_value(future, rate, years, per_year, compounding, contribution, beginning,
                                             assumptions)
            else:
                target = self._need(num(a["target_amount"], "target_amount"), "target_amount", calc, True)
                principal = num(a["principal"], "principal") or Decimal(0)
                n = int((years * per_year).to_integral_value(rounding=ROUND_HALF_UP))
                if n < 1:
                    raise ToolError("The horizon is shorter than one contribution period.")
                i = _period_rate(rate, compounding, per_year)
                grown = principal * _growth(rate, compounding, years)
                factor = _annuity_fv_factor(i, n, beginning)
                needed = max(Decimal(0), (target - grown) / factor)
                result = {
                    "calculation": "savings_goal",
                    "required_contribution": _money(needed),
                    "contribution_frequency": f"{per_year} per year (every "
                                              f"{FREQUENCY_NAMES.get(per_year, f'1/{per_year} year')})",
                    "number_of_contributions": n,
                    "target_amount": _money(target),
                    "current_savings_grow_to": _money(grown),
                    "total_contributions": _money(needed * n),
                    "interest_earned": _money(target - principal - needed * n) if needed else _money(grown - principal),
                    "formula": "C = (target − P·(1 + r/m)^(m·t)) / (((1 + i)^N − 1)/i" + ("·(1 + i)" if beginning
                                                                                         else "") + ")",
                    "assumptions": assumptions,
                }
                if needed == 0:
                    result["note"] = "Current savings alone reach the target at this rate; no contributions needed."

        elif calc in ("npv", "irr"):
            flows = self._flows(a["cash_flows"])
            result = {"calculation": calc, "cash_flows": [float(f) for f in flows][:60]}
            if calc == "npv":
                rate = self._need(self._rate(a["annual_rate"], warnings), "annual_rate (the discount rate, percent)",
                                  "npv")
                discounted = [f / (1 + rate) ** t for t, f in enumerate(flows)]
                npv = sum(discounted, Decimal(0))
                result.update({"npv": _money(npv), "discount_rate_pct": _pct(rate),
                               "present_values": [_money(d) for d in discounted][:60],
                               "formula": "NPV = Σ CF_t / (1 + r)^t, t = 0, 1, 2, … (CF_0 is today and is not "
                                          "discounted; Excel's NPV() instead discounts its first value)"})
                inflows = sum((d for d in discounted[1:] if d > 0), Decimal(0))
                if flows[0] < 0 and inflows:
                    result["profitability_index"] = float((sum(discounted[1:], Decimal(0)) / -flows[0])
                                                          .quantize(Decimal("0.0001")))
                result["decision_hint"] = ("NPV > 0: the cash flows return more than the discount rate."
                                           if npv > 0 else "NPV ≤ 0: the cash flows do not beat the discount rate.")
            best, roots, irr_warnings = self._irr(flows) if _sign_changes([float(f) for f in flows]) else \
                (None, [], [])
            if calc == "irr" and not _sign_changes([float(f) for f in flows]):
                raise ToolError("IRR needs at least one negative and one positive cash flow.")
            warnings.extend(irr_warnings)
            if best is not None:
                result["irr_pct"] = round(best * 100, 6)
                if len(roots) > 1:
                    result["all_irrs_pct"] = [round(r * 100, 6) for r in roots]
            elif calc == "irr":
                raise ToolError(irr_warnings[0] if irr_warnings else "No IRR found.")
            if calc == "irr":
                result["formula"] = "IRR = r such that Σ CF_t / (1 + r)^t = 0 (found by bisection, Newton-polished)"
                result["periods"] = "Per period of the cash flows (annual if the flows are yearly)."

        elif calc in ("cagr", "roi"):
            initial = self._need(num(a["initial_value"], "initial_value"), "initial_value", calc, True)
            final = self._need(num(a["final_value"], "final_value"), "final_value", calc)
            if calc == "cagr":
                years = self._years(a["years"], "cagr")
                if final < 0:
                    raise ToolError("CAGR needs a final_value of 0 or more.")
                multiple = final / initial
                cagr = multiple ** (1 / years) - 1 if multiple > 0 else Decimal(-1)
                result = {"calculation": "cagr", "cagr_pct": _pct(cagr), "total_growth_pct": _pct(multiple - 1),
                          "multiple": float(multiple.quantize(Decimal("0.0001"))), "years": float(years),
                          "formula": "CAGR = (final_value / initial_value)^(1/years) − 1"}
            else:
                gain = final - initial
                roi = gain / initial
                result = {"calculation": "roi", "roi_pct": _pct(roi), "net_gain": _money(gain),
                          "formula": "ROI = (final_value − initial_value) / initial_value"}
                if a["years"] not in (None, ""):
                    years = self._years(a["years"], "roi")
                    result["annualized_roi_pct"] = _pct((1 + roi) ** (1 / years) - 1) if roi > -1 else -100.0
                    result["formula"] += "; annualized = (1 + ROI)^(1/years) − 1"

        elif calc == "break_even":
            fixed = self._need(num(a["fixed_costs"], "fixed_costs"), "fixed_costs", calc)
            price = self._need(num(a["price_per_unit"], "price_per_unit"), "price_per_unit", calc, True)
            variable = self._need(num(a["variable_cost_per_unit"], "variable_cost_per_unit"),
                                  "variable_cost_per_unit", calc)
            if fixed < 0 or variable < 0:
                raise ToolError("fixed_costs and variable_cost_per_unit cannot be negative.")
            margin = price - variable
            if margin <= 0:
                raise ToolError("price_per_unit must be above variable_cost_per_unit, or there is no break-even point.")
            units = fixed / margin
            whole = int(units.to_integral_value(rounding="ROUND_CEILING"))
            result = {"calculation": "break_even", "break_even_units": float(units.quantize(Decimal("0.01"))),
                      "break_even_units_whole": whole, "break_even_revenue": _money(units * price),
                      "contribution_margin_per_unit": _money(margin),
                      "contribution_margin_ratio_pct": _pct(margin / price, 2),
                      "formula": "units = fixed_costs / (price − variable_cost); revenue = units · price"}
            target = num(a["target_amount"], "target_amount")
            if target:
                target_units = (fixed + target) / margin
                result["units_for_target_profit"] = int(target_units.to_integral_value(rounding="ROUND_CEILING"))
                result["revenue_for_target_profit"] = _money(target_units * price)
                result["formula"] += "; units for profit π = (fixed_costs + π) / (price − variable_cost)"

        elif calc == "depreciation":
            cost = num(a["initial_value"], "initial_value")
            if cost is None:
                cost = num(a["principal"], "principal")
            cost = self._need(cost, "initial_value (the asset's cost)", calc, True)
            salvage = num(a["salvage_value"], "salvage_value") or Decimal(0)
            life_value = self._years(a["years"], "depreciation (years = useful life)", maximum=100)
            if life_value != life_value.to_integral_value():
                raise ToolError("years (the useful life) must be a whole number for a depreciation schedule.")
            factor = num(a["factor"], "factor") or Decimal(2)
            if not 0 < factor <= 10:
                raise ToolError("factor must be between 0 and 10 (2 = double declining).")
            result = self._depreciation(cost, salvage, int(life_value), a["method"], factor)

        elif calc == "inflation":
            amount = num(a["principal"], "principal")
            if amount is None:
                amount = num(a["initial_value"], "initial_value")
            amount = self._need(amount, "principal (the amount to adjust)", calc)
            rate = self._need(self._rate(a["annual_rate"], warnings), "annual_rate (inflation, percent)", calc)
            years = self._years(a["years"], calc)
            growth = _growth(rate, 1, years)
            result = {"calculation": "inflation", "amount": _money(amount), "inflation_rate_pct": _pct(rate),
                      "years": float(years),
                      "future_cost": _money(amount * growth),
                      "value_in_todays_money": _money(amount / growth),
                      "purchasing_power_change_pct": _pct(1 / growth - 1, 2),
                      "cumulative_inflation_pct": _pct(growth - 1, 2),
                      "meaning": {"future_cost": f"What costs {_money(amount)} today costs this after "
                                                 f"{float(years)} years.",
                                  "value_in_todays_money": f"{_money(amount)} received after {float(years)} years "
                                                           "buys what this amount buys today."},
                      "formula": "future_cost = amount·(1 + π)^t; today's value = amount / (1 + π)^t"}
        else:  # pragma: no cover - CALCULATIONS maps only to the names above
            raise ToolError(f"Unknown calculation {calc}.")
        if warnings:
            result["warnings"] = warnings
        return result

    def execute(self, calculation: str = "", principal: Any = None, annual_rate: Any = None, years: Any = None,
                periods_per_year: Any = None, compounding: str = "", contribution: Any = None, timing: str = "end",
                extra_payment: Any = None, cash_flows: Any = None, initial_value: Any = None,
                final_value: Any = None, target_amount: Any = None, fixed_costs: Any = None,
                price_per_unit: Any = None, variable_cost_per_unit: Any = None, salvage_value: Any = None,
                method: str = "", factor: Any = None) -> Dict[str, Any]:
        key = re.sub(r"[\s-]+", "_", str(calculation or "").strip().lower())
        if key not in CALCULATIONS:
            return error_result(("Unknown calculation '%s'. " % calculation if key else "Give a calculation. ")
                                + "Use one of: loan, future_value, present_value, npv, irr, cagr, roi, break_even, "
                                  "depreciation, inflation, savings_goal.")
        arguments = {"principal": principal, "annual_rate": annual_rate, "years": years,
                     "periods_per_year": periods_per_year, "compounding": compounding, "contribution": contribution,
                     "timing": timing, "extra_payment": extra_payment, "cash_flows": cash_flows,
                     "initial_value": initial_value, "final_value": final_value, "target_amount": target_amount,
                     "fixed_costs": fixed_costs, "price_per_unit": price_per_unit,
                     "variable_cost_per_unit": variable_cost_per_unit, "salvage_value": salvage_value,
                     "method": method, "factor": factor}
        try:
            with localcontext() as context:
                context.prec = 34
                return self._calculate(CALCULATIONS[key], arguments)
        except ToolError as exc:
            return error_result(str(exc))
        except (ArithmeticError, ValueError, TypeError) as exc:
            return error_result(f"The calculation failed ({type(exc).__name__}); check that the inputs are "
                                "plain numbers in a sensible range.")
