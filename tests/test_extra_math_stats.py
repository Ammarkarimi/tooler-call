import json
import math
from fractions import Fraction

import pytest

from tooler.tools.extra import math_stats as ms
from tooler.tools.extra._common import CATEGORIES
from tooler.tools.extra.math_stats import Matrix_Tool, Probability_Tool, Statistics_Tool


@pytest.mark.parametrize("cls", [Statistics_Tool, Probability_Tool, Matrix_Tool])
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category == "Math" and tool.tool_category in CATEGORIES
    assert cls.load_with_all is False
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    json.dumps(tool.get_metadata())


# --------------------------------------------------------------------------- special functions
def test_special_functions_known_values():
    assert 2 * ms._t_sf(2.0, 10) == pytest.approx(0.07338803477, abs=1e-10)
    assert ms._t_ppf(0.975, 10) == pytest.approx(2.228138851986, abs=1e-9)
    assert ms._t_ppf(0.975, 1) == pytest.approx(12.7062047362, abs=1e-8)
    assert ms._chi2_cdf(3.841458820694124, 1) == pytest.approx(0.95, abs=1e-12)
    assert ms._chi2_ppf(0.95, 10) == pytest.approx(18.307038053275, abs=1e-8)
    assert ms._chi2_sf(5.0, 2) == pytest.approx(math.exp(-2.5), rel=1e-12)
    assert ms._f_ppf(0.95, 3, 20) == pytest.approx(3.09839121214, abs=1e-8)
    assert ms._f_cdf_sf(4.0, 2, 10)[1] == pytest.approx(1.8 ** -5, rel=1e-12)  # closed form for d1 = 2
    assert ms._norm_cdf(1.96) == pytest.approx(0.9750021048517795, abs=1e-14)


@pytest.mark.parametrize("t", [-3.0, -0.7, 0.4, 1.5, 6.0])
def test_t_cdf_closed_forms(t):
    assert ms._t_cdf(t, 1) == pytest.approx(0.5 + math.atan(t) / math.pi, abs=1e-13)
    assert ms._t_cdf(t, 2) == pytest.approx(0.5 + t / (2 * math.sqrt(2 + t * t)), abs=1e-13)
    s = t / math.sqrt(3)
    assert ms._t_cdf(t, 3) == pytest.approx(0.5 + (s / (1 + s * s) + math.atan(s)) / math.pi, abs=1e-13)


def test_t_cdf_matches_integrated_pdf_for_fractional_df():
    df, upper, steps = 5.88, 1.9, 4000
    h = upper / steps
    simpson = ms._t_pdf(0, df) + ms._t_pdf(upper, df) + sum(
        (4 if i % 2 else 2) * ms._t_pdf(i * h, df) for i in range(1, steps))
    assert 0.5 + simpson * h / 3 == pytest.approx(ms._t_cdf(upper, df), abs=1e-10)


# --------------------------------------------------------------------------- Statistics_Tool
def test_describe_string_input():
    out = Statistics_Tool().execute(action="summary", data="12, 15, 11 19;14 13 30 16 NA")
    assert out["n"] == 8 and out["mean"] == pytest.approx(16.25) and out["median"] == 14.5
    assert out["q1"] == 12.75 and out["q3"] == 16.75 and out["outliers_iqr"]["values"] == [30.0]
    assert out["modes"] == [] and out["std_sample"] == pytest.approx(6.088631092)
    lo, hi = out["ci_mean_95%"]
    assert lo == pytest.approx(16.25 - 2.364624252 * out["standard_error"], abs=1e-6)
    assert any("missing" in n for n in out["notes"]) and any("type 7" in n for n in out["notes"])


def test_percentiles_histogram_and_correlation():
    tool = Statistics_Tool()
    out = tool.execute(action="percentiles", data=list(range(1, 11)), percentiles="25, 50, 90")
    assert out["percentiles"] == {"p25": 3.25, "p50": 5.5, "p90": 9.1}
    hist = tool.execute(action="histogram", data=[1, 2, 2, 3, 3, 3, 4, 10], bins=3)
    assert hist["counts"] == [6, 1, 1] and hist["edges"][0] == 1 and hist["edges"][-1] == 10
    assert tool.execute(action="hist", data=list(range(100)))["rule"].startswith("Freedman")
    corr = tool.execute(action="correlation", data=[1, 2, 3, 4, 5], data2=[2, 4, 5, 4, 5])
    assert corr["pearson"]["r"] == pytest.approx(math.sqrt(0.6))
    assert corr["pearson"]["p_value"] == pytest.approx(0.1240270627, abs=1e-8)
    assert corr["spearman"]["rho"] == pytest.approx(0.7378647873726218)


def test_regression():
    out = Statistics_Tool().execute(action="regression", x=[1, 2, 3, 4, 5], y="2 4 5 4 5", predict="6")
    assert out["slope"] == pytest.approx(0.6) and out["intercept"] == pytest.approx(2.2)
    assert out["r_squared"] == pytest.approx(0.6) and out["se_slope"] == pytest.approx(0.2828427125)
    assert out["p_value_slope"] == pytest.approx(0.1240270627, abs=1e-8)
    assert out["predictions"][0]["y_hat"] == pytest.approx(5.8) and "warning" in out["predictions"][0]


def test_ttests():
    tool = Statistics_Tool()
    welch = tool.execute(action="ttest", data=[1, 2, 3, 4, 5], data2=[2, 4, 6, 8, 10])
    assert welch["test"].startswith("two-sample Welch")
    assert welch["t"] == pytest.approx(-3 / math.sqrt(2.5)) and welch["df"] == pytest.approx(100 / 17)
    paired = tool.execute(action="ttest", test="paired", data=[1, 2, 3], data2=[2, 2, 5])
    t = -math.sqrt(3)
    assert paired["t"] == pytest.approx(t) and paired["p_value"] == pytest.approx(1 - abs(t) / math.sqrt(2 + t * t))
    one = tool.execute(action="ttest", data=[5.1, 4.9, 5.6, 5.8, 6.0], mu=5, alternative="greater", alpha=0.95)
    assert one["test"] == "one-sample t-test" and one["p_value"] == pytest.approx(ms._t_sf(one["t"], 4))
    assert one["alpha"] == pytest.approx(0.05)


def test_chi_square_and_anova():
    tool = Statistics_Tool()
    chi = tool.execute(action="chi2", table="10 20; 30 40")
    assert chi["chi_square"] == pytest.approx(0.7936507937) and chi["df"] == 1
    assert chi["p_value"] == pytest.approx(math.erfc(math.sqrt(chi["chi_square"] / 2)), rel=1e-9)
    assert "yates_corrected" in chi and "warning" not in chi
    assert "below 5" in tool.execute(action="chi_square", table=[[1, 2], [3, 4]])["warning"]
    gof = tool.execute(action="chi_square", table=[10, 20, 30])
    assert gof["test"].endswith("goodness of fit") and gof["chi_square"] == pytest.approx(10.0)
    anova = tool.execute(action="anova", groups="1 2 3; 4 5 6; 7 8 9")
    assert anova["f_statistic"] == pytest.approx(27.0) and anova["p_value"] == pytest.approx(0.001, rel=1e-9)


@pytest.mark.parametrize("kwargs, fragment", [
    ({"action": "describe", "data": ""}, "at least 1"),
    ({"action": "describe", "data": "1, two, 3"}, "not a number"),
    ({"action": "frobnicate", "data": [1]}, "Unknown action"),
    ({"action": "regression", "data": [1, 2, 3], "data2": [1, 2]}, "paired data must match"),
    ({"action": "ttest", "data": [2, 2, 2]}, "identical"),
    ({"action": "anova", "groups": [1, 2, 3]}, "list of lists"),
])
def test_statistics_errors(kwargs, fragment):
    out = Statistics_Tool().execute(**kwargs)
    assert fragment in out["error"]


# --------------------------------------------------------------------------- Probability_Tool
def test_binomial_event_exact():
    out = Probability_Tool().execute(distribution="binomial", params={"n": 10, "p": 0.3}, operation="P(X >= 7)")
    assert out["probability"] == pytest.approx(0.0105920784)
    assert out["exact"]["probability"] == "6620049/625000000"
    same = Probability_Tool().execute(distribution="binom", n=10, p="30%", operation="at least", x=7)
    assert same["probability"] == out["probability"]
    big = Probability_Tool().execute(distribution="binomial", params="n=5000, p=0.3", operation="P(X <= 1450)")
    assert "exact" not in big or "probability" not in big["exact"]
    assert big["probability"] == pytest.approx(ms._betainc(3550, 1451, 0.7, 0.3)[0], rel=1e-9)


def test_discrete_distributions():
    tool = Probability_Tool()
    pois = tool.execute(distribution="poisson", params={"lambda": 3}, operation="cdf", x=2)
    assert pois["value"] == pytest.approx(8.5 * math.exp(-3), rel=1e-9)
    hyper = tool.execute(distribution="hypergeometric", N=52, K=13, n=5, operation="P(X = 2)")
    assert hyper["exact"]["probability"] == "9139/33320"
    geo = tool.execute(distribution="geometric", p="1/6", operation="P(X <= 3)")
    assert geo["exact"]["probability"] == str(1 - Fraction(5, 6) ** 3)
    nb = tool.execute(distribution="negative_binomial", params={"r": 3, "p": 0.5}, operation="pmf", x=5)
    assert nb["exact"]["pmf"] == str(Fraction(math.comb(4, 2), 32))  # 3rd success on trial 5
    assert tool.execute(distribution="poisson", lam=2, operation="quantile", q=0.95)["quantile"] == 5
    table = tool.execute(distribution="binomial", n=4, p=0.5, operation="table")["table"]
    assert [row["k"] for row in table] == [0, 1, 2, 3, 4] and table[-1]["cdf"] == pytest.approx(1)


def test_continuous_distributions():
    tool = Probability_Tool()
    normal = tool.execute(distribution="normal", params={"mu": 100, "sigma": 15}, operation="P(85 <= X <= 115)")
    assert normal["probability"] == pytest.approx(math.erf(1 / math.sqrt(2)), rel=1e-9)
    t = tool.execute(distribution="student t", params={"df": 10}, operation="quantile", q=0.975)
    assert t["quantile"] == pytest.approx(2.228138852, abs=1e-9)
    chi = tool.execute(distribution="chi2", df=1, operation="P(X > 3.841458820694124)")
    assert chi["probability"] == pytest.approx(0.05, abs=1e-12)
    expo = tool.execute(distribution="exponential", scale=2, x=1)
    assert expo["cdf"] == pytest.approx(1 - math.exp(-0.5)) and expo["mean"] == 2
    unif = tool.execute(distribution="uniform", a=0, b=10, operation="P(X = 3)")
    assert unif["probability"] == 0 and "density" in unif["notes"][0]
    assert tool.execute(distribution="f", d1=1, d2=10, q=0.95)["quantile"] == pytest.approx(2.228138852 ** 2, 1e-8)


def test_combinatorics_bayes_ev_birthday():
    tool = Probability_Tool()
    assert tool.execute(action="combinatorics", operation="nCr", n=52, r=5)["value"] == 2598960
    assert tool.execute(operation="nPr", n=10, r=3)["value"] == 720
    assert tool.execute(action="combinatorics", operation="anagrams", counts="MISSISSIPPI")["value"] == 34650
    assert tool.execute(action="combinatorics", operation="derangements", n=10)["value"] == 1334961
    huge = tool.execute(action="combinatorics", operation="factorial", n=5000)
    assert huge["digits"] == 16326 and huge["value"].startswith("≈4.22857")
    bayes = tool.execute(action="bayes", prior="1%", sensitivity=0.9, specificity=0.95)
    assert bayes["exact"]["posterior_given_positive"] == "2/13" and "Imagine" in bayes["explanation"]
    multi = tool.execute(prior={"fair": 0.5, "biased": 0.5}, likelihoods={"fair": 0.25, "biased": 0.81})
    assert multi["hypotheses"][1]["posterior"] == pytest.approx(0.81 / 1.06)
    ev = tool.execute(values=[1, 2, 3, 4, 5, 6], probabilities=["1/6"] * 6)
    assert ev["mean"] == 3.5 and ev["exact"]["variance"] == "35/12"
    bday = tool.execute(action="birthday", people=23, target=0.99)
    assert bday["p_shared"] == pytest.approx(0.5072972343) and bday["people_needed"] == 57


@pytest.mark.parametrize("kwargs, fragment", [
    ({"distribution": "zeta", "params": {"s": 2}}, "Unknown distribution"),
    ({"distribution": "binomial", "params": {"n": 10}}, "Missing parameter p"),
    ({"distribution": "binomial", "n": 10, "p": 1.5}, "percentage"),
    ({"distribution": "normal", "operation": "P(X ~ 3)"}, "Could not read operation"),
    ({"distribution": "normal", "operation": "quantile"}, "needs q"),
    ({"action": "bayes", "prior": 0.1}, "sensitivity"),
    ({}, "Say what to compute"),
])
def test_probability_errors(kwargs, fragment):
    out = Probability_Tool().execute(**kwargs)
    assert "error" in out or fragment == "percentage"
    assert fragment in json.dumps(out, ensure_ascii=False)


# --------------------------------------------------------------------------- Matrix_Tool
def test_matrix_basics():
    tool = Matrix_Tool()
    inv = tool.execute(operation="inverse", a=[[1, 2], [3, 4]])
    assert inv["result"] == [[-2, 1], ["3/2", "-1/2"]] and inv["result_decimal"][1] == [1.5, -0.5]
    assert tool.execute(operation="inv", a="1 2; 2 4")["invertible"] is False
    assert tool.execute(operation="det", a="0.5 1.25; 2 -3")["result"] == -4
    assert tool.execute(operation="multiply", a="1 2; 3 4", b="5; 6")["result"] == [[17], [39]]
    assert tool.execute(operation="add", a="[[1,2],[3,4]]", b=[[1, 1], [1, 1]])["result"] == [[2, 3], [4, 5]]
    assert tool.execute(operation="power", a=[[1, 1], [1, 0]], exponent=10)["result"] == [[89, 55], [55, 34]]
    assert tool.execute(operation="rank", a=[[1, 2, 3], [4, 5, 6], [7, 8, 9]])["rank"] == 2
    assert tool.execute(operation="cross", a=[1, 0, 0], b=[0, 1, 0])["result"] == [0, 0, 1]
    assert tool.execute(operation="dot", a="1 2 2", b=[2, 0, 1])["result"] == 4
    assert tool.execute(operation="scalar", a=[[2, 4]], scalar="1/2")["result"] == [[1, 2]]


def test_matrix_solve_cases():
    tool = Matrix_Tool()
    unique = tool.execute(operation="solve", a=[[2, 1], [1, 3]], b=[3, 5])
    assert unique["solution_type"] == "unique" and unique["solution"] == ["4/5", "7/5"]
    many = tool.execute(operation="solve", a="1 2; 2 4", b="3 6")
    assert many["solution_type"] == "infinitely many" and many["equations"][0] == "x1 = 3 - 2·t1"
    none = tool.execute(operation="solve", a="1 2; 2 4", b=[3, 7])
    assert none["solution_type"] == "none"
    over = tool.execute(operation="solve", a="1 0; 0 1; 1 1", b=[1, 1, 3])
    assert over["solution_type"] == "none" and over["least_squares_solution"] == ["4/3", "4/3"]


def test_matrix_lu_and_eigen():
    tool = Matrix_Tool()
    A = [[1, 2, 3], [4, 5, 6], [7, 8, 10]]
    lu = tool.execute(operation="lu", a=A)
    P, L, U = ([[Fraction(str(v)) for v in row] for row in lu[k]] for k in ("P", "L", "U"))
    assert ms._matmul(P, [[Fraction(v) for v in row] for row in A]) == ms._matmul(L, U)
    assert lu["determinant"] == -3
    eig = tool.execute(operation="eigen", a=[[2, 0, 0], [0, 3, 4], [0, 4, 9]])
    assert sorted(e["value"] for e in eig["eigenvalues"]) == [1, 2, 11]
    assert {tuple(e["eigenvectors"][0]) for e in eig["eigenvalues"]} == {(0, 1, 2), (1, 0, 0), (0, 2, -1)}
    rot = tool.execute(operation="eigenvalues", a=[[0, -1], [1, 0]])
    assert sorted(e["value"] for e in rot["eigenvalues"]) == ["-1i", "1i"]
    irr = tool.execute(operation="eigen", a="1 2; 3 4")
    assert {e["exact"] for e in irr["eigenvalues"]} == {"5/2 + (1/2)√33", "5/2 - (1/2)√33"}
    defective = tool.execute(operation="eigen", a=[[2, 1, 0], [0, 2, 0], [0, 0, 3]])
    assert defective["diagonalizable"] is False
    big = tool.execute(operation="eigen", a=[[4, 1, 0, 0], [1, 3, 0, 0], [0, 0, 2, 0], [0, 0, 0, 1]])
    assert big["converged"] and big["dominant_eigenvalue"] == pytest.approx((7 + math.sqrt(5)) / 2)


@pytest.mark.parametrize("kwargs, fragment", [
    ({"operation": "inverse", "a": "1 2 3; 4 5 6"}, "square"),
    ({"operation": "add", "a": "1 2", "b": "1 2 3"}, "shapes must match"),
    ({"operation": "det", "a": [[1] * 13] * 13}, "at most 12x12"),
    ({"operation": "det", "a": "1 x; 2 3"}, "not a number"),
    ({"operation": "det", "a": "1 2; 3"}, "same number"),
    ({"operation": "foo", "a": "1"}, "Unknown operation"),
    ({"operation": "power", "a": "1 2; 2 4", "exponent": -1}, "singular"),
])
def test_matrix_errors(kwargs, fragment):
    assert fragment in Matrix_Tool().execute(**kwargs)["error"]
