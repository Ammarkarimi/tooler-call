import json

import pytest

from tooler.tools.extra import finance
from tooler.tools.extra._common import CATEGORIES, ToolError, clear_cache
from tooler.tools.extra.finance import Crypto_Price_Tool, Currency_Exchange_Tool, Financial_Calculator_Tool

TOOLS = [Currency_Exchange_Tool, Crypto_Price_Tool, Financial_Calculator_Tool]


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_cache()
    yield
    clear_cache()


def install(monkeypatch, routes):
    """Route fake http_get calls by URL suffix; record (url, params, headers)."""
    calls = []

    def fake(url, params=None, headers=None, **kwargs):
        calls.append((url, dict(params or {}), headers))
        for suffix, value in routes.items():
            if url.endswith(suffix):
                result = value(params or {}) if callable(value) else value
                if isinstance(result, Exception):
                    raise result
                return result
        raise ToolError("Not found (test answered 404).")

    monkeypatch.setattr(finance, "http_get", fake)
    return calls


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    meta = tool.get_metadata()
    assert tool.tool_name == cls.__name__
    assert cls.tool_category == "Finance" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert meta["demo_commands"] and all(d["command"].startswith("execution = tool.execute(")
                                         for d in meta["demo_commands"])
    assert "Not financial advice" in meta["user_metadata"]["limitation"]


# --------------------------------------------------------------------------- #
# Currency_Exchange_Tool
# --------------------------------------------------------------------------- #
CURRENCIES = {"EUR": "Euro", "USD": "United States Dollar", "GBP": "British Pound", "JPY": "Japanese Yen",
              "CHF": "Swiss Franc", "MXN": "Mexican Peso", "PHP": "Philippine Peso"}


def test_convert_several_targets(monkeypatch):
    calls = install(monkeypatch, {
        "/latest": {"amount": 1.0, "base": "USD", "date": "2026-12-23", "rates": {"EUR": 0.9365, "GBP": 0.78357}}})
    result = Currency_Exchange_Tool().execute(action="convert", amount="1,000", from_currency="usd",
                                              to_currency="EUR, gbp")
    assert result["converted"] == {"EUR": 936.5, "GBP": 783.57}
    assert result["base"] == "USD" and result["date"] == "2026-12-23"
    assert calls[0][1] == {"base": "USD", "symbols": "EUR,GBP"}
    assert result["inverse_rates"]["EUR"] == pytest.approx(1.06781, rel=1e-4)
    assert "frankfurter" in result["source"]


def test_convert_inferred_with_aliases_and_same_currency(monkeypatch):
    install(monkeypatch, {"/latest": {"date": "2026-12-23", "rates": {"JPY": 160.5}}})
    result = Currency_Exchange_Tool().execute(amount=2, from_currency="euros", to_currency=["yen", "EUR"])
    assert result["action"] == "convert"
    assert result["converted"] == {"JPY": 321.0, "EUR": 2.0}


def test_historical_weekend_note(monkeypatch):
    calls = install(monkeypatch, {"/2024-01-13": {"date": "2024-01-12", "rates": {"EUR": 0.91391}}})
    result = Currency_Exchange_Tool().execute(action="historical", from_currency="USD", to_currency="EUR",
                                              date="2024-01-13")
    assert calls[0][0].endswith("/v1/2024-01-13")
    assert result["rates"] == {"EUR": 0.91391}
    assert "previous business day" in result["date_note"]


def test_timeseries_summary(monkeypatch):
    rates = {"2024-01-02": {"USD": 1.10}, "2024-01-03": {"USD": 1.08}, "2024-01-04": {"USD": 1.12},
             "2024-01-05": {"USD": 1.111}}
    calls = install(monkeypatch, {"2024-01-01..2024-01-05": {"start_date": "2024-01-02", "end_date": "2024-01-05",
                                                             "rates": rates}})
    result = Currency_Exchange_Tool().execute(start_date="2024-01-01", end_date="2024-01-05", to_currency="USD")
    assert result["action"] == "timeseries" and result["base"] == "EUR"
    usd = result["series"]["USD"]
    assert usd["min"] == {"date": "2024-01-03", "rate": 1.08}
    assert usd["max"] == {"date": "2024-01-04", "rate": 1.12}
    assert usd["change_pct"] == pytest.approx(1.0)
    assert usd["points"] == 4 and usd["samples"][-1] == ["2024-01-05", 1.111]
    assert calls[0][1] == {"base": "EUR", "symbols": "USD"}


def test_currency_errors(monkeypatch):
    install(monkeypatch, {"/currencies": CURRENCIES,
                          "/latest": lambda p: ToolError("Not found (api.frankfurter.dev answered 404).")})
    tool = Currency_Exchange_Tool()
    assert "Crypto_Price_Tool" in tool.execute(from_currency="USD", to_currency="BTC")["error"]
    assert "XYZ" in tool.execute(from_currency="USD", to_currency="XYZ")["error"]
    assert "could be" in tool.execute(from_currency="USD", to_currency="peso")["error"]
    assert "start_date" in tool.execute(action="timeseries")["error"]
    assert "before" in tool.execute(action="historical", from_currency="USD", date="1990-01-01")["error"]
    assert "date like" in tool.execute(action="historical", date="last week")["error"]
    assert "Unknown action" in tool.execute(action="dance")["error"]
    assert "limit" in tool.execute(start_date="2010-01-01", end_date="2024-01-01", to_currency="USD")["error"]
    assert tool.execute(action="currencies")["count"] == len(CURRENCIES)


# --------------------------------------------------------------------------- #
# Crypto_Price_Tool
# --------------------------------------------------------------------------- #
PRICE = {"bitcoin": {"usd": 47683.0, "usd_market_cap": 960149046157.28, "usd_24h_vol": 22289914470.97,
                     "usd_24h_change": 1.3432, "last_updated_at": 1798092099}}
SEARCH_UNI = {"coins": [
    {"id": "uniswap", "name": "Uniswap", "symbol": "UNI", "market_cap_rank": 28},
    {"id": "unicorn", "name": "Unicorn", "symbol": "UNI", "market_cap_rank": 3000},
    {"id": "unibase", "name": "Unibase", "symbol": "UB", "market_cap_rank": 201}]}


def test_price_known_symbol_and_api_key(monkeypatch):
    monkeypatch.setenv("COINGECKO_API_KEY", "demo-key")
    calls = install(monkeypatch, {"/simple/price": PRICE})
    result = Crypto_Price_Tool().execute(coins="BTC")
    coin = result["coins"][0]
    assert coin["id"] == "bitcoin" and coin["usd"]["price"] == 47683.0
    assert coin["usd"]["market_cap"] == 960149046157 and coin["usd"]["change_24h_pct"] == 1.34
    assert coin["last_updated"].startswith("2026-12-")
    assert result["resolved"] == {"BTC": "bitcoin"}
    assert calls[0][1]["include_24hr_change"] == "true" and calls[0][2] == {"x-cg-demo-api-key": "demo-key"}


def test_price_ambiguous_symbol_search(monkeypatch):
    monkeypatch.delenv("COINGECKO_API_KEY", raising=False)

    def prices(params):
        return {"uniswap": {"usd": 4.44}} if "uniswap" in params["ids"] else {}

    search = {"coins": [dict(c, symbol="UNQ") for c in SEARCH_UNI["coins"][:2]]}
    calls = install(monkeypatch, {"/simple/price": prices, "/search": search})
    result = Crypto_Price_Tool().execute(coins="UNQ", vs_currencies="USD")
    assert result["coins"][0]["id"] == "uniswap"
    assert "ambiguous" in result["warnings"][0] and "unicorn" in result["warnings"][0]
    assert calls[0][2] is None


def test_price_unknown_and_rate_limited(monkeypatch):
    install(monkeypatch, {"/simple/price": {}, "/search": {"coins": []}})
    assert "search" in Crypto_Price_Tool().execute(coins="notacoin")["error"]
    install(monkeypatch, {"/simple/price": lambda p: ToolError("api.coingecko.com is rate limiting requests (429).")})
    assert "rate limiting" in Crypto_Price_Tool().execute(coins="bitcoin")["error"]
    assert "COINGECKO_API_KEY" in Crypto_Price_Tool().execute(coins="bitcoin")["error"]


def test_history_summary(monkeypatch):
    prices = [[1797487200000 + k * 3600000, 100.0 + k] for k in range(48)]
    prices[10][1] = 90.0
    chart = {"prices": prices, "market_caps": [[0, 1e9]], "total_volumes": [[0, 5e7]]}
    calls = install(monkeypatch, {"/coins/solana/market_chart": chart})
    result = Crypto_Price_Tool().execute(action="history", coins="sol", days="400")
    summary = result["summary"]
    assert summary["min"]["price"] == 90.0 and summary["max"]["price"] == 147.0
    assert summary["change_pct"] == 47.0 and summary["points"] == 48
    assert len(result["samples"]) <= 13 and result["samples"][-1][1] == 147.0
    assert calls[0][1] == {"vs_currency": "usd", "days": "365"}
    assert "365" in result["warnings"][0]


def test_top_and_search(monkeypatch):
    rows = [{"id": "bitcoin", "symbol": "btc", "name": "Bitcoin", "current_price": 47666, "market_cap": 959243586276,
             "market_cap_rank": 1, "total_volume": 22307013274, "price_change_percentage_24h_in_currency": 1.34324,
             "price_change_percentage_7d_in_currency": 6.152}]
    calls = install(monkeypatch, {"/coins/markets": rows, "/search": SEARCH_UNI})
    top = Crypto_Price_Tool().execute(action="top", limit="500")
    assert top["coins"][0] == {"rank": 1, "id": "bitcoin", "symbol": "BTC", "name": "Bitcoin", "price": 47666.0,
                               "market_cap": 959243586276, "volume_24h": 22307013274, "change_24h_pct": 1.34,
                               "change_7d_pct": 6.15}
    assert calls[0][1]["per_page"] == 50
    found = Crypto_Price_Tool().execute(action="search", coins="uni")
    assert [r["id"] for r in found["results"]] == ["uniswap", "unicorn", "unibase"]
    assert "2 coins use the symbol UNI" in found["warning"]
    assert "Unknown action" in Crypto_Price_Tool().execute(action="moon")["error"]
    assert "Give coins" in Crypto_Price_Tool().execute(coins="")["error"]


# --------------------------------------------------------------------------- #
# Financial_Calculator_Tool
# --------------------------------------------------------------------------- #
calc = Financial_Calculator_Tool().execute


def test_loan_and_extra_payment():
    result = calc(calculation="mortgage", principal="$350,000", annual_rate="6.5%", years=30)
    assert result["payment"] == 2212.24 and result["number_of_payments"] == 360
    assert result["total_interest"] == pytest.approx(446404.05, abs=0.5)
    assert result["yearly_totals"][-1]["end_balance"] == 0.0 and len(result["yearly_totals"]) == 30
    assert len(result["schedule_first_and_last"]) == 6 and "M = P·r" in result["formula"]
    assert len(json.dumps(result)) < 8000
    extra = calc(calculation="loan", principal=350000, annual_rate=6.5, years=30, extra_payment=200)
    assert extra["with_extra_payment"]["payments_needed"] < 360
    assert extra["with_extra_payment"]["interest_saved"] > 100000
    assert calc(calculation="loan", principal=12000, annual_rate=0, years=1)["payment"] == 1000.0


def test_future_value_present_value_and_savings_goal():
    assert calc(calculation="compound_interest", principal=1000, annual_rate=5, years=10)["future_value"] == 1628.89
    monthly = calc(calculation="future_value", principal=1000, annual_rate=5, years=10, compounding="monthly")
    assert monthly["future_value"] == 1647.01
    fv = calc(calculation="future_value", principal=10000, annual_rate=7, years=20, contribution=500,
              periods_per_year=12)
    assert fv["future_value"] == pytest.approx(300850.72, abs=0.01)
    assert fv["total_invested"] == 130000.0 and fv["yearly_balances"][-1]["year"] == 20
    ordinary = calc(calculation="future_value", annual_rate=7, years=20, contribution=500)
    due = calc(calculation="future_value", annual_rate=7, years=20, contribution=500, timing="beginning")
    assert due["future_value"] == pytest.approx(ordinary["future_value"] * (1 + 0.07 / 12), abs=0.02)
    assert calc(calculation="pv", final_value=10000, annual_rate=5, years=10)["present_value"] == 6139.13
    annuity = calc(calculation="present_value", contribution=1000, annual_rate=5, years=10, periods_per_year=1)
    assert annuity["present_value"] == 7721.73
    goal = calc(calculation="savings_goal", target_amount=50000, principal=5000, annual_rate=4, years=5)
    assert goal["required_contribution"] == pytest.approx(662.08, abs=0.01)
    assert calc(calculation="savings_goal", target_amount=100, principal=1000, annual_rate=1, years=1)[
        "required_contribution"] == 0.0
    continuous = calc(calculation="fv", principal=1000, annual_rate=0.05, years=1, compounding="continuous")
    assert "read as 0.05%" in continuous["warnings"][0]


def test_npv_irr_cagr_roi():
    flows = "-10000, 3000, 4200, 6800"
    npv = calc(calculation="npv", annual_rate=8, cash_flows=flows)
    assert npv["npv"] == 1776.66 and npv["irr_pct"] == pytest.approx(16.34056, abs=1e-4)
    irr = calc(calculation="irr", cash_flows=[-10000, "3,000", 4200, 6800])
    assert irr["irr_pct"] == pytest.approx(16.34056, abs=1e-4)
    multi = calc(calculation="irr", cash_flows=[-100, 230, -132])
    assert multi["all_irrs_pct"] == pytest.approx([10.0, 20.0], abs=1e-6) and "ambiguous" in multi["warnings"][0]
    assert "negative and one positive" in calc(calculation="irr", cash_flows=[100, 200])["error"]
    assert calc(calculation="cagr", initial_value=100, final_value=200, years=5)["cagr_pct"] == 14.8698
    roi = calc(calculation="roi", initial_value=1000, final_value=1500, years=3)
    assert roi["roi_pct"] == 50.0 and roi["annualized_roi_pct"] == 14.4714


def test_break_even_depreciation_inflation():
    be = calc(calculation="break-even", fixed_costs=10000, price_per_unit=50, variable_cost_per_unit=30,
              target_amount=5000)
    assert be["break_even_units_whole"] == 500 and be["break_even_revenue"] == 25000.0
    assert be["units_for_target_profit"] == 750
    ddb = calc(calculation="depreciation", initial_value=50000, salvage_value=5000, years=5, method="ddb")
    assert [r["depreciation"] for r in ddb["schedule"]] == [20000.0, 12000.0, 7200.0, 4320.0, 1480.0]
    assert ddb["schedule"][-1]["book_value"] == 5000.0
    syd = calc(calculation="depreciation", initial_value=10000, salvage_value=1000, years=3, method="syd")
    assert [r["depreciation"] for r in syd["schedule"]] == [4500.0, 3000.0, 1500.0]
    sl = calc(calculation="depreciation", initial_value=1000, years=3)
    assert [r["depreciation"] for r in sl["schedule"]] == [333.33, 333.33, 333.34]
    inflation = calc(calculation="inflation", principal=100, annual_rate=3, years=10)
    assert inflation["future_cost"] == 134.39 and inflation["value_in_todays_money"] == 74.41


def test_calculator_errors():
    assert "Give a calculation" in calc()["error"]
    assert "Unknown calculation" in calc(calculation="tax")["error"]
    assert "needs principal" in calc(calculation="loan", annual_rate=5, years=10)["error"]
    assert "must be a number" in calc(calculation="loan", principal="lots", annual_rate=5, years=10)["error"]
    assert "years must be" in calc(calculation="loan", principal=1000, annual_rate=5, years=500)["error"]
    assert "above variable" in calc(calculation="break_even", fixed_costs=1, price_per_unit=5,
                                    variable_cost_per_unit=6)["error"]
    assert "salvage_value" in calc(calculation="depreciation", initial_value=100, salvage_value=200, years=3)["error"]
    assert "whole number" in calc(calculation="depreciation", initial_value=100, years=2.5)["error"]
    assert "compounding" in calc(calculation="fv", principal=1, annual_rate=1, years=1, compounding="often")["error"]
    assert "timing" in calc(calculation="fv", principal=1, annual_rate=1, years=1, timing="later")["error"]
