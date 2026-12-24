import json

import pytest

from tooler.tools.extra import math_calc as mc
from tooler.tools.extra._common import CATEGORIES

TOOLS = [mc.Scientific_Calculator_Tool, mc.Unit_Converter_Tool, mc.Number_Theory_Tool]


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    card = cls().get_metadata()
    assert card["tool_name"] == cls.__name__
    assert cls.tool_category == "Math" and cls.tool_category in CATEGORIES
    assert cls.load_with_all is False and not getattr(cls, "require_llm_engine", False)
    assert card["demo_commands"] and all("tool.execute(" in d["command"] for d in card["demo_commands"])
    assert card["input_types"] and card["output_type"]


# ----------------------------------------------------------------------------- Scientific_Calculator_Tool
def test_calculator_float_variables_and_degrees():
    calc = mc.Scientific_Calculator_Tool()
    assert calc.execute(expression="250000 * (1 + 0.045/12)**(12*30)")["result"] == pytest.approx(961924.512490848)
    out = calc.execute(expression="r = 0.25; h = 2; pi * r**2 * h")
    assert out["result"] == pytest.approx(0.392699081698724) and out["variables"] == {"r": 0.25, "h": 2}
    assert len(out["steps"]) == 3
    assert calc.execute(expression="sin(30) + cos(60)", angle_unit="degrees")["result"] == 1
    funcs = calc.execute(expression="comb(52,5) + perm(5,2) + gcd(12,18) + lcm(4,6) + hypot(3,4) + max(1,2,3)")
    assert funcs["result"] == 2598960 + 20 + 6 + 12 + 5 + 3
    assert calc.execute(expression="log(100, 10) + log10(1000) + ln(e) + cbrt(27)")["result"] == 9
    assert calc.execute(expression="2^10")["result"] == 1024 and calc.execute(expression="tau/2 == pi")["result"]


def test_calculator_exact_and_precision():
    calc = mc.Scientific_Calculator_Tool()
    out = calc.execute(expression="1/3 + 1/6 - 2/7", exact="true")
    assert out["result"] == "3/14" and out["exact"] is True and out["mode"] == "exact"
    digits = calc.execute(expression="sqrt(2)", precision="50")
    assert digits["result"].startswith("1.414213562373095048801688724209698078569671875376")
    fact = calc.execute(expression="factorial(100)")
    assert fact["digits"] == 158 and fact["result"].startswith("933262154439441526816992388562667")


@pytest.mark.parametrize("expression, fragment", [
    ("factorial(5001)", "5,000"),
    ("2**10**10", "digits"),
    ("__import__('os')", "Only these functions"),
    ("(1", "parse"),
    ("1/0", "Division by zero"),
    ("x + 1", "Unknown name"),
    ("(" * 150 + "1" + ")" * 150, "100 levels"),
    ("1+" * 1500 + "1", "limit is 2,000"),
])
def test_calculator_guards(expression, fragment):
    out = mc.Scientific_Calculator_Tool().execute(expression=expression)
    assert fragment in out["error"]


def test_calculator_input_errors():
    calc = mc.Scientific_Calculator_Tool()
    assert "Give an expression" in calc.execute()["error"]
    assert "angle_unit" in calc.execute(expression="1", angle_unit="gradians")["error"]
    assert "precision" in calc.execute(expression="1", precision="lots")["error"]


# ----------------------------------------------------------------------------- Unit_Converter_Tool
def test_units_free_text_and_compound():
    conv = mc.Unit_Converter_Tool()
    out = conv.execute(query="100 km/h to mph")
    assert out["result"] == pytest.approx(62.1371192237) and out["result_text"] == "62.1371 mph"
    assert out["dimension"] == "speed" and out["formula"] == "1 km/h = 0.621371 mph"
    assert conv.execute(query="5 ft 3 in to cm")["result"] == pytest.approx(160.02)
    split = conv.execute(query="160 cm to ft in")
    assert split["parts"][0] == {"unit": "ft", "value": 5} and split["parts"][1]["value"] == pytest.approx(2.99213)
    assert conv.execute(query="9000 s to h min s")["result"] == "2 h 30 min 0 s"
    assert conv.execute(query="1 1/2 cups to mL")["result"] == pytest.approx(354.88235475)
    assert conv.execute(query="5 kilometers per hour to meters per second")["result"] == pytest.approx(1.38888888889)
    assert conv.execute(query="1,000 lbs into kg")["result"] == pytest.approx(453.59237)
    assert conv.execute(query="10 square feet to m2")["result"] == pytest.approx(0.9290304)


def test_units_temperature_fuel_and_data():
    conv = mc.Unit_Converter_Tool()
    fever = conv.execute(value="98.6", from_unit="F", to_unit="C")
    assert fever["result"] == 37 and fever["formula"] == "°C = °F x 0.555556 - 17.7778"
    assert conv.execute(query="72 F in C")["result"] == pytest.approx(22.2222222222)
    assert conv.execute(query="0 C to K")["formula"] == "K = °C x 1 + 273.15"
    assert "absolute zero" in conv.execute(query="-500 C to K")["error"]
    fuel = conv.execute(value=6.5, from_unit="L/100km", to_unit="mpg")
    assert fuel["result"] == pytest.approx(36.1868589744) and fuel["formula"] == "mpg = 235.215 / (L/100km)"
    assert conv.execute(value=36.1868589744, from_unit="mpg", to_unit="L/100km")["result"] == pytest.approx(6.5)
    gib = conv.execute(query="3.5 GiB to MB")
    assert gib["result"] == pytest.approx(3758.096384) and any("2^30" in n for n in gib["notes"])
    assert conv.execute(query="100 Mbps to MB/s")["result"] == 12.5
    amb = conv.execute(query="100 mb to Mb")
    assert amb["from_unit"] == "MB" and amb["result"] == 800 and "megabit" in amb["notes"][0]


def test_units_all_targets_list_and_listing():
    conv = mc.Unit_Converter_Tool()
    every = conv.execute(value=1, from_unit="mile")
    assert {"to_unit": "km", "result": 1.609344, "result_text": "1.60934 km"} in every["results"]
    several = conv.execute(value=1, from_unit="kWh", to_unit=["kcal", "MJ"])
    assert [r["to_unit"] for r in several["results"]] == ["kcal", "MJ"]
    assert several["results"][1]["result"] == 3.6
    listing = conv.execute(action="list_units", dimension="fuel")
    assert listing["dimension"] == "fuel economy" and len(listing["units"]) == 4
    dims = conv.execute(action="list_units")["dimensions"]
    for dim in ("length", "area", "volume", "mass", "temperature", "time", "speed", "acceleration", "data size",
                "data rate", "pressure", "energy", "power", "force", "angle", "frequency", "density", "fuel economy"):
        assert dims[dim] >= 3
    assert any(u["symbol"] == "tbsp" for u in conv.execute(action="list", dimension="cooking")["units"])
    assert "Unknown dimension" in conv.execute(action="list_units", dimension="smell")["error"]


def test_units_errors():
    conv = mc.Unit_Converter_Tool()
    assert "density" in conv.execute(query="2 cups to grams")["error"]
    assert "Did you mean 'furlong'" in conv.execute(query="12 furlongz to m")["error"]
    assert "Give query=" in conv.execute()["error"]
    assert "unit of the value" in conv.execute(value=5, to_unit="km")["error"]
    assert "number" in conv.execute(query="km to mi")["error"]
    assert "action" in conv.execute(action="explode")["error"]
    assert "too long" in conv.execute(query="1 m to " + "km " * 200)["error"]
    assert "precision" in conv.execute(query="1 m to ft", precision="x")["error"]


# ----------------------------------------------------------------------------- Number_Theory_Tool
def test_primality():
    nt = mc.Number_Theory_Tool()
    mersenne = nt.execute(action="is_prime", n="2^61-1")
    assert mersenne["is_prime"] is True and mersenne["certain"] is True and "deterministic" in mersenne["method"]
    big = nt.execute(action="prime", n="2^127-1")
    assert big["is_prime"] is True and big["certain"] is False and "Probable" in big["note"]
    carmichael = nt.execute(action="is_prime", n=561)
    assert carmichael["is_prime"] is False and carmichael["smallest_factor"] == 3
    assert nt.execute(action="is_prime", n="3215031751")["is_prime"] is False  # strong pseudoprime to bases 2,3,5,7
    assert nt.execute(action="is_prime", n=1)["is_prime"] is False


def test_factorize_and_derived():
    nt = mc.Number_Theory_Tool()
    out = nt.execute(action="factorize", n=600851475143)
    assert out["factorization"] == "71 x 839 x 1471 x 6857" and out["complete"] is True
    fermat = nt.execute(action="factor", n="2^64+1")
    assert [f["prime"] for f in fermat["factors"]] == [274177, 67280421310721]
    assert nt.execute(n=-360)["factorization"] == "-1 x 2^3 x 3^2 x 5"  # factorize is the default action
    assert nt.execute(action="totient", n=36)["totient"] == 12
    divs = nt.execute(action="divisors", n=360)
    assert divs["divisor_count"] == 24 and divs["divisor_sum"] == 1170 and divs["divisors"][-1] == 360
    assert nt.execute(action="classify", n=28)["classification"] == "perfect"
    assert nt.execute(action="abundant", n=12)["classification"] == "abundant"
    assert nt.execute(action="classify", n=7)["classification"] == "deficient"
    assert "10^30" in nt.execute(action="factorize", n="10^31")["error"]


def test_factorize_time_cap(monkeypatch):
    monkeypatch.setattr(mc, "_brent", lambda n, deadline: None)
    out = mc.Number_Theory_Tool().execute(action="factorize", n=str(1000000007 * 1000000009 * 4))
    assert out["complete"] is False and out["unfactored"] == [str(1000000007 * 1000000009)]
    assert out["factorization"].startswith("2^2 x (") and "Time cap" in out["notes"][0]
    assert "Could not factor" in mc.Number_Theory_Tool().execute(action="totient", n=1000000007 * 1000000009)["error"]


def test_primes_sequences():
    nt = mc.Number_Theory_Tool()
    assert nt.execute(action="next_prime", n=100)["next_prime"] == "101"
    assert nt.execute(action="prev", n=100)["prev_prime"] == "97"
    assert nt.execute(action="next_prime", n="10^50")["gap"] == 151
    assert "no prime below 2" in nt.execute(action="prev_prime", n=2)["error"]
    assert nt.execute(action="nth_prime", n=1)["nth_prime"] == 2
    assert nt.execute(action="nth_prime", n="10000")["nth_prime"] == 104729
    assert nt.execute(action="fibonacci", n=100)["fibonacci"] == "354224848179261915075"
    assert nt.execute(action="fib", n=10)["sequence"][-3:] == [21, 34, 55]
    assert nt.execute(action="fibonacci", n=-8)["fibonacci"] == "-21"
    assert nt.execute(action="fibonacci", n=10 ** 18, m=10 ** 9 + 7)["fibonacci_mod_m"] == 209783453
    assert nt.execute(action="fibonacci", n=100000)["digits"] == 20899
    collatz = nt.execute(action="collatz", n=27)
    assert collatz["steps"] == 111 and collatz["max_value"] == 9232 and len(collatz["sequence"]) == 60


def test_gcd_modular_and_forms():
    nt = mc.Number_Theory_Tool()
    out = nt.execute(action="gcd", numbers=[84, 126, 210])
    assert (out["gcd"], out["lcm"]) == ("42", "1260")
    bez = nt.execute(numbers="240, 46")["bezout"]
    assert 240 * int(bez["x"]) + 46 * int(bez["y"]) == 2
    assert nt.execute(action="lcm", numbers="4 6 10")["lcm"] == "60"
    assert nt.execute(action="modinv", a=17, m=3120)["inverse"] == "2753"
    assert "gcd(6, 9) = 3" in nt.execute(action="modinv", a=6, m=9)["error"]
    assert nt.execute(action="modpow", a=4, b=13, m=497)["result"] == "445"
    assert nt.execute(action="base", n="ff", from_base=16, to_base=2)["representations"] == {"2": "11111111"}
    assert nt.execute(action="base", n="0b1011")["representations"]["16"] == "b"
    assert nt.execute(action="base", n="z", from_base="36", to_base="10")["decimal"] == "35"
    assert nt.execute(action="roman", n=1994)["numeral"] == "MCMXCIV"
    assert nt.execute(n="mcmxciv")["value"] == 1994  # roman inferred
    assert "written IV" in nt.execute(action="roman", n="IIII")["error"]
    digits = nt.execute(action="digit_sum", n="2^100")
    assert digits["digit_sum"] == 115 and digits["digital_root"] == 7 and digits["digit_count"] == 31


@pytest.mark.parametrize("kwargs, fragment", [
    ({"action": "bogus", "n": 1}, "Unknown action"),
    ({"action": "factorize", "n": "1.5"}, "whole number"),
    ({"action": "factorize", "n": 2.5}, "whole number"),
    ({"action": "is_prime", "n": "9" * 1001}, "1,000 digits"),
    ({"action": "is_prime"}, "Give n"),
    ({"action": "gcd", "numbers": [5]}, "at least two"),
    ({"action": "nth_prime", "n": 2_000_000}, "1,000,000"),
    ({"action": "base", "n": "12", "from_base": 2}, "not a valid base-2"),
    ({"action": "base", "n": "12", "to_base": 40}, "between 2 and 36"),
    ({"action": "roman", "n": 4000}, "1 to 3999"),
    ({"action": "modinv", "a": 3, "m": 1}, "at least 2"),
    ({"action": "fibonacci", "n": 200000}, "100,000"),
    ({"action": "collatz", "n": 0}, "1 <= n"),
])
def test_number_theory_errors(kwargs, fragment):
    out = mc.Number_Theory_Tool().execute(**kwargs)
    assert fragment in out["error"]
    json.dumps(out)
