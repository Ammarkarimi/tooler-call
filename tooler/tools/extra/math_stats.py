"""Math tools in pure Python: statistics on data, probability distributions and counting, and exact linear algebra.

* ``Statistics_Tool``: descriptive statistics, percentiles, histograms, Pearson/Spearman correlation, simple linear
  regression, t-tests, chi-square tests and one-way ANOVA on lists of numbers.
* ``Probability_Tool``: eleven distributions (pmf/pdf, cdf, survival, quantile, moments and events such as
  ``P(X >= 7)``), combinatorics, Bayes' theorem, the expected value of a discrete distribution and the birthday
  problem, with exact fractions where the inputs are rational.
* ``Matrix_Tool``: linear algebra on matrices up to 12x12, exact with ``fractions.Fraction``.

No network, no API keys, no numpy/scipy. The special functions are implemented here: the regularized incomplete beta
function (modified Lentz continued fraction; Student t, F, binomial and negative binomial cdfs) and the regularized
incomplete gamma function (series below a + 1, continued fraction above; chi-square and Poisson cdfs). The normal
distribution uses ``math.erfc`` and ``statistics.NormalDist``. Accuracy is about 1e-12 for ordinary arguments and
degrades slowly for parameters above ~1e7. Quantiles of the t, chi-square and F distributions are found by bracketing
and bisection. Limits: 100,000 values per sample, matrices up to 12x12.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import statistics
from collections import Counter
from fractions import Fraction
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..base import BaseTool
from ._common import ToolError, clip, error_result

MAX_VALUES = 100_000
MAX_TEXT = 2_000_000
MAX_DIM = 12
EXACT_TERMS = 2000
SQRT2 = math.sqrt(2.0)
INF = math.inf

# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
_LOG10_2 = math.log10(2.0)


def _log10_int(value: int) -> float:
    """log10 of a positive integer of any size (no int-to-str conversion)."""
    shift = max(0, value.bit_length() - 64)
    return math.log10(value >> shift) + shift * _LOG10_2


def _sci(log10: float, negative: bool = False) -> str:
    exponent = math.floor(log10)
    mantissa = 10 ** (log10 - exponent)
    if mantissa >= 9.9999999995:
        mantissa, exponent = mantissa / 10, exponent + 1
    text = f"{mantissa:.9f}".rstrip("0").rstrip(".")
    return f"{'-' if negative else ''}{text}e{'+' if exponent >= 0 else ''}{exponent}"


def _int_out(value: int) -> Any:
    """An int for JSON: as is below 1e15, as a decimal string up to 60 digits, else in scientific notation."""
    if abs(value) < 10 ** 15:
        return value
    if value.bit_length() <= 199:
        return str(value)
    return "≈" + _sci(_log10_int(abs(value)), value < 0)


def _approx(value: Fraction) -> Any:
    """A float for a Fraction, or a scientific-notation string when it does not fit in a float."""
    try:
        return value.numerator / value.denominator
    except OverflowError:
        log10 = _log10_int(abs(value.numerator)) - _log10_int(value.denominator)
        return _sci(log10, value < 0)


def _exact(value: Optional[Fraction], limit: int = 60) -> Optional[str]:
    """'p/q' (or 'p') for a Fraction if it is short enough to be useful, else None."""
    if value is None:
        return None
    if value.numerator.bit_length() + value.denominator.bit_length() > 4 * limit:
        return None
    text = str(value.numerator) if value.denominator == 1 else f"{value.numerator}/{value.denominator}"
    return text if len(text) <= limit else None


def _entry(value: Fraction) -> Any:
    """A matrix entry for JSON: an int, a 'p/q' string, or '≈…' for very long numbers."""
    if value.denominator == 1:
        return _int_out(value.numerator)
    text = _exact(value, 40)
    if text is not None:
        return text
    approx = _approx(value)
    return "≈" + (f"{approx:.12g}" if isinstance(approx, float) else approx)


def _complex_str(value: complex) -> str:
    re_part, im_part = float(f"{value.real:.10g}"), float(f"{value.imag:.10g}")
    if im_part == 0:
        return f"{re_part:.10g}"
    if re_part == 0:
        return f"{im_part:.10g}i"
    return f"{re_part:.10g} {'+' if im_part > 0 else '-'} {abs(im_part):.10g}i"


def _clean(value: Any, digits: int = 10) -> Any:
    """JSON-safe copy: floats rounded to ``digits`` significant digits, nan -> None, inf -> 'inf'."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return _int_out(value)
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        rounded = float(f"{value:.{digits}g}")
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, Fraction):
        return _entry(value)
    if isinstance(value, complex):
        return _complex_str(value)
    if isinstance(value, dict):
        return {str(k): _clean(v, digits) for k, v in value.items() if v is not None or k == "value"}
    if isinstance(value, (list, tuple)):
        return [_clean(v, digits) for v in value]
    return str(value)


def _fit(result: Dict[str, Any], limit: int = 8000) -> Dict[str, Any]:
    """Drop the decimal views (then clip long lists) if the result is too long for the model."""
    if len(json.dumps(result, default=str)) <= limit:
        return result
    for key in [k for k in result if k.endswith("_decimal")]:
        result.pop(key)
    if len(json.dumps(result, default=str)) > limit:
        for key, value in list(result.items()):
            if isinstance(value, list) and len(value) > 20:
                result[key] = value[:20]
                result.setdefault("notes", []).append(f"'{key}' was cut to its first 20 entries.")
    result.setdefault("notes", []).append("Decimal views were left out to keep the result short.")
    return result


# --------------------------------------------------------------------------- #
# Input coercion
# --------------------------------------------------------------------------- #
_MISSING = {"", "na", "n/a", "nan", "null", "none", "-", "?", "missing"}
_NUM_RE = re.compile(r"^[-+]?(?:\d{1,60}(?:\.\d{0,60})?|\.\d{1,60})(?:[eE][-+]?\d{1,3})?$")
_FRAC_RE = re.compile(r"^([-+]?\d{1,60})\s*/\s*([-+]?\d{1,60})$")
_SPLIT_RE = re.compile(r"[\s,;]+")


def _clean_token(text: str) -> str:
    return (text.strip().strip("'\"[](){}").replace("\u2212", "-").replace("\u2013", "-").replace("_", "")
            .replace("\u00a0", ""))


def _to_fraction(value: Any, name: str) -> Fraction:
    """An exact Fraction from an int, float (its shortest decimal), 'p/q', '0.25', '1e-3' or '30%'."""
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a number, not {value}.")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        if abs(value) > 10 ** 60:
            raise ToolError(f"{name} is too large (more than 60 digits).")
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ToolError(f"{name} must be a finite number.")
        return Fraction(repr(value))
    if isinstance(value, str):
        text = _clean_token(value)
        percent = text.endswith("%")
        if percent:
            text = text[:-1].strip()
        match = _FRAC_RE.match(text)
        if match:
            num, den = int(match.group(1)), int(match.group(2))
            if den == 0:
                raise ToolError(f"{name}: division by zero in '{clip(value, 40)}'.")
            result = Fraction(num, den)
        elif _NUM_RE.match(text):
            result = Fraction(text)
        else:
            raise ToolError(f"{name}: '{clip(value, 40)}' is not a number (use e.g. 3, -2.5, 1/3 or 1e-4).")
        return result / 100 if percent else result
    raise ToolError(f"{name} must be a number, not {type(value).__name__}.")


def _to_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a number, not {value}.")
    if isinstance(value, (int, float)):
        try:
            result = float(value)
        except OverflowError:
            raise ToolError(f"{name} is too large.") from None
    elif isinstance(value, (str, Fraction)):
        if isinstance(value, str) and len(value) > 200:
            raise ToolError(f"{name} is not a number.")
        if isinstance(value, str):
            text = _clean_token(value)
            if text.lower() in ("inf", "+inf", "infinity", "+infinity", "∞"):
                return INF
            if text.lower() in ("-inf", "-infinity", "-∞"):
                return -INF
        result = float(_to_fraction(value, name)) if isinstance(value, str) else float(value)
    else:
        raise ToolError(f"{name} must be a number, not {type(value).__name__}.")
    if math.isnan(result):
        raise ToolError(f"{name} must be a number, not NaN.")
    return result


def _to_int(value: Any, name: str, low: int = 0, high: int = 10 ** 8) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise ToolError(f"Give {name} as a whole number.")
    frac = _to_fraction(value, name)
    if frac.denominator != 1:
        raise ToolError(f"{name} must be a whole number, not {_exact(frac) or float(frac)}.")
    result = int(frac)
    if not low <= result <= high:
        raise ToolError(f"{name} must be between {low} and {high:,}, not {result}.")
    return result


def _to_prob(value: Any, name: str, notes: List[str]) -> Fraction:
    """A probability as an exact Fraction in [0, 1]; '30%' and (with a note) bare 30 mean 0.3."""
    prob = _to_fraction(value, name)
    if 1 < prob <= 100 and not (isinstance(value, str) and value.strip().endswith("%")):
        notes.append(f"{name}={_exact(prob) or float(prob)} was read as a percentage ({float(prob)}%).")
        prob /= 100
    if not 0 <= prob <= 1:
        raise ToolError(f"{name} must be a probability between 0 and 1, not {float(prob)}.")
    return prob


def _split_text(value: str, name: str) -> List[str]:
    if len(value) > MAX_TEXT:
        raise ToolError(f"{name} is too long (over {MAX_TEXT:,} characters).")
    return [t for t in _SPLIT_RE.split(value.strip()) if _clean_token(t) != "" or t.strip() in ("-", "?")]


def _parse_numbers(value: Any, name: str, keep_missing: bool = False,
                   notes: Optional[List[str]] = None) -> List[Optional[float]]:
    """Floats from a list, a dict's values, a number or a comma/space/semicolon-separated string.

    Missing entries ('NA', 'nan', '', None) are dropped, or kept as None with ``keep_missing`` (paired data).
    """
    if value is None:
        return []
    if isinstance(value, dict):
        items: List[Any] = list(value.values())
    elif isinstance(value, (list, tuple)):
        items = list(value)
        if items and all(isinstance(i, (list, tuple)) for i in items):
            items = [v for sub in items for v in sub]
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        items = [value]
    elif isinstance(value, str):
        items = _split_text(value, name)
    else:
        raise ToolError(f"{name} must be a list of numbers or a comma-separated string.")
    if len(items) > MAX_VALUES:
        raise ToolError(f"{name} has {len(items):,} values; at most {MAX_VALUES:,} are supported.")
    out: List[Optional[float]] = []
    missing = 0
    for item in items:
        if item is None or (isinstance(item, float) and math.isnan(item)) or \
                (isinstance(item, str) and _clean_token(item).lower() in _MISSING):
            missing += 1
            if keep_missing:
                out.append(None)
            continue
        number = _to_float(item, name)
        if not math.isfinite(number):
            raise ToolError(f"{name} contains an infinite value.")
        out.append(number)
    if missing and notes is not None:
        notes.append(f"{missing} missing value(s) in {name} were skipped.")
    return out


def _numbers(value: Any, name: str, notes: List[str], minimum: int = 1) -> List[float]:
    values = [v for v in _parse_numbers(value, name, notes=notes) if v is not None]
    if len(values) < minimum:
        raise ToolError(f"{name} needs at least {minimum} number(s); got {len(values)}. "
                        f"Pass e.g. {name}=[1.2, 3.4, 5.6] or '1.2, 3.4, 5.6'.")
    return values


def _paired(x_value: Any, y_value: Any, notes: List[str], x_name: str = "data", y_name: str = "data2",
            minimum: int = 3) -> Tuple[List[float], List[float]]:
    xs = _parse_numbers(x_value, x_name, keep_missing=True)
    ys = _parse_numbers(y_value, y_name, keep_missing=True)
    if not xs or not ys:
        raise ToolError(f"Give two equally long lists: {x_name} (x) and {y_name} (y).")
    if len(xs) != len(ys):
        raise ToolError(f"{x_name} has {len(xs)} values but {y_name} has {len(ys)}; paired data must match.")
    pairs = [(a, b) for a, b in zip(xs, ys, strict=False) if a is not None and b is not None]
    if len(pairs) < len(xs):
        notes.append(f"{len(xs) - len(pairs)} pair(s) with a missing value were dropped.")
    if len(pairs) < minimum:
        raise ToolError(f"At least {minimum} complete pairs are needed; got {len(pairs)}.")
    return [a for a, _ in pairs], [b for _, b in pairs]


def _parse_rows(value: Any, name: str) -> Tuple[List[List[Any]], Optional[List[str]], Optional[List[str]]]:
    """Rows of raw cells from nested lists, a dict of rows, or text such as '1 2; 3 4' or '[[1,2],[3,4]]'."""
    row_labels = col_labels = None
    if isinstance(value, str):
        if len(value) > 50_000:
            raise ToolError(f"{name} is too long.")
        text = value.strip()
        if text.startswith("{"):
            try:
                return _parse_rows(json.loads(text), name)
            except ValueError:
                raise ToolError(f"{name} looks like JSON but could not be parsed.") from None
        text = re.sub(r"\]\s*,?\s*\[", ";", text)
        text = re.sub(r"[\[\]{}()]", " ", text)
        rows = [[t for t in re.split(r"[,\s]+", line.strip()) if t] for line in re.split(r"[;\n|]+", text)]
        rows = [r for r in rows if r]
    elif isinstance(value, dict):
        row_labels = [str(k) for k in value]
        rows = []
        for row in value.values():
            if isinstance(row, dict):
                if col_labels is None:
                    col_labels = [str(k) for k in row]
                rows.append(list(row.values()))
            elif isinstance(row, (list, tuple)):
                rows.append(list(row))
            elif isinstance(row, str):
                rows.append([t for t in re.split(r"[,\s;]+", row.strip()) if t])
            else:
                rows.append([row])
    elif isinstance(value, (list, tuple)):
        if value and all(isinstance(r, (list, tuple)) for r in value):
            rows = [list(r) for r in value]
        elif value and all(isinstance(r, str) and re.search(r"[\s,]", r.strip()) for r in value):
            rows = [[t for t in re.split(r"[,\s]+", r.strip()) if t] for r in value]
        elif all(not isinstance(r, (list, tuple, dict)) for r in value):
            rows = [list(value)]
        else:
            raise ToolError(f"{name} must be a list of rows, e.g. [[1, 2], [3, 4]].")
    elif isinstance(value, (int, float, Fraction)) and not isinstance(value, bool):
        rows = [[value]]
    else:
        raise ToolError(f"{name} must be a list of rows or text such as '1 2; 3 4'.")
    if not rows or not rows[0]:
        raise ToolError(f"{name} is empty.")
    width = len(rows[0])
    if any(len(r) != width for r in rows):
        raise ToolError(f"{name}: every row must have the same number of entries (row lengths "
                        f"{[len(r) for r in rows][:12]}).")
    return rows, row_labels, col_labels


def _alpha(value: Any, notes: List[str]) -> float:
    if value is None or value == "":
        return 0.05
    level = _to_float(value, "alpha")
    if 1 < level < 100:
        level /= 100
    if 0.5 < level < 1:
        notes.append(f"alpha={level} was read as a confidence level, so alpha = {1 - level:.4g}.")
        level = 1 - level
    if not 0 < level <= 0.5:
        raise ToolError("alpha must be a significance level such as 0.05 (or a confidence level such as 0.95).")
    return level


def _norm_key(text: Any) -> str:
    return re.sub(r"[\s\-']+", "_", str(text or "").strip().lower()).strip("_")


# --------------------------------------------------------------------------- #
# Special functions and continuous distributions
# --------------------------------------------------------------------------- #
_EPS = 1e-15
_TINY = 1e-300
_MAXIT = 200_000


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta function (modified Lentz; Numerical Recipes 6.4)."""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > _TINY else _TINY)
    h = d
    for m in range(1, _MAXIT):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > _TINY else _TINY)
        c = 1.0 + aa / c
        c = c if abs(c) > _TINY else _TINY
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > _TINY else _TINY)
        c = 1.0 + aa / c
        c = c if abs(c) > _TINY else _TINY
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    return h


def _betainc(a: float, b: float, x: float, y: Optional[float] = None) -> Tuple[float, float]:
    """(I_x(a, b), 1 - I_x(a, b)): the regularized incomplete beta function and its complement.

    ``y`` is 1 - x when the caller knows it more precisely than ``1.0 - x``.
    """
    if y is None:
        y = 1.0 - x
    if x <= 0.0:
        return 0.0, 1.0
    if y <= 0.0:
        return 1.0, 0.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(y))
    if x < (a + 1.0) / (a + b + 2.0):
        lower = min(1.0, max(0.0, front * _betacf(a, b, x) / a))
        return lower, 1.0 - lower
    upper = min(1.0, max(0.0, front * _betacf(b, a, y) / b))
    return 1.0 - upper, upper


def _gammainc(a: float, x: float) -> Tuple[float, float]:
    """(P(a, x), Q(a, x)): the regularized lower and upper incomplete gamma functions."""
    if x <= 0.0:
        return 0.0, 1.0
    if math.isinf(x):
        return 1.0, 0.0
    log_front = -x + a * math.log(x) - math.lgamma(a)
    if x < a + 1.0:
        term = total = 1.0 / a
        ap = a
        for _ in range(_MAXIT):
            ap += 1.0
            term *= x / ap
            total += term
            if term < total * _EPS:
                break
        lower = min(1.0, max(0.0, total * math.exp(log_front)))
        return lower, 1.0 - lower
    b = x + 1.0 - a
    c = 1.0 / _TINY
    d = 1.0 / b
    h = d
    for i in range(1, _MAXIT):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = 1.0 / (d if abs(d) > _TINY else _TINY)
        c = b + an / c
        c = c if abs(c) > _TINY else _TINY
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    upper = min(1.0, max(0.0, math.exp(log_front) * h))
    return 1.0 - upper, upper


def _lchoose(n: float, k: float) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def _norm_cdf(z: float) -> float:
    return 0.5 * math.erfc(-z / SQRT2)


def _norm_sf(z: float) -> float:
    return 0.5 * math.erfc(z / SQRT2)


def _norm_ppf(q: float) -> float:
    if q <= 0:
        return -INF
    if q >= 1:
        return INF
    return statistics.NormalDist().inv_cdf(q)


def _t_cdf(t: float, df: float) -> float:
    if math.isnan(t):
        return math.nan
    if math.isinf(t):
        return 1.0 if t > 0 else 0.0
    if t == 0:
        return 0.5
    if df > 1e8:  # indistinguishable from the normal distribution
        return _norm_cdf(t)
    t2 = t * t
    tail = 0.5 * _betainc(df / 2.0, 0.5, df / (df + t2), t2 / (df + t2))[0]
    return 1.0 - tail if t > 0 else tail


def _t_sf(t: float, df: float) -> float:
    return _t_cdf(-t, df)


def _t_pdf(t: float, df: float) -> float:
    return math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2) - 0.5 * math.log(df * math.pi)
                    - (df + 1) / 2 * math.log1p(t * t / df))


def _chi2_cdf(x: float, k: float) -> float:
    return _gammainc(k / 2.0, x / 2.0)[0] if x > 0 else 0.0


def _chi2_sf(x: float, k: float) -> float:
    return _gammainc(k / 2.0, x / 2.0)[1] if x > 0 else 1.0


def _chi2_pdf(x: float, k: float) -> float:
    if x < 0:
        return 0.0
    if x == 0:
        return INF if k < 2 else (0.5 if k == 2 else 0.0)
    return math.exp((k / 2 - 1) * math.log(x) - x / 2 - (k / 2) * math.log(2) - math.lgamma(k / 2))


def _f_cdf_sf(x: float, d1: float, d2: float) -> Tuple[float, float]:
    if x <= 0:
        return 0.0, 1.0
    if math.isinf(x):
        return 1.0, 0.0
    denom = d1 * x + d2
    return _betainc(d1 / 2.0, d2 / 2.0, d1 * x / denom, d2 / denom)


def _f_pdf(x: float, d1: float, d2: float) -> float:
    if x < 0:
        return 0.0
    if x == 0:
        return INF if d1 < 2 else (1.0 if d1 == 2 else 0.0)
    log_beta = math.lgamma(d1 / 2) + math.lgamma(d2 / 2) - math.lgamma((d1 + d2) / 2)
    return math.exp(0.5 * (d1 * math.log(d1 * x) + d2 * math.log(d2) - (d1 + d2) * math.log(d1 * x + d2))
                    - math.log(x) - log_beta)


def _invert(cdf: Callable[[float], float], sf: Callable[[float], float], q: float, lo: float, hi: float) -> float:
    """The x with cdf(x) = q for a continuous increasing cdf: bracket, then bisect (sf is used above the median
    so upper-tail quantiles keep their precision). ``lo`` must be at or below the answer for bounded supports."""
    if q > 0.5:
        target = 1.0 - q

        def f(v: float) -> float:
            return target - sf(v)
    else:
        def f(v: float) -> float:
            return cdf(v) - q
    for _ in range(1100):
        if f(lo) <= 0 or lo < -1e300:
            break
        lo = lo * 2 if lo < 0 else lo - 1
    for _ in range(1100):
        if f(hi) >= 0 or hi > 1e300:
            break
        hi = hi * 2 if hi > 0 else hi + 1
    if f(hi) < 0:
        return INF
    for _ in range(3000):
        mid = 0.5 * (lo + hi)
        if not lo < mid < hi:
            break
        if f(mid) < 0:
            lo = mid
        else:
            hi = mid
        if hi - lo <= 4e-16 * max(abs(lo), abs(hi)):
            break
    return 0.5 * (lo + hi)


def _t_ppf(q: float, df: float) -> float:
    if q <= 0:
        return -INF
    if q >= 1:
        return INF
    if q == 0.5:
        return 0.0
    return _invert(lambda v: _t_cdf(v, df), lambda v: _t_sf(v, df), q, -1.0, 1.0)


def _chi2_ppf(q: float, k: float) -> float:
    if q <= 0:
        return 0.0
    if q >= 1:
        return INF
    return _invert(lambda v: _chi2_cdf(v, k), lambda v: _chi2_sf(v, k), q, 0.0, max(1.0, k))


def _f_ppf(q: float, d1: float, d2: float) -> float:
    if q <= 0:
        return 0.0
    if q >= 1:
        return INF
    return _invert(lambda v: _f_cdf_sf(v, d1, d2)[0], lambda v: _f_cdf_sf(v, d1, d2)[1], q, 0.0, 1.0)


# --------------------------------------------------------------------------- #
# Distributions (Probability_Tool)
# --------------------------------------------------------------------------- #
class _Distribution:
    discrete = False
    label = ""
    description = ""
    exact_ok = False

    def __init__(self) -> None:
        self.shown: Dict[str, Any] = {}

    def support(self) -> Tuple[Any, Any]:
        return -INF, INF

    def support_text(self) -> str:
        lo, hi = self.support()
        if self.discrete:
            if math.isinf(hi):
                return f"{lo}, {lo + 1}, {lo + 2}, ..."
            return f"{lo}, {lo + 1}, ..., {hi}" if hi - lo > 2 else ", ".join(str(k) for k in range(lo, hi + 1))
        left = "(-inf" if math.isinf(lo) else f"[{lo:g}"
        right = "inf)" if math.isinf(hi) else f"{hi:g}]"
        return f"{left}, {right}"

    def pdf(self, x: float) -> float:  # pmf for discrete distributions
        raise NotImplementedError

    def cdf(self, x: float) -> float:
        raise NotImplementedError

    def sf(self, x: float) -> float:
        raise NotImplementedError

    def ppf(self, q: float) -> float:
        raise NotImplementedError

    def moments(self) -> Tuple[Any, Any]:
        """(mean, variance): Fractions when exact, floats otherwise, None when undefined."""
        raise NotImplementedError

    def pmf_exact(self, k: int) -> Optional[Fraction]:
        return None


class _Discrete(_Distribution):
    discrete = True

    def ppf(self, q: float) -> float:
        """The smallest k with P(X <= k) >= q."""
        lo, hi = self.support()
        if q <= 0:
            return lo
        if q >= 1:
            return hi
        if self.cdf(lo) >= q:
            return lo
        if math.isinf(hi):
            mean, var = self.moments()
            hi = max(lo + 1, int(float(mean) + 10 * math.sqrt(float(var))) + 1)
            for _ in range(200):
                if self.cdf(hi) >= q:
                    break
                hi = lo + 2 * (hi - lo) + 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.cdf(mid) >= q:
                hi = mid
            else:
                lo = mid
        return hi

    def prob_range(self, lo: Any, hi: Any) -> Tuple[float, Optional[Fraction]]:
        """P(lo <= X <= hi) for integer bounds (lo may be -inf, hi inf), with the exact value when known."""
        s_lo, s_hi = self.support()
        lo, hi = max(lo, s_lo), min(hi, s_hi)
        if lo > hi:
            return 0.0, Fraction(0)
        if self.exact_ok:
            inside = hi - lo + 1
            outside = (lo - s_lo) + (s_hi - hi)
            exact: Optional[Fraction] = None
            if inside <= EXACT_TERMS:
                exact = sum((self.pmf_exact(k) for k in range(int(lo), int(hi) + 1)), Fraction(0))
            elif outside <= EXACT_TERMS:
                exact = 1 - sum((self.pmf_exact(k) for k in range(int(s_lo), int(lo))), Fraction(0))
                if not math.isinf(s_hi):
                    exact -= sum((self.pmf_exact(k) for k in range(int(hi) + 1, int(s_hi) + 1)), Fraction(0))
            if exact is not None:
                return float(exact), exact
        if lo == s_lo:
            p = self.cdf(hi)
        elif hi == s_hi:
            p = self.sf(lo - 1)
        else:
            below = self.cdf(lo - 1)
            p = self.cdf(hi) - below if below < 0.5 else self.sf(lo - 1) - self.sf(hi)
        return max(0.0, min(1.0, p)), None


class _Binomial(_Discrete):
    label = "binomial"
    description = "X = number of successes in n independent trials, each a success with probability p."

    def __init__(self, n: int, p: Fraction) -> None:
        super().__init__()
        self.n, self.pf, self.p = n, p, float(p)
        self.shown = {"n": n, "p": self.p}
        self.exact_ok = n <= EXACT_TERMS

    def support(self) -> Tuple[Any, Any]:
        return 0, self.n

    def pdf(self, k: float) -> float:
        n, p = self.n, self.p
        if k < 0 or k > n or k != int(k):
            return 0.0
        if p == 0 or p == 1:
            return 1.0 if k == (0 if p == 0 else n) else 0.0
        return math.exp(_lchoose(n, k) + k * math.log(p) + (n - k) * math.log1p(-p))

    def _pair(self, k: float) -> Tuple[float, float]:
        n, p = self.n, self.p
        if k < 0:
            return 0.0, 1.0
        if k >= n:
            return 1.0, 0.0
        if p == 0:
            return 1.0, 0.0
        if p == 1:
            return 0.0, 1.0
        return _betainc(n - k, k + 1, float(1 - self.pf), p)

    def cdf(self, k: float) -> float:
        return self._pair(math.floor(k))[0]

    def sf(self, k: float) -> float:
        return self._pair(math.floor(k))[1]

    def pmf_exact(self, k: int) -> Optional[Fraction]:
        return math.comb(self.n, k) * self.pf ** k * (1 - self.pf) ** (self.n - k)

    def moments(self) -> Tuple[Any, Any]:
        return self.n * self.pf, self.n * self.pf * (1 - self.pf)


class _Poisson(_Discrete):
    label = "poisson"
    description = "X = number of events in a fixed interval when events occur at average rate lam."

    def __init__(self, lam: Fraction) -> None:
        super().__init__()
        self.lamf, self.lam = lam, float(lam)
        self.shown = {"lam": self.lam}

    def support(self) -> Tuple[Any, Any]:
        return 0, INF

    def pdf(self, k: float) -> float:
        if k < 0 or k != int(k):
            return 0.0
        return math.exp(k * math.log(self.lam) - self.lam - math.lgamma(k + 1))

    def cdf(self, k: float) -> float:
        k = math.floor(k)
        return 0.0 if k < 0 else _gammainc(k + 1, self.lam)[1]

    def sf(self, k: float) -> float:
        k = math.floor(k)
        return 1.0 if k < 0 else _gammainc(k + 1, self.lam)[0]

    def moments(self) -> Tuple[Any, Any]:
        return self.lamf, self.lamf


class _Geometric(_Discrete):
    label = "geometric"

    def __init__(self, p: Fraction, failures: bool) -> None:
        super().__init__()
        self.pf, self.p, self.offset = p, float(p), 0 if failures else 1
        self.shown = {"p": self.p, "count": "failures" if failures else "trials"}
        self.description = ("X = number of failures before the first success (support 0, 1, 2, ...)." if failures
                            else "X = number of the trial on which the first success occurs (support 1, 2, ...).")
        self.exact_ok = True

    def support(self) -> Tuple[Any, Any]:
        return self.offset, INF

    def pdf(self, k: float) -> float:
        f = k - self.offset
        if f < 0 or k != int(k):
            return 0.0
        if self.p == 1:
            return 1.0 if f == 0 else 0.0
        return self.p * math.exp(f * math.log1p(-self.p))

    def cdf(self, k: float) -> float:
        f = math.floor(k) - self.offset
        if f < 0:
            return 0.0
        return 1.0 if self.p == 1 else -math.expm1((f + 1) * math.log1p(-self.p))

    def sf(self, k: float) -> float:
        f = math.floor(k) - self.offset
        if f < 0:
            return 1.0
        return 0.0 if self.p == 1 else math.exp((f + 1) * math.log1p(-self.p))

    def pmf_exact(self, k: int) -> Optional[Fraction]:
        return self.pf * (1 - self.pf) ** (k - self.offset)

    def moments(self) -> Tuple[Any, Any]:
        q = 1 - self.pf
        return self.offset + q / self.pf, q / self.pf ** 2


class _NegativeBinomial(_Discrete):
    label = "negative_binomial"

    def __init__(self, r: int, p: Fraction, failures: bool) -> None:
        super().__init__()
        self.r, self.pf, self.p = r, p, float(p)
        self.offset = 0 if failures else r
        self.shown = {"r": r, "p": self.p, "count": "failures" if failures else "trials"}
        self.description = (f"X = number of failures before the {r}th success (support 0, 1, 2, ...)." if failures
                            else f"X = number of the trial on which the {r}th success occurs (support {r}, "
                                 f"{r + 1}, ...).")
        self.exact_ok = True

    def support(self) -> Tuple[Any, Any]:
        return self.offset, INF

    def pdf(self, k: float) -> float:
        f = k - self.offset
        if f < 0 or k != int(k):
            return 0.0
        if self.p == 1:
            return 1.0 if f == 0 else 0.0
        return math.exp(math.lgamma(f + self.r) - math.lgamma(f + 1) - math.lgamma(self.r)
                        + self.r * math.log(self.p) + f * math.log1p(-self.p))

    def _pair(self, k: float) -> Tuple[float, float]:
        f = math.floor(k) - self.offset
        if f < 0:
            return 0.0, 1.0
        if self.p == 1:
            return 1.0, 0.0
        return _betainc(self.r, f + 1, self.p, float(1 - self.pf))

    def cdf(self, k: float) -> float:
        return self._pair(k)[0]

    def sf(self, k: float) -> float:
        return self._pair(k)[1]

    def pmf_exact(self, k: int) -> Optional[Fraction]:
        f = k - self.offset
        return math.comb(f + self.r - 1, f) * self.pf ** self.r * (1 - self.pf) ** f

    def moments(self) -> Tuple[Any, Any]:
        q = 1 - self.pf
        return self.offset + self.r * q / self.pf, self.r * q / self.pf ** 2


class _Hypergeometric(_Discrete):
    label = "hypergeometric"
    description = ("X = number of successes in n draws without replacement from a population of N items of which "
                   "K are successes.")

    def __init__(self, N: int, K: int, n: int) -> None:
        super().__init__()
        self.N, self.K, self.n = N, K, n
        self.shown = {"N": N, "K": K, "n": n}
        self.exact_ok = N <= 5000

    def support(self) -> Tuple[Any, Any]:
        return max(0, self.n - (self.N - self.K)), min(self.n, self.K)

    def pdf(self, k: float) -> float:
        lo, hi = self.support()
        if k < lo or k > hi or k != int(k):
            return 0.0
        return math.exp(_lchoose(self.K, k) + _lchoose(self.N - self.K, self.n - k) - _lchoose(self.N, self.n))

    def _pair(self, k: float) -> Tuple[float, float]:
        lo, hi = self.support()
        k = math.floor(k)
        if k < lo:
            return 0.0, 1.0
        if k >= hi:
            return 1.0, 0.0
        if k - lo <= hi - k:
            below = math.fsum(self.pdf(j) for j in range(lo, k + 1))
            return min(1.0, below), max(0.0, 1.0 - below)
        above = math.fsum(self.pdf(j) for j in range(k + 1, hi + 1))
        return max(0.0, 1.0 - above), min(1.0, above)

    def cdf(self, k: float) -> float:
        return self._pair(k)[0]

    def sf(self, k: float) -> float:
        return self._pair(k)[1]

    def pmf_exact(self, k: int) -> Optional[Fraction]:
        return Fraction(math.comb(self.K, k) * math.comb(self.N - self.K, self.n - k), math.comb(self.N, self.n))

    def moments(self) -> Tuple[Any, Any]:
        N, K, n = self.N, self.K, self.n
        mean = Fraction(n * K, N)
        var = Fraction(n * K * (N - K) * (N - n), N * N * (N - 1)) if N > 1 else Fraction(0)
        return mean, var


class _Normal(_Distribution):
    label = "normal"

    def __init__(self, mu: float, sigma: float) -> None:
        super().__init__()
        self.mu, self.sigma = mu, sigma
        self.shown = {"mu": mu, "sigma": sigma}
        self.description = f"Normal (Gaussian) with mean {mu:g} and standard deviation {sigma:g}."

    def pdf(self, x: float) -> float:
        z = (x - self.mu) / self.sigma
        return math.exp(-0.5 * z * z) / (self.sigma * math.sqrt(2 * math.pi))

    def cdf(self, x: float) -> float:
        return _norm_cdf((x - self.mu) / self.sigma)

    def sf(self, x: float) -> float:
        return _norm_sf((x - self.mu) / self.sigma)

    def ppf(self, q: float) -> float:
        return self.mu + self.sigma * _norm_ppf(q)

    def moments(self) -> Tuple[Any, Any]:
        return self.mu, self.sigma ** 2


class _Exponential(_Distribution):
    label = "exponential"

    def __init__(self, rate: float) -> None:
        super().__init__()
        self.rate = rate
        self.shown = {"rate": rate, "scale": 1 / rate}
        self.description = f"Exponential waiting time with rate {rate:g} (mean {1 / rate:g})."

    def support(self) -> Tuple[Any, Any]:
        return 0.0, INF

    def pdf(self, x: float) -> float:
        return self.rate * math.exp(-self.rate * x) if x >= 0 else 0.0

    def cdf(self, x: float) -> float:
        return -math.expm1(-self.rate * x) if x > 0 else 0.0

    def sf(self, x: float) -> float:
        return math.exp(-self.rate * x) if x > 0 else 1.0

    def ppf(self, q: float) -> float:
        return INF if q >= 1 else (0.0 if q <= 0 else -math.log1p(-q) / self.rate)

    def moments(self) -> Tuple[Any, Any]:
        return 1 / self.rate, 1 / self.rate ** 2


class _Uniform(_Distribution):
    label = "uniform"

    def __init__(self, a: float, b: float) -> None:
        super().__init__()
        self.a, self.b = a, b
        self.shown = {"a": a, "b": b}
        self.description = f"Continuous uniform on [{a:g}, {b:g}]."

    def support(self) -> Tuple[Any, Any]:
        return self.a, self.b

    def pdf(self, x: float) -> float:
        return 1 / (self.b - self.a) if self.a <= x <= self.b else 0.0

    def cdf(self, x: float) -> float:
        return min(1.0, max(0.0, (x - self.a) / (self.b - self.a)))

    def sf(self, x: float) -> float:
        return min(1.0, max(0.0, (self.b - x) / (self.b - self.a)))

    def ppf(self, q: float) -> float:
        return self.a + min(1.0, max(0.0, q)) * (self.b - self.a)

    def moments(self) -> Tuple[Any, Any]:
        return (self.a + self.b) / 2, (self.b - self.a) ** 2 / 12


class _StudentT(_Distribution):
    label = "t"

    def __init__(self, df: float) -> None:
        super().__init__()
        self.df = df
        self.shown = {"df": df}
        self.description = f"Student's t with {df:g} degrees of freedom."

    def pdf(self, x: float) -> float:
        return _t_pdf(x, self.df)

    def cdf(self, x: float) -> float:
        return _t_cdf(x, self.df)

    def sf(self, x: float) -> float:
        return _t_sf(x, self.df)

    def ppf(self, q: float) -> float:
        return _t_ppf(q, self.df)

    def moments(self) -> Tuple[Any, Any]:
        df = self.df
        return (0.0 if df > 1 else None), (df / (df - 2) if df > 2 else (INF if df > 1 else None))


class _ChiSquare(_Distribution):
    label = "chi_square"

    def __init__(self, df: float) -> None:
        super().__init__()
        self.df = df
        self.shown = {"df": df}
        self.description = f"Chi-square with {df:g} degrees of freedom."

    def support(self) -> Tuple[Any, Any]:
        return 0.0, INF

    def pdf(self, x: float) -> float:
        return _chi2_pdf(x, self.df)

    def cdf(self, x: float) -> float:
        return _chi2_cdf(x, self.df)

    def sf(self, x: float) -> float:
        return _chi2_sf(x, self.df)

    def ppf(self, q: float) -> float:
        return _chi2_ppf(q, self.df)

    def moments(self) -> Tuple[Any, Any]:
        return self.df, 2 * self.df


class _FDist(_Distribution):
    label = "f"

    def __init__(self, d1: float, d2: float) -> None:
        super().__init__()
        self.d1, self.d2 = d1, d2
        self.shown = {"d1": d1, "d2": d2}
        self.description = f"F distribution with {d1:g} and {d2:g} degrees of freedom."

    def support(self) -> Tuple[Any, Any]:
        return 0.0, INF

    def pdf(self, x: float) -> float:
        return _f_pdf(x, self.d1, self.d2)

    def cdf(self, x: float) -> float:
        return _f_cdf_sf(x, self.d1, self.d2)[0]

    def sf(self, x: float) -> float:
        return _f_cdf_sf(x, self.d1, self.d2)[1]

    def ppf(self, q: float) -> float:
        return _f_ppf(q, self.d1, self.d2)

    def moments(self) -> Tuple[Any, Any]:
        d1, d2 = self.d1, self.d2
        mean = d2 / (d2 - 2) if d2 > 2 else None
        var = 2 * d2 ** 2 * (d1 + d2 - 2) / (d1 * (d2 - 2) ** 2 * (d2 - 4)) if d2 > 4 else None
        return mean, var


_DIST_ALIASES = {
    "binomial": "binomial", "binom": "binomial", "bin": "binomial",
    "poisson": "poisson", "pois": "poisson",
    "geometric": "geometric", "geom": "geometric",
    "hypergeometric": "hypergeometric", "hypergeom": "hypergeometric", "hyper": "hypergeometric",
    "negative_binomial": "negative_binomial", "negativebinomial": "negative_binomial", "negbin": "negative_binomial",
    "nbinom": "negative_binomial", "neg_binomial": "negative_binomial", "pascal": "negative_binomial",
    "normal": "normal", "gaussian": "normal", "norm": "normal", "gauss": "normal",
    "exponential": "exponential", "expon": "exponential", "exp": "exponential",
    "uniform": "uniform", "unif": "uniform", "continuous_uniform": "uniform", "rectangular": "uniform",
    "t": "t", "student": "t", "student_t": "t", "students_t": "t", "student_s_t": "t", "t_distribution": "t",
    "chi_square": "chi_square", "chi2": "chi_square", "chisquare": "chi_square", "chi_squared": "chi_square",
    "chi": "chi_square", "χ2": "chi_square", "χ²": "chi_square", "chi²": "chi_square",
    "f": "f", "fisher": "f", "f_distribution": "f", "snedecor": "f", "fisher_snedecor": "f",
}

_PARAM_NAMES: Dict[str, Tuple[str, ...]] = {
    "n": ("n", "trials", "size", "num_trials", "number_of_trials"),
    "p": ("p", "prob", "probability", "success_probability", "p_success", "success_rate"),
    "lam": ("lam", "lambda", "λ", "lambda_", "mu", "mean", "rate", "expected", "l"),
    "N": ("N", "population", "population_size", "M", "total"),
    "K": ("K", "successes", "success_states", "marked", "good", "special", "successes_in_population"),
    "draws": ("n", "draws", "sample", "sample_size", "drawn"),
    "r": ("r", "successes", "number_of_successes", "n", "k"),
    "mu": ("mu", "mean", "μ", "loc", "location", "m"),
    "sigma": ("sigma", "sd", "std", "σ", "scale", "standard_deviation", "stdev", "s"),
    "variance": ("variance", "var", "sigma2", "sigma_squared", "σ²"),
    "rate": ("rate", "lam", "lambda", "λ", "lambda_"),
    "scale": ("scale", "mean", "beta", "mu", "theta"),
    "a": ("a", "low", "min", "lower", "start", "from", "minimum"),
    "b": ("b", "high", "max", "upper", "end", "to", "maximum"),
    "df": ("df", "nu", "ν", "degrees_of_freedom", "dof", "v", "k"),
    "d1": ("d1", "df1", "dfn", "numerator_df", "df_num", "dfnum", "m"),
    "d2": ("d2", "df2", "dfd", "denominator_df", "df_den", "dfden", "n"),
    "count": ("count", "convention", "counts", "support", "type", "variant"),
}


def _param(params: Dict[str, Any], key: str, required: bool = True) -> Any:
    names = _PARAM_NAMES[key]
    for name in names:
        if name in params and params[name] not in (None, ""):
            return params[name]
    lowered = {str(k).lower(): v for k, v in params.items() if v not in (None, "")}
    for name in names:
        if len(name) > 1 and name.lower() in lowered:
            return lowered[name.lower()]
    if required:
        raise ToolError(f"Missing parameter {names[0]} (also accepted: {', '.join(names[1:4])}).")
    return None


def _parse_params(params: Any) -> Dict[str, Any]:
    if params is None or params == "":
        return {}
    if isinstance(params, dict):
        return dict(params)
    if isinstance(params, str):
        text = params.strip()
        if text.startswith("{"):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    return loaded
            except ValueError:
                pass
        pairs = re.findall(r"([A-Za-zλμσν_][\w²]*)\s*[=:]\s*([^\s,;{}]+)", text[:2000])
        if not pairs:
            raise ToolError("params must be a dict such as {'n': 10, 'p': 0.3} or text such as 'n=10, p=0.3'.")
        return {k: v for k, v in pairs}
    raise ToolError("params must be a dict such as {'n': 10, 'p': 0.3}.")


def _positive(value: Any, name: str, allow_zero: bool = False) -> float:
    number = _to_float(value, name)
    if not math.isfinite(number) or number < 0 or (number == 0 and not allow_zero):
        raise ToolError(f"{name} must be a positive number, not {value}.")
    return number


def _failures(params: Dict[str, Any]) -> bool:
    value = _param(params, "count", required=False)
    if value is None:
        return False
    key = _norm_key(value)
    if key in ("failures", "failure", "failures_before_success", "f", "scipy"):
        return True
    if key in ("trials", "trial", "t", "number_of_trials"):
        return False
    raise ToolError("count must be 'trials' (default: X counts trials up to the success) or 'failures'.")


def _make_distribution(name: str, params: Dict[str, Any], notes: List[str]) -> _Distribution:
    key = _DIST_ALIASES.get(_norm_key(name).replace("distribution", "").strip("_") or _norm_key(name))
    if key is None:
        key = _DIST_ALIASES.get(_norm_key(name))
    if key is None:
        raise ToolError(f"Unknown distribution '{clip(name, 40)}'. Use one of: binomial, poisson, geometric, "
                        "hypergeometric, negative_binomial, normal, exponential, uniform, t, chi_square, f.")
    if key == "binomial":
        n = _to_int(_param(params, "n"), "n", 0, 10 ** 8)
        return _Binomial(n, _to_prob(_param(params, "p"), "p", notes))
    if key == "poisson":
        lam = _to_fraction(_param(params, "lam"), "lam")
        if not 0 < lam <= 10 ** 8:
            raise ToolError("lam (the mean number of events) must be positive and at most 1e8.")
        return _Poisson(lam)
    if key == "geometric":
        p = _to_prob(_param(params, "p"), "p", notes)
        if p == 0:
            raise ToolError("p must be greater than 0 for a geometric distribution.")
        return _Geometric(p, _failures(params))
    if key == "negative_binomial":
        r = _to_int(_param(params, "r"), "r", 1, 10 ** 7)
        p = _to_prob(_param(params, "p"), "p", notes)
        if p == 0:
            raise ToolError("p must be greater than 0 for a negative binomial distribution.")
        return _NegativeBinomial(r, p, _failures(params))
    if key == "hypergeometric":
        N = _to_int(_param(params, "N"), "N (population size)", 1, 10 ** 7)
        K = _to_int(_param(params, "K"), "K (successes in the population)", 0, N)
        n = _to_int(_param(params, "draws"), "n (number of draws)", 0, N)
        dist = _Hypergeometric(N, K, n)
        lo, hi = dist.support()
        if hi - lo > 200_000 and not dist.exact_ok:
            raise ToolError("That hypergeometric support is too large; use a binomial or normal approximation.")
        return dist
    if key == "normal":
        mu = _to_float(_param(params, "mu", required=False) or 0, "mu")
        sigma_value = _param(params, "sigma", required=False)
        if sigma_value is None:
            variance = _param(params, "variance", required=False)
            sigma = math.sqrt(_positive(variance, "variance")) if variance is not None else 1.0
            if variance is None:
                notes.append("No sigma given: using the standard normal (sigma = 1).")
        else:
            sigma = _positive(sigma_value, "sigma")
        if not math.isfinite(mu):
            raise ToolError("mu must be finite.")
        return _Normal(mu, sigma)
    if key == "exponential":
        rate_value = _param(params, "rate", required=False)
        if rate_value is not None:
            return _Exponential(_positive(rate_value, "rate"))
        scale_value = _param(params, "scale", required=False)
        if scale_value is None:
            raise ToolError("Give the exponential rate (events per unit time), e.g. {'rate': 0.5}, or its scale "
                            "(the mean), e.g. {'scale': 2}.")
        return _Exponential(1 / _positive(scale_value, "scale"))
    if key == "uniform":
        a = _to_float(_param(params, "a"), "a")
        b = _to_float(_param(params, "b"), "b")
        if not (math.isfinite(a) and math.isfinite(b) and a < b):
            raise ToolError("The uniform distribution needs finite bounds with a < b.")
        return _Uniform(a, b)
    if key == "t":
        df = _positive(_param(params, "df"), "df")
        return _StudentT(df)
    if key == "chi_square":
        return _ChiSquare(_positive(_param(params, "df"), "df"))
    return _FDist(_positive(_param(params, "d1"), "d1"), _positive(_param(params, "d2"), "d2"))


# Operations and events --------------------------------------------------------
_OP_WORDS = {
    "pmf": "pmf", "pdf": "pmf", "density": "pmf", "mass": "pmf", "probability_mass": "pmf", "point": "pmf",
    "cdf": "cdf", "cumulative": "cdf", "distribution_function": "cdf",
    "sf": "sf", "survival": "sf", "survival_function": "sf", "tail": "sf", "upper_tail": "sf", "ccdf": "sf",
    "le": "<=", "lte": "<=", "at_most": "<=", "no_more_than": "<=", "<=": "<=",
    "lt": "<", "less_than": "<", "fewer_than": "<", "below": "<", "under": "<", "<": "<",
    "ge": ">=", "gte": ">=", "at_least": ">=", "no_less_than": ">=", ">=": ">=",
    "gt": ">", "more_than": ">", "greater_than": ">", "above": ">", "over": ">", ">": ">",
    "eq": "=", "exactly": "=", "equal": "=", "equals": "=", "=": "=",
    "between": "between", "range": "between", "interval": "between", "within": "between",
    "quantile": "quantile", "ppf": "quantile", "inverse": "quantile", "inverse_cdf": "quantile", "icdf": "quantile",
    "percentile": "quantile", "critical_value": "quantile", "percent_point": "quantile",
    "mean": "summary", "variance": "summary", "var": "summary", "std": "summary", "moments": "summary",
    "summary": "summary", "describe": "summary", "expected_value": "summary", "expectation": "summary",
    "median": "summary", "stats": "summary",
    "table": "table", "pmf_table": "table", "distribution_table": "table", "probability_table": "table",
}
_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?(?:\s*/\s*\d+)?|[-+]?inf(?:inity)?"
_VAR = r"[A-Za-z]\w{0,3}"
_CMP = r"<=|>=|<|>|="


def _event(lo: float, lo_incl: bool, hi: float, hi_incl: bool) -> Dict[str, Any]:
    return {"kind": "event", "lo": lo, "lo_incl": lo_incl, "hi": hi, "hi_incl": hi_incl}


def _event_from_op(op: str, value: float) -> Dict[str, Any]:
    return {"<=": _event(-INF, False, value, True), "<": _event(-INF, False, value, False),
            ">=": _event(value, True, INF, False), ">": _event(value, False, INF, False),
            "=": _event(value, True, value, True)}[op]


def _num(text: str, name: str = "bound") -> float:
    return _to_float(re.sub(r"\s+", "", text), name)


def _parse_operation(operation: Any, x: Optional[float], x2: Optional[float], q: Optional[float]) -> Dict[str, Any]:
    raw = str(operation or "").strip()
    if len(raw) > 200:
        raise ToolError("operation is too long; use e.g. 'P(X >= 7)' or 'cdf'.")
    if not raw:
        if q is not None:
            return {"kind": "quantile"}
        if x is not None and x2 is not None:
            return _event(min(x, x2), True, max(x, x2), True)
        if x is not None:
            return {"kind": "point", "highlight": None}
        return {"kind": "summary"}
    text = (raw.replace("≥", ">=").replace("≤", "<=").replace("==", "=").replace("=<", "<=").replace("=>", ">=")
            .replace("⩾", ">=").replace("⩽", "<="))
    key = _norm_key(text)
    op = _OP_WORDS.get(key)
    if op is not None:
        if op in ("pmf", "cdf", "sf"):
            if x is None:
                raise ToolError(f"operation='{raw}' needs x, the value at which to evaluate it.")
            return {"kind": "point", "highlight": op}
        if op in ("<=", "<", ">=", ">", "="):
            if x is None:
                raise ToolError(f"operation='{raw}' needs x, e.g. operation='>=', x=7 (or operation='P(X >= 7)').")
            return _event_from_op(op, x)
        if op == "between":
            if x is None or x2 is None:
                raise ToolError("operation='between' needs x (lower) and x2 (upper), inclusive.")
            return _event(min(x, x2), True, max(x, x2), True)
        if op == "quantile":
            if q is None and x is not None and 0 <= x <= 1:
                q = x
            if q is None:
                raise ToolError("operation='quantile' needs q, a probability such as 0.95.")
            return {"kind": "quantile", "q": q}
        return {"kind": op}
    body = re.sub(r"^(?:P|Pr|Prob)\s*[\[(]\s*(.*?)\s*[\])]$", r"\1", text.strip(), flags=re.I).strip()
    match = re.match(rf"^({_NUM})\s*(<=|<)\s*{_VAR}\s*(<=|<)\s*({_NUM})$", body, re.I)
    if match:
        return _event(_num(match.group(1)), match.group(2) == "<=", _num(match.group(4)), match.group(3) == "<=")
    match = re.match(rf"^({_NUM})\s*(>=|>)\s*{_VAR}\s*(>=|>)\s*({_NUM})$", body, re.I)
    if match:
        return _event(_num(match.group(4)), match.group(3) == ">=", _num(match.group(1)), match.group(2) == ">=")
    match = re.match(rf"^{_VAR}\s*({_CMP})\s*({_NUM})$", body, re.I)
    if match:
        return _event_from_op(match.group(1), _num(match.group(2)))
    match = re.match(rf"^({_NUM})\s*({_CMP})\s*{_VAR}$", body, re.I)
    if match:
        flipped = {"<=": ">=", "<": ">", ">=": "<=", ">": "<", "=": "="}[match.group(2)]
        return _event_from_op(flipped, _num(match.group(1)))
    match = re.match(rf"^({_CMP})\s*({_NUM})$", body)
    if match:
        return _event_from_op(match.group(1), _num(match.group(2)))
    match = re.match(rf"^between\s+({_NUM})\s+and\s+({_NUM})$", body, re.I)
    if match:
        a, b = _num(match.group(1)), _num(match.group(2))
        return _event(min(a, b), True, max(a, b), True)
    match = re.match(rf"^([a-z][a-z ]*?)\s+({_NUM})$", body, re.I)
    if match and _norm_key(match.group(1)) in _OP_WORDS:
        op = _OP_WORDS[_norm_key(match.group(1))]
        if op in ("<=", "<", ">=", ">", "="):
            return _event_from_op(op, _num(match.group(2)))
    raise ToolError(f"Could not read operation '{clip(raw, 60)}'. Use an event such as 'P(X >= 7)', "
                    "'P(2 <= X <= 5)', 'P(X < 1.5)', or one of pmf, pdf, cdf, sf, quantile, table, summary.")


def _event_text(ev: Dict[str, Any]) -> str:
    lo, hi = ev["lo"], ev["hi"]
    if lo == hi:
        return f"P(X = {lo:g})"
    if math.isinf(lo):
        return f"P(X {'<=' if ev['hi_incl'] else '<'} {hi:g})"
    if math.isinf(hi):
        return f"P(X {'>=' if ev['lo_incl'] else '>'} {lo:g})"
    return f"P({lo:g} {'<=' if ev['lo_incl'] else '<'} X {'<=' if ev['hi_incl'] else '<'} {hi:g})"


def _distribution_result(dist: _Distribution, spec: Dict[str, Any], x: Optional[float], q: Optional[float],
                         notes: List[str]) -> Dict[str, Any]:
    mean, var = dist.moments()
    result: Dict[str, Any] = {"action": "distribution", "distribution": dist.label, "parameters": dist.shown,
                              "meaning": dist.description, "support": dist.support_text()}
    exact: Dict[str, Any] = {}
    for label, value in (("mean", mean), ("variance", var)):
        if value is None:
            result[label] = "undefined"
            continue
        if isinstance(value, Fraction):
            if value.denominator != 1 and _exact(value):
                exact[label] = _exact(value)
            value = float(value)
        result[label] = value
    if isinstance(result.get("variance"), float):
        result["std"] = math.sqrt(result["variance"]) if math.isfinite(result["variance"]) else INF
    kind = spec["kind"]
    if kind == "summary":
        result["median"] = dist.ppf(0.5)
    elif kind == "event":
        result["event"] = _event_text(spec)
        if dist.discrete:
            lo, hi = spec["lo"], spec["hi"]
            lo_int = -INF if math.isinf(lo) else (math.ceil(lo) if spec["lo_incl"] else math.floor(lo) + 1)
            hi_int = INF if math.isinf(hi) else (math.floor(hi) if spec["hi_incl"] else math.ceil(hi) - 1)
            prob, exact_prob = dist.prob_range(lo_int, hi_int)  # type: ignore[attr-defined]
            if exact_prob is not None and _exact(exact_prob):
                exact["probability"] = _exact(exact_prob)
            s_lo, s_hi = dist.support()
            if lo_int <= hi_int and (lo_int > s_lo or hi_int < s_hi):
                left = "" if lo_int <= s_lo else f"{lo_int} <= "
                right = "" if hi_int >= s_hi else f" <= {hi_int}"
                result["as_integers"] = f"P({left}X{right})"
        else:
            lo, hi = spec["lo"], spec["hi"]
            if lo == hi:
                prob = 0.0
                notes.append(f"For a continuous distribution P(X = x) is 0; the density at {lo:g} is "
                             f"{dist.pdf(lo):.6g}.")
            elif math.isinf(lo):
                prob = dist.cdf(hi)
            elif math.isinf(hi):
                prob = dist.sf(lo)
            else:
                below = dist.cdf(lo)
                prob = dist.cdf(hi) - below if below < 0.5 else dist.sf(lo) - dist.sf(hi)
            prob = max(0.0, min(1.0, prob))
        result["probability"] = prob
        result["complement"] = 1.0 - prob
    elif kind == "point":
        assert x is not None
        result["x"] = x
        if dist.discrete:
            result["pmf"] = dist.pdf(x)
            k = math.floor(x)
            result["cdf"] = dist.cdf(k)
            result["sf"] = dist.sf(k)
            if dist.exact_ok and x == k:
                lo, hi = dist.support()
                if lo <= k <= hi:
                    pmf_exact = dist.pmf_exact(int(k))
                    if _exact(pmf_exact):
                        exact["pmf"] = _exact(pmf_exact)
                    cdf_value, cdf_exact = dist.prob_range(-INF, k)  # type: ignore[attr-defined]
                    if cdf_exact is not None:
                        result["cdf"], result["sf"] = cdf_value, float(1 - cdf_exact)
                        if _exact(cdf_exact):
                            exact["cdf"] = _exact(cdf_exact)
                            exact["sf"] = _exact(1 - cdf_exact)
            result["meanings"] = {"pmf": f"P(X = {x:g})", "cdf": f"P(X <= {x:g})", "sf": f"P(X > {x:g})"}
        else:
            result["pdf"] = dist.pdf(x)
            result["cdf"] = dist.cdf(x)
            result["sf"] = dist.sf(x)
            result["meanings"] = {"pdf": "density at x (not a probability)", "cdf": f"P(X <= {x:g})",
                                  "sf": f"P(X > {x:g})"}
        if spec.get("highlight"):
            key = spec["highlight"]
            if key == "pmf" and not dist.discrete:
                key = "pdf"
            result["value"] = result[key]
            result["value_is"] = key
    elif kind == "quantile":
        q = spec.get("q", q)
        assert q is not None
        result["q"] = q
        result["quantile"] = dist.ppf(q)
        result["quantile_meaning"] = (f"smallest k with P(X <= k) >= {q:g}" if dist.discrete
                                      else f"x with P(X <= x) = {q:g}")
        if not dist.discrete and 0 < q < 1:
            result["upper_tail_quantile"] = dist.ppf(1 - q)
    elif kind == "table":
        if not dist.discrete:
            raise ToolError("operation='table' is for discrete distributions; use quantile or cdf for "
                            "continuous ones.")
        s_lo, s_hi = dist.support()
        sd = math.sqrt(float(var)) if var is not None else 0.0
        start = int(max(s_lo, math.floor(float(mean) - 4 * sd))) if mean is not None else int(s_lo)
        stop = int(min(s_hi, start + 59))
        rows = []
        for k in range(start, stop + 1):
            rows.append({"k": k, "pmf": dist.pdf(k), "cdf": dist.cdf(k)})
        result["table"] = rows
        if start > s_lo or stop < s_hi:
            notes.append(f"The table shows k = {start}..{stop}; the rest of the support has probability "
                         f"{max(0.0, 1 - (dist.cdf(stop) - (dist.cdf(start - 1) if start > s_lo else 0))):.3g}.")
    if exact:
        result["exact"] = exact
    return result


def _bayes(prior: Any, sensitivity: Any, specificity: Any, false_positive_rate: Any, likelihoods: Any,
           priors: Any, notes: List[str]) -> Dict[str, Any]:
    if likelihoods is not None or isinstance(prior, (list, dict)) or priors is not None:
        return _bayes_general(priors if priors is not None else prior, likelihoods, notes)
    if prior is None or sensitivity is None or (specificity is None and false_positive_rate is None):
        raise ToolError("Bayes needs prior, sensitivity and specificity (or false_positive_rate), e.g. prior=0.01, "
                        "sensitivity=0.9, specificity=0.95; or prior and likelihoods for several hypotheses.")
    p_h = _to_prob(prior, "prior", notes)
    sens = _to_prob(sensitivity, "sensitivity", notes)
    if specificity is not None:
        spec = _to_prob(specificity, "specificity", notes)
        fpr = 1 - spec
    else:
        fpr = _to_prob(false_positive_rate, "false_positive_rate", notes)
        spec = 1 - fpr
    p_pos = sens * p_h + fpr * (1 - p_h)
    p_neg = 1 - p_pos
    post_pos = sens * p_h / p_pos if p_pos else None
    post_neg = (1 - sens) * p_h / p_neg if p_neg else None
    npv = spec * (1 - p_h) / p_neg if p_neg else None
    population = 1000
    while population < 10 ** 9 and (p_h * population < 10 or (1 - p_h) * population * fpr < 1 and fpr > 0):
        population *= 10
    sick = p_h * population
    true_pos = sens * sick
    false_pos = fpr * (population - sick)

    def count(v: Fraction) -> str:
        return f"{float(v):,.0f}" if v == int(v) or float(v) >= 100 else f"{float(v):,.2f}".rstrip("0").rstrip(".")

    def pct(v: Optional[Fraction]) -> str:
        return "undefined" if v is None else f"{100 * float(v):.4g}%"

    explanation = (
        f"Imagine {population:,} people. With a prior of {pct(p_h)}, {count(sick)} have the condition (H) and "
        f"{count(population - sick)} do not. The test is positive for {pct(sens)} of the {count(sick)} "
        f"(sensitivity) = {count(true_pos)} true positives, and for {pct(fpr)} of the {count(population - sick)} "
        f"(false-positive rate = 1 - specificity) = {count(false_pos)} false positives. So of the "
        f"{count(true_pos + false_pos)} positives, {count(true_pos)} truly have it: P(H | +) = {count(true_pos)} / "
        f"{count(true_pos + false_pos)} = {pct(post_pos)}.")
    result: Dict[str, Any] = {
        "action": "bayes",
        "inputs": {"prior": float(p_h), "sensitivity": float(sens), "specificity": float(spec),
                   "false_positive_rate": float(fpr)},
        "p_positive": float(p_pos),
        "posterior_given_positive": None if post_pos is None else float(post_pos),
        "posterior_given_negative": None if post_neg is None else float(post_neg),
        "negative_predictive_value": None if npv is None else float(npv),
        "likelihood_ratio_positive": float(sens / fpr) if fpr else INF,
        "likelihood_ratio_negative": float((1 - sens) / spec) if spec else INF,
        "formula": "P(H|+) = P(+|H)·P(H) / [P(+|H)·P(H) + P(+|¬H)·P(¬H)]",
        "explanation": explanation,
    }
    exact = {k: _exact(v) for k, v in (("p_positive", p_pos), ("posterior_given_positive", post_pos),
                                        ("posterior_given_negative", post_neg),
                                        ("negative_predictive_value", npv)) if v is not None and _exact(v)}
    if exact:
        result["exact"] = exact
    return result


def _bayes_general(priors: Any, likelihoods: Any, notes: List[str]) -> Dict[str, Any]:
    if likelihoods is None:
        raise ToolError("Give likelihoods: P(evidence | H) for each hypothesis, e.g. likelihoods=[0.5, 0.9] with "
                        "prior=[0.7, 0.3], or likelihoods={'fair': 0.5, 'biased': 0.9}.")

    def as_named(value: Any, name: str) -> Tuple[List[str], List[Any]]:
        if isinstance(value, dict):
            return [str(k) for k in value], list(value.values())
        if isinstance(value, str):
            parsed = _parse_params(value) if re.search(r"[=:]", value) else None
            if parsed:
                return list(parsed), list(parsed.values())
            items = [t for t in _SPLIT_RE.split(value.strip().strip("[]")) if t]
            return [], items
        if isinstance(value, (list, tuple)):
            return [], list(value)
        return [], [value]

    like_names, like_values = as_named(likelihoods, "likelihoods")
    if not 1 <= len(like_values) <= 100:
        raise ToolError("Give between 1 and 100 likelihoods.")
    likes = [_to_prob(v, "likelihood", notes) for v in like_values]
    if priors is None:
        prior_names, prior_values = list(like_names), [Fraction(1, len(likes))] * len(likes)
        notes.append("No priors given: all hypotheses are taken as equally likely.")
    else:
        prior_names, prior_values = as_named(priors, "prior")
    if like_names and prior_names:
        missing = [n for n in like_names if n not in prior_names]
        if missing:
            raise ToolError(f"No prior for hypothesis {missing[0]!r}; prior and likelihoods need the same names.")
        prior_values = [prior_values[prior_names.index(n)] for n in like_names]
    names = like_names or prior_names or [f"H{i + 1}" for i in range(len(likes))]
    if len(prior_values) != len(likes):
        raise ToolError(f"There are {len(prior_values)} priors but {len(likes)} likelihoods; they must match.")
    pri = [_to_prob(v, "prior", notes) for v in prior_values]
    total_prior = sum(pri, Fraction(0))
    if total_prior == 0:
        raise ToolError("The priors sum to 0.")
    if total_prior != 1:
        if len(pri) == 1 and total_prior < 1:
            raise ToolError("With a single hypothesis, also give the likelihood under its alternative, e.g. "
                            "prior=[0.3, 0.7], likelihoods=[0.9, 0.2].")
        notes.append(f"The priors summed to {float(total_prior):.6g}, so they were normalized.")
        pri = [p / total_prior for p in pri]
    joint = [p * like for p, like in zip(pri, likes, strict=False)]
    evidence = sum(joint, Fraction(0))
    if evidence == 0:
        raise ToolError("The evidence has probability 0 under every hypothesis, so the posterior is undefined.")
    posts = [j / evidence for j in joint]
    rows = []
    for name, p, like, j, post in zip(names, pri, likes, joint, posts, strict=False):
        row = {"hypothesis": name, "prior": float(p), "likelihood": float(like), "prior_x_likelihood": float(j),
               "posterior": float(post)}
        if _exact(post) and post.denominator != 1:
            row["posterior_exact"] = _exact(post)
        rows.append(row)
    best = max(rows, key=lambda r: r["posterior"])
    lines = " + ".join(f"{float(p):.4g}·{float(like):.4g}" for p, like in zip(pri, likes, strict=False))
    return {"action": "bayes", "hypotheses": rows, "p_evidence": float(evidence),
            "p_evidence_exact": _exact(evidence),
            "formula": "P(H_i | E) = P(E | H_i)·P(H_i) / Σ_j P(E | H_j)·P(H_j)",
            "explanation": f"P(E) = {lines} = {float(evidence):.6g}. Each posterior is its prior × likelihood "
                           f"divided by P(E). Most probable after the evidence: {best['hypothesis']} "
                           f"({100 * best['posterior']:.4g}%)."}


def _expected_value(values: Any, probabilities: Any, notes: List[str]) -> Dict[str, Any]:
    if isinstance(values, dict) and probabilities is None:
        raw_values, raw_probs = list(values.keys()), list(values.values())
    else:
        raw_values = list(values.values()) if isinstance(values, dict) else values
        raw_probs = probabilities
        if isinstance(raw_values, str):
            raw_values = _split_text(raw_values, "values")
        if isinstance(raw_probs, str):
            raw_probs = _split_text(raw_probs, "probabilities")
        if raw_probs is None:
            raise ToolError("Give probabilities for the values, e.g. values=[0, 1, 2], probabilities=[0.5, 0.3, "
                            "0.2], or values={0: 0.5, 1: 0.3, 2: 0.2}.")
    if not isinstance(raw_values, (list, tuple)) or not isinstance(raw_probs, (list, tuple)):
        raise ToolError("values and probabilities must be lists.")
    if len(raw_values) != len(raw_probs) or not raw_values:
        raise ToolError(f"There are {len(raw_values)} values but {len(raw_probs)} probabilities; they must match.")
    if len(raw_values) > 10_000:
        raise ToolError("At most 10,000 outcomes are supported.")
    xs = [_to_fraction(v, "value") for v in raw_values]
    ps = [_to_fraction(p, "probability") for p in raw_probs]
    if any(p < 0 for p in ps):
        raise ToolError("Probabilities cannot be negative.")
    total = sum(ps, Fraction(0))
    if total == 0:
        raise ToolError("The probabilities sum to 0.")
    if abs(total - 1) > Fraction(1, 10 ** 9):
        notes.append(f"The probabilities summed to {float(total):.6g}; they were treated as weights and "
                     "normalized.")
    ps = [p / total for p in ps]
    mean = sum((x * p for x, p in zip(xs, ps, strict=False)), Fraction(0))
    second = sum((x * x * p for x, p in zip(xs, ps, strict=False)), Fraction(0))
    var = second - mean * mean
    result: Dict[str, Any] = {"action": "expected_value", "outcomes": len(xs), "mean": float(mean),
                              "e_x_squared": float(second), "variance": float(var),
                              "std": math.sqrt(max(0.0, float(var))),
                              "formula": "E[X] = Σ x·p(x); Var(X) = E[X²] - E[X]²"}
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    cumulative = Fraction(0)
    for i in order:
        cumulative += ps[i]
        if cumulative >= Fraction(1, 2):
            result["median"] = float(xs[i])
            break
    top = max(ps)
    result["modes"] = [float(xs[i]) for i in order if ps[i] == top][:10]
    exact = {k: _exact(v) for k, v in (("mean", mean), ("variance", var), ("e_x_squared", second))
             if _exact(v) and v.denominator != 1}
    if exact:
        result["exact"] = exact
    return result


def _birthday(people: Any, days: Any, target: Any, notes: List[str]) -> Dict[str, Any]:
    d = _to_int(days if days not in (None, "") else 365, "days", 1, 10 ** 9)
    result: Dict[str, Any] = {"action": "birthday", "days": d,
                              "assumption": "Birthdays are independent and equally likely over the days."}
    if people not in (None, ""):
        n = _to_int(people, "people", 0, 10 ** 7)
        if n > d:
            p_distinct = 0.0
        else:
            p_distinct = math.exp(math.fsum(math.log1p(-i / d) for i in range(n))) if n <= 10 ** 6 \
                else math.exp(-n * (n - 1) / (2 * d))
        result.update({
            "people": n,
            "p_shared": 1.0 - p_distinct,
            "p_all_distinct": p_distinct,
            "approximation": -math.expm1(-n * (n - 1) / (2 * d)),
            "expected_shared_pairs": n * (n - 1) / (2 * d),
            "p_someone_shares_a_given_persons_day": -math.expm1((n - 1) * math.log1p(-1 / d)) if n > 0 and d > 1
            else 0.0,
            "formula": f"P(shared) = 1 - ∏_(i=0..n-1) (d - i)/d with n = {n}, d = {d}",
        })
    if target not in (None, ""):
        goal = float(_to_prob(target, "target", notes))
        if goal >= 1:
            result["people_needed"] = d + 1
        else:
            log_distinct, n = 0.0, 0
            limit = min(d + 1, 2_000_000)
            while n < limit and 1 - math.exp(log_distinct) < goal:
                log_distinct += math.log1p(-n / d) if n < d else -INF
                n += 1
            result["target"] = goal
            result["people_needed"] = n
    if "people" not in result and "people_needed" not in result:
        raise ToolError("Give people (group size) and/or target (a probability such as 0.5) for the birthday "
                        "problem.")
    return result


_COMB_OPS = {
    "ncr": "ncr", "combinations": "ncr", "combination": "ncr", "choose": "ncr", "comb": "ncr", "c": "ncr",
    "binomial_coefficient": "ncr", "n_choose_r": "ncr", "n_choose_k": "ncr", "nck": "ncr",
    "npr": "npr", "permutations": "npr", "permutation": "npr", "perm": "npr", "arrangements": "npr",
    "p": "npr", "npk": "npr", "variations": "npr",
    "permutations_with_repetition": "power", "with_repetition": "power", "sequences": "power", "power": "power",
    "arrangements_with_repetition": "power", "n_to_the_r": "power", "words": "power",
    "combinations_with_repetition": "multiset", "multiset": "multiset", "multichoose": "multiset",
    "stars_and_bars": "multiset", "combinations_with_replacement": "multiset",
    "multinomial": "multinomial", "multinomial_coefficient": "multinomial", "anagrams": "multinomial",
    "word_arrangements": "multinomial", "permutations_of_multiset": "multinomial", "letter_arrangements": "multinomial",
    "derangements": "derangement", "derangement": "derangement", "subfactorial": "derangement",
    "factorial": "factorial", "fact": "factorial", "!": "factorial",
    "circular_permutations": "circular", "circular": "circular", "round_table": "circular",
}


def _combinatorics(operation: str, n: Any, r: Any, counts: Any) -> Dict[str, Any]:
    key = _norm_key(operation)
    op = _COMB_OPS.get(key) or _COMB_OPS.get(key.replace("_", ""))
    if op is None:
        if counts is not None:
            op = "multinomial"
        else:
            raise ToolError("Unknown combinatorics operation. Use nCr, nPr, permutations_with_repetition, "
                            "combinations_with_repetition, multinomial, derangements, factorial or circular.")
    result: Dict[str, Any] = {"action": "combinatorics", "operation": op}
    if op == "multinomial":
        if counts is None:
            raise ToolError("multinomial needs counts, e.g. counts=[4, 4, 2, 1], or a word, e.g. "
                            "counts='MISSISSIPPI'.")
        if isinstance(counts, str) and re.search(r"[A-Za-z]", counts) and not re.fullmatch(r"[\d\s,;\[\]]+",
                                                                                            counts):
            word = re.sub(r"\s+", "", counts)
            if len(word) > 10_000:
                raise ToolError("The word is too long.")
            letters = Counter(word.upper())
            sizes = list(letters.values())
            result["word"] = word
            result["letter_counts"] = dict(sorted(letters.items(), key=lambda kv: (-kv[1], kv[0])))
        else:
            raw = counts if isinstance(counts, (list, tuple)) else _split_text(str(counts), "counts")
            sizes = [_to_int(c, "count", 0, 10 ** 5) for c in raw]
        total = sum(sizes)
        if total > 10 ** 5 or not sizes:
            raise ToolError("counts must be non-empty and sum to at most 100,000.")
        value = math.factorial(total)
        for size in sizes:
            value //= math.factorial(size)
        result.update({"n": total, "counts": sizes, "value": value,
                       "formula": f"{total}! / (" + "·".join(f"{s}!" for s in sizes[:20]) +
                                  ("·…" if len(sizes) > 20 else "") + ")"})
    else:
        n_value = _to_int(n, "n", 0, 100_000)
        if op in ("ncr", "power", "multiset") and r in (None, ""):
            raise ToolError(f"{operation} needs n and r, e.g. n=52, r=5.")
        r_value = _to_int(r, "r", 0, 100_000) if r not in (None, "") else None
        result["n"] = n_value
        if r_value is not None:
            result["r"] = r_value
        if op == "ncr":
            value = math.comb(n_value, r_value)
            result["formula"] = f"C({n_value}, {r_value}) = {n_value}! / ({r_value}!·{n_value - r_value}!)" \
                if r_value <= n_value else "0 (r > n)"
        elif op == "npr":
            r_value = n_value if r_value is None else r_value
            value = math.perm(n_value, r_value)
            result["formula"] = f"P({n_value}, {r_value}) = {n_value}! / {n_value - r_value}!" \
                if r_value <= n_value else "0 (r > n)"
        elif op == "power":
            if r_value * max(1, n_value.bit_length()) > 2_000_000:
                raise ToolError("n^r is too large to compute exactly.")
            value = n_value ** r_value
            result["formula"] = f"{n_value}^{r_value} (ordered, repetition allowed)"
        elif op == "multiset":
            value = math.comb(n_value + r_value - 1, r_value) if n_value > 0 else int(r_value == 0)
            result["formula"] = f"C({n_value} + {r_value} - 1, {r_value}) (unordered, repetition allowed)"
        elif op == "derangement":
            if n_value > 5000:
                raise ToolError("Derangements are supported up to n = 5000.")
            value = 1
            for i in range(1, n_value + 1):
                value = i * value + (-1) ** i
            result["formula"] = "!n = n·!(n-1) + (-1)^n ≈ n!/e"
            result["probability_random_permutation_is_derangement"] = \
                value / math.factorial(n_value) if n_value <= 170 else 1 / math.e
        elif op == "factorial":
            value = math.factorial(n_value)
            result["formula"] = f"{n_value}!"
        else:  # circular
            value = math.factorial(n_value - 1) if n_value > 0 else 1
            result["formula"] = f"({n_value} - 1)! (rotations counted once)"
        result["value"] = value
    value = result["value"]
    result["digits"] = len(str(value)) if value.bit_length() < 13_000 else math.floor(_log10_int(value)) + 1
    if value >= 10 ** 15:
        result["value_scientific"] = _sci(_log10_int(value))
    return result


# --------------------------------------------------------------------------- #
# Statistics helpers
# --------------------------------------------------------------------------- #
def _quantile_sorted(s: Sequence[float], fraction: float, method: str = "linear") -> float:
    n = len(s)
    if n == 1:
        return s[0]
    if method == "nearest_rank":
        return s[max(1, math.ceil(fraction * n)) - 1]
    h = (n + 1) * fraction - 1 if method == "exclusive" else (n - 1) * fraction
    h = min(max(h, 0.0), n - 1.0)
    lo = math.floor(h)
    hi = min(lo + 1, n - 1)
    return s[lo] + (h - lo) * (s[hi] - s[lo])


def _mean_sd(xs: Sequence[float]) -> Tuple[float, float]:
    mean = math.fsum(xs) / len(xs)
    var = math.fsum((v - mean) ** 2 for v in xs) / (len(xs) - 1) if len(xs) > 1 else 0.0
    return mean, math.sqrt(var)


def _t_pvalue(t: float, df: float, alternative: str) -> float:
    if alternative == "greater":
        return _t_sf(t, df)
    if alternative == "less":
        return _t_cdf(t, df)
    return min(1.0, 2.0 * _t_sf(abs(t), df))


def _alternative(value: Any) -> str:
    key = _norm_key(value or "two-sided")
    if key in ("two_sided", "two", "both", "two_tailed", "ne", "!=", "not_equal", "2", "two_tail"):
        return "two-sided"
    if key in ("greater", ">", "larger", "right", "upper", "gt", "one_sided_greater", "greater_than"):
        return "greater"
    if key in ("less", "<", "smaller", "left", "lower", "lt", "one_sided_less", "less_than"):
        return "less"
    raise ToolError("alternative must be 'two-sided', 'greater' or 'less'.")


def _conclusion(p: float, alpha: float, h0: str) -> str:
    if p < alpha:
        return f"p = {p:.4g} < alpha = {alpha:g}: reject H0 ({h0})."
    return f"p = {p:.4g} >= alpha = {alpha:g}: do not reject H0 ({h0})."


def _ranks(values: Sequence[float]) -> List[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    mx, my = math.fsum(xs) / len(xs), math.fsum(ys) / len(ys)
    sxx = math.fsum((a - mx) ** 2 for a in xs)
    syy = math.fsum((b - my) ** 2 for b in ys)
    if sxx == 0 or syy == 0:
        raise ToolError("One of the variables is constant, so the correlation is undefined.")
    sxy = math.fsum((a - mx) * (b - my) for a, b in zip(xs, ys, strict=False))
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


def _strength(r: float) -> str:
    size = abs(r)
    word = "negligible" if size < 0.1 else "weak" if size < 0.3 else "moderate" if size < 0.5 else "strong"
    if size < 0.1:
        return word
    return f"{word} {'positive' if r > 0 else 'negative'}"


def _corr_test(r: float, n: int) -> Tuple[Optional[float], float]:
    if n <= 2:
        return None, 1.0
    if abs(r) >= 1.0:
        return INF if r > 0 else -INF, 0.0
    t = r * math.sqrt((n - 2) / (1 - r * r))
    return t, min(1.0, 2 * _t_sf(abs(t), n - 2))


def _describe(xs: List[float], alpha: float, notes: List[str]) -> Dict[str, Any]:
    n = len(xs)
    s = sorted(xs)
    mean = math.fsum(xs) / n
    dev = [v - mean for v in xs]
    ss = math.fsum(d * d for d in dev)
    var_p = ss / n
    var_s = ss / (n - 1) if n > 1 else None
    sd_s = math.sqrt(var_s) if var_s is not None else None
    q1, median, q3 = (_quantile_sorted(s, f) for f in (0.25, 0.5, 0.75))
    iqr = q3 - q1
    low_fence, high_fence = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    iqr_outliers = [v for v in s if v < low_fence or v > high_fence]
    counts = Counter(xs)
    top = max(counts.values())
    modes = sorted(v for v, c in counts.items() if c == top)
    result: Dict[str, Any] = {"action": "describe", "n": n, "sum": math.fsum(xs), "mean": mean, "median": median}
    if top == 1 and n > 1:
        result["modes"] = []
        notes.append("No value repeats, so there is no mode.")
    else:
        result["modes"] = modes[:10]
        result["mode_frequency"] = top
        if len(modes) > 10:
            result["mode_count"] = len(modes)
    result.update({
        "std_sample": sd_s, "std_population": math.sqrt(var_p),
        "variance_sample": var_s, "variance_population": var_p,
        "min": s[0], "max": s[-1], "range": s[-1] - s[0],
        "q1": q1, "q3": q3, "iqr": iqr,
        "outliers_iqr": {"lower_fence": low_fence, "upper_fence": high_fence, "count": len(iqr_outliers),
                         "values": iqr_outliers[:20]},
    })
    if sd_s:
        z_out = sorted((v for v in xs if abs(v - mean) > 3 * sd_s), key=lambda v: -abs(v - mean))
        result["outliers_z"] = {"rule": "|z| > 3 using the sample standard deviation", "count": len(z_out),
                                "values": z_out[:20]}
    if n >= 3 and var_p > 0:
        g1 = (math.fsum(d ** 3 for d in dev) / n) / var_p ** 1.5
        result["skewness"] = g1 * math.sqrt(n * (n - 1)) / (n - 2)
    if n >= 4 and var_p > 0:
        g2 = (math.fsum(d ** 4 for d in dev) / n) / var_p ** 2 - 3
        result["excess_kurtosis"] = ((n + 1) * g2 + 6) * (n - 1) / ((n - 2) * (n - 3))
    if sd_s is not None:
        if mean != 0:
            result["coefficient_of_variation"] = sd_s / abs(mean)
        se = sd_s / math.sqrt(n)
        result["standard_error"] = se
        t_crit = _t_ppf(1 - alpha / 2, n - 1)
        result[f"ci_mean_{round(100 * (1 - alpha), 4):g}%"] = [mean - t_crit * se, mean + t_crit * se]
    else:
        notes.append("With one value the spread, standard error and confidence interval are undefined.")
    notes.append("Quartiles use linear interpolation between order statistics (Hyndman-Fan type 7, the default of "
                 "NumPy, R and Excel QUARTILE.INC). Skewness is the adjusted Fisher-Pearson G1 and excess kurtosis "
                 "G2 (as Excel SKEW/KURT). The CI uses the t distribution with n - 1 df; CV = sample sd / |mean|.")
    return result


def _histogram(xs: List[float], bins: Any, notes: List[str]) -> Dict[str, Any]:
    s = sorted(xs)
    n, lo, hi = len(s), s[0], s[-1]
    edges: Optional[List[float]] = None
    rule = ""
    if isinstance(bins, (list, tuple)) or (isinstance(bins, str) and len(_split_text(bins, "bins")) > 1):
        edges = sorted(set(_numbers(bins, "bins", notes, minimum=2)))
        if len(edges) < 2 or len(edges) > 201:
            raise ToolError("Explicit bin edges need between 2 and 201 distinct values.")
        rule = "given edges"
    else:
        count: Optional[int] = None
        key = _norm_key(bins) if isinstance(bins, str) else ""
        if bins not in (None, "") and not (isinstance(bins, str) and not re.match(r"^\d+$", bins.strip())):
            count = _to_int(bins, "bins", 1, 200)
            rule = f"{count} equal-width bins"
        elif key in ("", "auto", "fd", "freedman", "freedman_diaconis"):
            iqr = _quantile_sorted(s, 0.75) - _quantile_sorted(s, 0.25)
            if iqr > 0 and hi > lo:
                width = 2 * iqr / n ** (1 / 3)
                count = max(1, math.ceil((hi - lo) / width))
                rule = "Freedman-Diaconis (width = 2·IQR·n^(-1/3))"
            else:
                count = math.ceil(math.log2(n)) + 1 if n > 1 else 1
                rule = "Sturges (IQR is 0, so Freedman-Diaconis does not apply)"
        elif key == "sturges":
            count, rule = (math.ceil(math.log2(n)) + 1 if n > 1 else 1), "Sturges (ceil(log2 n) + 1)"
        elif key in ("sqrt", "square_root"):
            count, rule = math.ceil(math.sqrt(n)), "square root (ceil(sqrt n))"
        elif key == "rice":
            count, rule = math.ceil(2 * n ** (1 / 3)), "Rice (ceil(2·n^(1/3)))"
        elif key == "scott":
            sd = _mean_sd(s)[1]
            count = max(1, math.ceil((hi - lo) / (3.49 * sd / n ** (1 / 3)))) if sd > 0 and hi > lo else 1
            rule = "Scott (width = 3.49·sd·n^(-1/3))"
        else:
            raise ToolError("bins must be a count, a rule ('fd', 'sturges', 'sqrt', 'rice', 'scott') or a list of "
                            "edges.")
        if count > 100:
            notes.append(f"The rule asked for {count} bins; capped at 100.")
            count = 100
        if hi == lo:
            edges = [lo - 0.5, hi + 0.5]
            count = 1
        else:
            edges = [lo + i * (hi - lo) / count for i in range(count + 1)]
            edges[-1] = hi
    k = len(edges) - 1
    counts = [0] * k
    outside = 0
    for v in s:
        if v < edges[0] or v > edges[-1]:
            outside += 1
            continue
        idx = min(bisect.bisect_right(edges, v) - 1, k - 1)
        counts[idx] += 1
    result: Dict[str, Any] = {"action": "histogram", "n": n, "rule": rule, "bins": k, "edges": edges,
                              "counts": counts, "relative_frequencies": [c / n for c in counts]}
    if outside:
        result["outside_edges"] = outside
    if k <= 40:
        peak = max(counts) or 1
        result["chart"] = [f"[{edges[i]:.4g}, {edges[i + 1]:.4g}{']' if i == k - 1 else ')'} "
                           f"{'#' * round(30 * c / peak)} {c}" for i, c in enumerate(counts)]
    notes.append("Bins are half-open [a, b) except the last, which includes its upper edge.")
    return result


def _regression(xs: List[float], ys: List[float], predict: Any, alpha: float, notes: List[str]) -> Dict[str, Any]:
    n = len(xs)
    mx, my = math.fsum(xs) / n, math.fsum(ys) / n
    sxx = math.fsum((a - mx) ** 2 for a in xs)
    if sxx == 0:
        raise ToolError("All x values are equal, so the slope is undefined.")
    sxy = math.fsum((a - mx) * (b - my) for a, b in zip(xs, ys, strict=False))
    syy = math.fsum((b - my) ** 2 for b in ys)
    slope = sxy / sxx
    intercept = my - slope * mx
    residuals = [b - (intercept + slope * a) for a, b in zip(xs, ys, strict=False)]
    sse = math.fsum(e * e for e in residuals)
    df = n - 2
    r2 = 1 - sse / syy if syy > 0 else 1.0
    s = math.sqrt(sse / df)
    se_slope = s / math.sqrt(sxx)
    se_intercept = s * math.sqrt(1 / n + mx * mx / sxx)
    t_crit = _t_ppf(1 - alpha / 2, df)
    level = f"{round(100 * (1 - alpha), 4):g}%"
    result: Dict[str, Any] = {"action": "regression", "n": n,
                              "equation": f"y = {intercept:.6g} {'+' if slope >= 0 else '-'} {abs(slope):.6g}·x",
                              "slope": slope, "intercept": intercept, "r": _pearson(xs, ys) if syy > 0 else 1.0,
                              "r_squared": r2, "adjusted_r_squared": 1 - (1 - r2) * (n - 1) / df if df > 0 else None,
                              "residual_std_error": s, "df": df, "se_slope": se_slope, "se_intercept": se_intercept}
    if se_slope > 0:
        t_slope = slope / se_slope
        result["t_slope"] = t_slope
        result["p_value_slope"] = _t_pvalue(t_slope, df, "two-sided")
        t_int = intercept / se_intercept if se_intercept > 0 else INF
        result["p_value_intercept"] = _t_pvalue(t_int, df, "two-sided") if math.isfinite(t_int) else 0.0
        result["f_statistic"] = t_slope ** 2
        result["conclusion"] = _conclusion(result["p_value_slope"], alpha, "slope = 0")
    else:
        result["p_value_slope"] = 0.0
        notes.append("The points lie exactly on a line (residuals are 0).")
    result[f"ci_slope_{level}"] = [slope - t_crit * se_slope, slope + t_crit * se_slope]
    result[f"ci_intercept_{level}"] = [intercept - t_crit * se_intercept, intercept + t_crit * se_intercept]
    if predict not in (None, ""):
        points = _numbers(predict, "predict", notes)[:50]
        rows = []
        for x0 in points:
            y_hat = intercept + slope * x0
            se_mean = s * math.sqrt(1 / n + (x0 - mx) ** 2 / sxx)
            se_pred = s * math.sqrt(1 + 1 / n + (x0 - mx) ** 2 / sxx)
            row = {"x": x0, "y_hat": y_hat, f"ci_mean_{level}": [y_hat - t_crit * se_mean, y_hat + t_crit * se_mean],
                   f"prediction_interval_{level}": [y_hat - t_crit * se_pred, y_hat + t_crit * se_pred]}
            if x0 < min(xs) or x0 > max(xs):
                row["warning"] = "extrapolation outside the observed x range"
            rows.append(row)
        result["predictions"] = rows
    notes.append("Ordinary least squares with one predictor; inference assumes independent, normal residuals with "
                 "constant variance.")
    return result


def _ttest(xs: List[float], ys: Optional[List[float]], mu: float, test: str, alternative: str, alpha: float,
           notes: List[str]) -> Dict[str, Any]:
    level = f"{round(100 * (1 - alpha), 4):g}%"
    result: Dict[str, Any] = {"action": "ttest", "alternative": alternative, "alpha": alpha}
    if test in ("one_sample", "paired"):
        if test == "paired":
            assert ys is not None
            diffs = [a - b for a, b in zip(xs, ys, strict=False)]
            result.update({"test": "paired t-test", "mean_data": math.fsum(xs) / len(xs),
                           "mean_data2": math.fsum(ys) / len(ys)})
            sample, label = diffs, "mean difference (data - data2)"
        else:
            result["test"] = "one-sample t-test"
            sample, label = xs, "mean"
        n = len(sample)
        if n < 2:
            raise ToolError("A t-test needs at least 2 values.")
        mean, sd = _mean_sd(sample)
        if sd == 0:
            raise ToolError("All values (or differences) are identical, so the t statistic is undefined.")
        se = sd / math.sqrt(n)
        t = (mean - mu) / se
        df = n - 1
        p = _t_pvalue(t, df, alternative)
        t_crit = _t_ppf(1 - alpha / 2, df)
        sign = {"two-sided": "≠", "greater": ">", "less": "<"}[alternative]
        result.update({"n": n, label.split(" (")[0].replace(" ", "_"): mean, "sd": sd, "standard_error": se,
                       "mu0": mu, "t": t, "df": df, "p_value": p,
                       f"ci_{label.split(' (')[0].replace(' ', '_')}_{level}": [mean - t_crit * se, mean + t_crit * se],
                       "cohens_d": (mean - mu) / sd,
                       "hypotheses": f"H0: {label} = {mu:g}; H1: {label} {sign} {mu:g}",
                       "conclusion": _conclusion(p, alpha, f"{label} = {mu:g}")})
        return result
    assert ys is not None
    n1, n2 = len(xs), len(ys)
    if n1 < 2 or n2 < 2:
        raise ToolError("A two-sample t-test needs at least 2 values in each sample.")
    m1, s1 = _mean_sd(xs)
    m2, s2 = _mean_sd(ys)
    v1, v2 = s1 * s1, s2 * s2
    pooled_sd = math.sqrt(((n1 - 1) * v1 + (n2 - 1) * v2) / (n1 + n2 - 2))
    if test == "student":
        if pooled_sd == 0:
            raise ToolError("Both samples are constant, so the t statistic is undefined.")
        se = pooled_sd * math.sqrt(1 / n1 + 1 / n2)
        df = float(n1 + n2 - 2)
        result["test"] = "two-sample Student t-test (pooled variance)"
    else:
        se = math.sqrt(v1 / n1 + v2 / n2)
        if se == 0:
            raise ToolError("Both samples are constant, so the t statistic is undefined.")
        df = (v1 / n1 + v2 / n2) ** 2 / ((v1 / n1) ** 2 / (n1 - 1) + (v2 / n2) ** 2 / (n2 - 1))
        result["test"] = "two-sample Welch t-test (unequal variances)"
    diff = m1 - m2
    t = (diff - mu) / se
    p = _t_pvalue(t, df, alternative)
    t_crit = _t_ppf(1 - alpha / 2, df)
    d = (diff - mu) / pooled_sd if pooled_sd > 0 else None
    sign = {"two-sided": "≠", "greater": ">", "less": "<"}[alternative]
    result.update({
        "n1": n1, "n2": n2, "mean1": m1, "mean2": m2, "sd1": s1, "sd2": s2, "mean_difference": diff,
        "standard_error": se, "t": t, "df": df, "p_value": p,
        f"ci_mean_difference_{level}": [diff - t_crit * se, diff + t_crit * se],
        "cohens_d": d, "hedges_g": d * (1 - 3 / (4 * (n1 + n2) - 9)) if d is not None else None,
        "hypotheses": f"H0: mean1 - mean2 = {mu:g}; H1: mean1 - mean2 {sign} {mu:g}",
        "conclusion": _conclusion(p, alpha, f"mean1 - mean2 = {mu:g}"),
    })
    notes.append("Cohen's d uses the pooled standard deviation.")
    return result


def _chi_square(table: Any, expected: Any, alpha: float, notes: List[str]) -> Dict[str, Any]:
    rows_raw, row_labels, col_labels = _parse_rows(table, "table")
    if len(rows_raw) > 50 or len(rows_raw[0]) > 50:
        raise ToolError("The table is limited to 50 x 50 cells.")
    rows = [[_to_float(v, "table cell") for v in row] for row in rows_raw]
    if any(v < 0 or not math.isfinite(v) for row in rows for v in row):
        raise ToolError("Counts must be finite and non-negative.")
    if len(rows) == 1 or len(rows[0]) == 1:
        observed = [v for row in rows for v in row]
        k = len(observed)
        total = math.fsum(observed)
        if k < 2 or total <= 0:
            raise ToolError("A goodness-of-fit test needs at least 2 categories and a positive total.")
        if expected not in (None, ""):
            props = _numbers(expected, "data2 (expected)", notes)
            if len(props) != k or any(p < 0 for p in props) or math.fsum(props) <= 0:
                raise ToolError(f"Give {k} non-negative expected counts or proportions in data2.")
            exp = [p / math.fsum(props) * total for p in props]
            source = "given proportions (rescaled to the observed total)"
        else:
            exp = [total / k] * k
            source = "uniform (all categories equally likely)"
        if any(e == 0 for e in exp):
            raise ToolError("An expected count is 0; drop that category.")
        chi2 = math.fsum((o - e) ** 2 / e for o, e in zip(observed, exp, strict=False))
        df = k - 1
        p = _chi2_sf(chi2, df)
        result = {"action": "chi_square", "test": "chi-square goodness of fit", "expected_from": source,
                  "observed": observed, "expected": exp, "chi_square": chi2, "df": df, "p_value": p,
                  "conclusion": _conclusion(p, alpha, "the data follow the expected proportions")}
        small = sum(1 for e in exp if e < 5)
        if small:
            result["warning"] = f"{small} of {k} expected counts are below 5; the chi-square approximation may be poor."
        return result
    r, c = len(rows), len(rows[0])
    row_sums = [math.fsum(row) for row in rows]
    col_sums = [math.fsum(rows[i][j] for i in range(r)) for j in range(c)]
    total = math.fsum(row_sums)
    if total <= 0 or any(v == 0 for v in row_sums) or any(v == 0 for v in col_sums):
        raise ToolError("Every row and column of the table needs a positive total.")
    exp = [[row_sums[i] * col_sums[j] / total for j in range(c)] for i in range(r)]
    chi2 = math.fsum((rows[i][j] - exp[i][j]) ** 2 / exp[i][j] for i in range(r) for j in range(c))
    df = (r - 1) * (c - 1)
    p = _chi2_sf(chi2, df)
    result = {"action": "chi_square", "test": "chi-square test of independence", "rows": r, "columns": c,
              "n": total, "chi_square": chi2, "df": df, "p_value": p,
              "cramers_v": math.sqrt(chi2 / (total * (min(r, c) - 1))),
              "expected": [[round(e, 4) for e in row] for row in exp],
              "conclusion": _conclusion(p, alpha, "rows and columns are independent")}
    if row_labels:
        result["row_labels"] = row_labels
    if col_labels:
        result["column_labels"] = col_labels
    if r == 2 and c == 2:
        yates = math.fsum(max(0.0, abs(rows[i][j] - exp[i][j]) - 0.5) ** 2 / exp[i][j]
                          for i in range(2) for j in range(2))
        result["yates_corrected"] = {"chi_square": yates, "p_value": _chi2_sf(yates, 1)}
    small = sum(1 for row in exp for e in row if e < 5)
    if small:
        tiny = sum(1 for row in exp for e in row if e < 1)
        result["warning"] = (f"{small} of {r * c} expected counts are below 5" + (f" ({tiny} below 1)" if tiny else "")
                             + "; the chi-square approximation may be unreliable"
                             + (" (consider Fisher's exact test)." if r == 2 and c == 2 else "."))
    return result


def _parse_groups(groups: Any, data: Any, data2: Any, notes: List[str]) -> Tuple[List[str], List[List[float]]]:
    if groups in (None, ""):
        if data is not None and data2 is not None:
            groups = [data, data2]
        else:
            raise ToolError("anova needs groups, e.g. groups=[[1, 2, 3], [4, 5, 6]] or {'A': [...], 'B': [...]}.")
    if isinstance(groups, str):
        text = groups.strip()
        if text.startswith(("[[", "{")):
            try:
                groups = json.loads(text)
            except ValueError:
                pass
        if isinstance(groups, str):
            groups = [g for g in re.split(r"[;|\n]+", text.replace("],", "];")) if g.strip(" []")]
    if isinstance(groups, dict):
        names = [str(k) for k in groups]
        values = list(groups.values())
    elif isinstance(groups, (list, tuple)):
        if not all(isinstance(g, (list, tuple, str, dict)) for g in groups):
            raise ToolError("groups must be a list of lists (one per group), not a flat list of numbers.")
        names = [f"group {i + 1}" for i in range(len(groups))]
        values = list(groups)
    else:
        raise ToolError("groups must be a list of lists or a dict of lists.")
    if not 2 <= len(values) <= 50:
        raise ToolError("anova needs between 2 and 50 groups.")
    lists = [_numbers(v, names[i], notes) for i, v in enumerate(values)]
    if sum(len(g) for g in lists) > MAX_VALUES:
        raise ToolError(f"At most {MAX_VALUES:,} values in total.")
    return names, lists


def _anova(names: List[str], groups: List[List[float]], alpha: float) -> Dict[str, Any]:
    k = len(groups)
    total_n = sum(len(g) for g in groups)
    if total_n <= k:
        raise ToolError("anova needs more values than groups (at least one group with 2+ values).")
    grand = math.fsum(v for g in groups for v in g) / total_n
    means = [math.fsum(g) / len(g) for g in groups]
    ssb = math.fsum(len(g) * (m - grand) ** 2 for g, m in zip(groups, means, strict=False))
    ssw = math.fsum((v - m) ** 2 for g, m in zip(groups, means, strict=False) for v in g)
    df_b, df_w = k - 1, total_n - k
    msb, msw = ssb / df_b, ssw / df_w
    if msw == 0:
        f_stat = INF if msb > 0 else math.nan
        p = 0.0 if msb > 0 else 1.0
    else:
        f_stat = msb / msw
        p = _f_cdf_sf(f_stat, df_b, df_w)[1]
    summaries = []
    for name, g, m in zip(names, groups, means, strict=False):
        summaries.append({"group": name, "n": len(g), "mean": m, "sd": _mean_sd(g)[1] if len(g) > 1 else None})
    return {"action": "anova", "test": "one-way ANOVA (F-test)", "groups": summaries, "f_statistic": f_stat,
            "df_between": df_b, "df_within": df_w, "p_value": p, "ss_between": ssb, "ss_within": ssw,
            "ss_total": ssb + ssw, "ms_between": msb, "ms_within": msw,
            "eta_squared": ssb / (ssb + ssw) if ssb + ssw > 0 else None,
            "conclusion": _conclusion(p, alpha, "all group means are equal"),
            "assumptions": "Independent groups, roughly normal residuals and similar variances; a significant F "
                           "does not say which groups differ (follow up with pairwise t-tests and a correction)."}


_STAT_ACTIONS = {
    "describe": "describe", "summary": "describe", "descriptive": "describe", "stats": "describe",
    "summarize": "describe", "descriptive_statistics": "describe", "statistics": "describe",
    "percentiles": "percentiles", "percentile": "percentiles", "quantile": "percentiles", "quantiles": "percentiles",
    "histogram": "histogram", "hist": "histogram", "frequency": "histogram", "bins": "histogram",
    "frequencies": "histogram",
    "correlation": "correlation", "corr": "correlation", "pearson": "correlation", "spearman": "correlation",
    "correlate": "correlation",
    "regression": "regression", "linear_regression": "regression", "linreg": "regression", "fit": "regression",
    "ols": "regression", "regress": "regression", "linear_fit": "regression", "trend": "regression",
    "ttest": "ttest", "t_test": "ttest", "t": "ttest", "welch": "ttest", "paired": "ttest", "one_sample": "ttest",
    "student": "ttest", "two_sample": "ttest", "paired_ttest": "ttest", "welch_ttest": "ttest",
    "chi_square": "chi_square", "chisquare": "chi_square", "chi2": "chi_square", "chi_squared": "chi_square",
    "contingency": "chi_square", "independence": "chi_square", "goodness_of_fit": "chi_square",
    "anova": "anova", "f_test": "anova", "one_way_anova": "anova", "oneway": "anova",
}


# --------------------------------------------------------------------------- #
# Statistics_Tool
# --------------------------------------------------------------------------- #
class Statistics_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Statistics_Tool",
            tool_description=(
                "Computes statistics on numeric data given as lists or comma/space-separated strings: descriptive "
                "summary (mean, median, modes, sample/population std and variance, quartiles, IQR and outliers, "
                "skewness, kurtosis, standard error, confidence interval of the mean), percentiles, histograms, "
                "Pearson and Spearman correlation with p-values, simple linear regression with inference and "
                "predictions, t-tests (one-sample, Welch, Student, paired) with Cohen's d, chi-square tests "
                "(independence on a contingency table, or goodness of fit) and one-way ANOVA. Use it for data you "
                "have; for probabilities of a named distribution use Probability_Tool, for matrices Matrix_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'describe' (default), 'percentiles', 'histogram', 'correlation', 'regression', "
                          "'ttest', 'chi_square' or 'anova'.",
                "data": "list or str - The sample, e.g. [2.1, 3.4, 5] or '2.1, 3.4 5' ('NA' entries are skipped). "
                        "For correlation/regression the x values; for a two-sample or paired t-test the first "
                        "sample.",
                "data2": "list or str - The y values (correlation, regression), the second sample (ttest), or "
                         "expected proportions for a chi-square goodness-of-fit test.",
                "groups": "list or dict or str - For anova: one list per group, e.g. [[1, 2, 3], [4, 5, 6]], "
                          "{'A': [...], 'B': [...]} or '1 2 3; 4 5 6'.",
                "table": "list or str - For chi_square: a contingency table of counts, e.g. [[10, 20], [30, 40]] or "
                         "'10 20; 30 40'; a single row of counts runs a goodness-of-fit test.",
                "percentiles": "list or str - Percentiles from 0 to 100 for action='percentiles' (default 5, 10, "
                               "25, 50, 75, 90, 95).",
                "bins": "int or str or list - Histogram bins: a count, a rule ('fd' Freedman-Diaconis (default), "
                        "'sturges', 'sqrt', 'rice', 'scott') or explicit edges.",
                "predict": "float or list - x value(s) at which the regression predicts y, with confidence and "
                           "prediction intervals.",
                "mu": "float - Hypothesized mean (one-sample t-test) or mean difference (paired, two-sample); "
                      "default 0.",
                "test": "str - t-test kind: 'one_sample' (default with one sample), 'welch' (default with two), "
                        "'student' (pooled variance) or 'paired'.",
                "alternative": "str - 'two-sided' (default), 'greater' or 'less' (t-tests).",
                "alpha": "float - Significance level (default 0.05); confidence intervals are at 1 - alpha.",
                "method": "str - Percentile method 'linear' (default; NumPy, Excel PERCENTILE.INC), 'exclusive' "
                          "(Excel PERCENTILE.EXC) or 'nearest_rank'; or correlation 'pearson', 'spearman' or "
                          "'both' (default).",
            },
            output_type=("dict - Results for the action, e.g. describe: {'n', 'mean', 'median', 'modes', "
                         "'std_sample', 'q1', 'q3', 'iqr', 'outliers_iqr', 'skewness', 'ci_mean_95%', ...}; tests: "
                         "{'test', 't' or 'chi_square' or 'f_statistic', 'df', 'p_value', 'conclusion', ...}; with "
                         "'notes' on the methods. {'error': ...} on bad input."),
            demo_commands=[
                {"command": 'execution = tool.execute(action="describe", data="12, 15, 11, 19, 14, 13, 30, 16")',
                 "description": "Summary statistics, quartiles and outliers of a sample."},
                {"command": "execution = tool.execute(action=\"ttest\", data=[5.1, 4.9, 5.6, 5.8, 6.0], "
                            "data2=[6.2, 6.8, 7.1, 6.5, 7.4])",
                 "description": "Welch two-sample t-test with p-value, confidence interval and Cohen's d."},
                {"command": "execution = tool.execute(action=\"regression\", data=[1, 2, 3, 4, 5], "
                            "data2=[2.1, 3.9, 6.2, 7.8, 10.1], predict=6)",
                 "description": "Fit y = a + b·x, test the slope and predict y at x = 6."},
                {"command": 'execution = tool.execute(action="chi_square", table=[[20, 15], [30, 35]])',
                 "description": "Chi-square test of independence on a 2x2 table."},
                {"command": "execution = tool.execute(action=\"anova\", groups={\"A\": [4, 5, 6], \"B\": [6, 7, 8], "
                            "\"C\": [9, 8, 10]})",
                 "description": "One-way ANOVA across three groups."},
                {"command": 'execution = tool.execute(action="correlation", data="1 2 3 4 5 6", '
                            'data2="2 1 4 3 6 5")',
                 "description": "Pearson and Spearman correlation with p-values."},
            ],
            user_metadata={
                "limitation": "One-predictor linear regression only (no multiple regression); no non-parametric "
                              "tests besides Spearman correlation (whose p-value uses the t approximation); missing "
                              "entries such as 'NA' are dropped (pairwise for paired data). At most 100,000 values "
                              "per sample. Commas always separate values (no decimal commas).",
                "best_practice": "Pass the raw numbers, not summaries. Name the test with action (and test= for "
                                 "t-tests) and report p-values with the test name and df. For probabilities such as "
                                 "P(X >= k) of a known distribution use Probability_Tool.",
            },
        )

    def execute(self, action: str = "describe", data: Any = None, data2: Any = None, groups: Any = None,
                table: Any = None, percentiles: Any = None, bins: Any = None, predict: Any = None, mu: Any = 0,
                test: str = "", alternative: str = "two-sided", alpha: Any = 0.05, method: str = "",
                x: Any = None, y: Any = None) -> Dict[str, Any]:
        notes: List[str] = []
        try:
            result = self._run(action, data if data is not None else x, data2 if data2 is not None else y, groups,
                               table, percentiles, bins, predict, mu, test, alternative, alpha, method, notes)
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, ArithmeticError, TypeError, IndexError) as exc:
            return error_result(f"Could not compute {action}: {type(exc).__name__}: {clip(exc, 200)}")
        if notes:
            result["notes"] = notes
        return _fit(_clean(result))

    def _run(self, action: Any, data: Any, data2: Any, groups: Any, table: Any, percentiles: Any, bins: Any,
             predict: Any, mu: Any, test: Any, alternative: Any, alpha_value: Any, method: Any,
             notes: List[str]) -> Dict[str, Any]:
        key = _norm_key(action or "describe")
        act = _STAT_ACTIONS.get(key)
        if act is None:
            if groups is not None:
                act = "anova"
            elif table is not None:
                act = "chi_square"
            else:
                raise ToolError(f"Unknown action '{clip(action, 40)}'. Use describe, percentiles, histogram, "
                                "correlation, regression, ttest, chi_square or anova.")
        alpha = _alpha(alpha_value, notes)
        if act == "describe":
            return _describe(_numbers(data, "data", notes), alpha, notes)
        if act == "percentiles":
            xs = sorted(_numbers(data, "data", notes))
            wanted = _numbers(percentiles, "percentiles", notes) if percentiles not in (None, "") \
                else [5, 10, 25, 50, 75, 90, 95]
            if len(wanted) > 200 or any(not 0 <= p <= 100 for p in wanted):
                raise ToolError("percentiles must be at most 200 values between 0 and 100.")
            how = _norm_key(method) or "linear"
            how = {"inclusive": "linear", "type7": "linear", "excel": "linear", "nearest": "nearest_rank",
                   "type6": "exclusive", "exc": "exclusive", "inc": "linear"}.get(how, how)
            if how not in ("linear", "exclusive", "nearest_rank"):
                raise ToolError("method must be 'linear', 'exclusive' or 'nearest_rank'.")
            return {"action": "percentiles", "n": len(xs), "method": how,
                    "percentiles": {f"p{p:g}": _quantile_sorted(xs, p / 100, how) for p in wanted}}
        if act == "histogram":
            return _histogram(_numbers(data, "data", notes), bins, notes)
        if act == "correlation":
            xs, ys = _paired(data, data2, notes)
            n = len(xs)
            how = _norm_key(method) or "both"
            result: Dict[str, Any] = {"action": "correlation", "n": n}
            if how in ("both", "pearson", "all", "linear"):
                r = _pearson(xs, ys)
                t, p = _corr_test(r, n)
                pearson: Dict[str, Any] = {"r": r, "r_squared": r * r, "t": t, "df": n - 2, "p_value": p,
                                           "strength": _strength(r)}
                if n > 3 and abs(r) < 1:
                    z, z_crit = math.atanh(r), _norm_ppf(1 - alpha / 2)
                    half = z_crit / math.sqrt(n - 3)
                    pearson[f"ci_{round(100 * (1 - alpha), 4):g}%"] = [math.tanh(z - half), math.tanh(z + half)]
                result["pearson"] = pearson
                mx, my = math.fsum(xs) / n, math.fsum(ys) / n
                result["covariance_sample"] = math.fsum((a - mx) * (b - my) for a, b in zip(xs, ys, strict=False)) / (n - 1)
            if how in ("both", "spearman", "all", "rank"):
                rho = _pearson(_ranks(xs), _ranks(ys))
                t, p = _corr_test(rho, n)
                result["spearman"] = {"rho": rho, "p_value": p, "strength": _strength(rho),
                                      "p_value_method": "t approximation with n - 2 df"}
            if "pearson" not in result and "spearman" not in result:
                raise ToolError("method must be 'pearson', 'spearman' or 'both'.")
            notes.append("Strength labels follow Cohen's benchmarks (0.1 weak, 0.3 moderate, 0.5 strong). "
                         "Correlation does not imply causation.")
            return result
        if act == "regression":
            xs, ys = _paired(data, data2, notes)
            return _regression(xs, ys, predict, alpha, notes)
        if act == "ttest":
            kind = _norm_key(test) or {"paired": "paired", "welch": "welch", "student": "student",
                                       "one_sample": "one_sample", "paired_ttest": "paired",
                                       "welch_ttest": "welch"}.get(key, "")
            kind = {"one": "one_sample", "onesample": "one_sample", "single": "one_sample", "two_sample": "welch",
                    "independent": "welch", "unequal": "welch", "welch_t": "welch", "pooled": "student",
                    "equal_var": "student", "equal_variance": "student", "students": "student",
                    "dependent": "paired", "related": "paired", "matched": "paired"}.get(kind, kind)
            if not kind:
                kind = "welch" if data2 not in (None, "", []) else "one_sample"
            if kind not in ("one_sample", "welch", "student", "paired"):
                raise ToolError("test must be 'one_sample', 'welch', 'student' or 'paired'.")
            mu_value = _to_float(mu if mu not in (None, "") else 0, "mu")
            alt = _alternative(alternative)
            if kind == "paired":
                xs, ys = _paired(data, data2, notes, minimum=2)
                return _ttest(xs, ys, mu_value, kind, alt, alpha, notes)
            xs = _numbers(data, "data", notes, minimum=2)
            ys = _numbers(data2, "data2", notes, minimum=2) if kind != "one_sample" else None
            return _ttest(xs, ys, mu_value, kind, alt, alpha, notes)
        if act == "chi_square":
            if table in (None, ""):
                if data is not None:
                    table = [data] if not isinstance(data, str) else data
                else:
                    raise ToolError("chi_square needs table, e.g. table=[[10, 20], [30, 40]].")
            return _chi_square(table, data2 if table is not data else data2, alpha, notes)
        names, lists = _parse_groups(groups, data, data2, notes)
        return _anova(names, lists, alpha)


# --------------------------------------------------------------------------- #
# Probability_Tool
# --------------------------------------------------------------------------- #
_PROB_ACTIONS = {
    "distribution": "distribution", "dist": "distribution", "probability": "distribution",
    "combinatorics": "combinatorics", "counting": "combinatorics", "combinations": "combinatorics",
    "permutations": "combinatorics", "combinatoric": "combinatorics",
    "bayes": "bayes", "bayes_theorem": "bayes", "bayesian": "bayes", "posterior": "bayes", "conditional": "bayes",
    "expected_value": "expected_value", "expectation": "expected_value", "ev": "expected_value",
    "discrete": "expected_value", "expected": "expected_value", "mean_variance": "expected_value",
    "birthday": "birthday", "birthday_problem": "birthday", "birthday_paradox": "birthday",
}


class Probability_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Probability_Tool",
            tool_description=(
                "Probability calculator. Distributions (binomial, Poisson, geometric, hypergeometric, negative "
                "binomial, normal, exponential, uniform, Student t, chi-square, F): pmf/pdf, cdf, survival, "
                "quantile (inverse cdf), mean, variance and event probabilities such as 'P(X >= 7)' or "
                "'P(2 <= X <= 5)'. Also combinatorics (nCr, nPr, multinomial/anagrams, with repetition, "
                "derangements), Bayes' theorem (diagnostic tests or several hypotheses, with a worked explanation), "
                "the expected value and variance of a discrete distribution, and the birthday problem. Exact "
                "fractions when the inputs are rational. For statistics on a data set use Statistics_Tool."),
            tool_version="1.0.0",
            input_types={
                "action": "str - 'distribution', 'combinatorics', 'bayes', 'expected_value' or 'birthday' "
                          "(inferred from the other arguments when omitted).",
                "distribution": "str - binomial, poisson, geometric, hypergeometric, negative_binomial, normal, "
                                "exponential, uniform, t, chi_square or f.",
                "params": "dict - Distribution parameters: binomial {n, p}; poisson {lam}; geometric {p} (X = trial "
                          "of the first success; count='failures' counts failures instead); hypergeometric {N "
                          "population, K successes in it, n draws}; negative_binomial {r, p} (X = trial of the r-th "
                          "success, or count='failures'); normal {mu, sigma}; exponential {rate} or {scale}; uniform "
                          "{a, b}; t {df}; chi_square {df}; f {d1, d2}. May also be top-level arguments (p=0.3).",
                "operation": "str - An event such as 'P(X >= 7)', 'P(3 <= X <= 5)', 'P(X < 1.5)', 'at least 3'; or "
                             "'pmf', 'pdf', 'cdf', 'sf', 'quantile', 'table', 'summary'. For combinatorics: 'nCr', "
                             "'nPr', 'permutations_with_repetition', 'combinations_with_repetition', 'multinomial', "
                             "'derangements', 'factorial', 'circular'.",
                "x": "float - The value for pmf/pdf/cdf/sf, or for an operator operation such as '>='.",
                "x2": "float - Upper bound with operation='between' (x <= X <= x2).",
                "q": "float - Probability for operation='quantile', e.g. 0.975.",
                "n": "int - Combinatorics n (also binomial trials or hypergeometric draws).",
                "r": "int - Combinatorics r: the number of items chosen or arranged.",
                "counts": "list or str - Multinomial group sizes, e.g. [4, 4, 2, 1], or a word whose distinct letter "
                          "arrangements to count, e.g. 'MISSISSIPPI'.",
                "prior": "float or list or dict - Bayes: prior P(H), e.g. 0.01 or '1%'; or the priors of several "
                         "hypotheses (a list or {name: prior}).",
                "sensitivity": "float - Bayes: P(positive | H), the true-positive rate.",
                "specificity": "float - Bayes: P(negative | not H). Or give false_positive_rate instead.",
                "likelihoods": "list or dict - Bayes with several hypotheses: P(evidence | H_i) for each, in the "
                               "same order (or names) as prior.",
                "values": "list or dict - Expected value: the outcomes, or {outcome: probability}.",
                "probabilities": "list - Expected value: the probability (or weight) of each outcome.",
                "people": "int - Birthday problem: the number of people.",
                "days": "int - Birthday problem: the number of equally likely days (default 365).",
                "target": "float - Birthday problem: find the smallest group whose chance of a shared birthday "
                          "reaches this probability, e.g. 0.5.",
            },
            output_type=("dict - distribution: {'distribution', 'parameters', 'support', 'mean', 'variance', 'std', "
                         "and 'event'+'probability', or 'pmf'/'pdf', 'cdf', 'sf', or 'quantile', 'exact': {fractions}}"
                         "; combinatorics: {'value', 'formula', 'digits'}; bayes: {'posterior_given_positive', "
                         "'explanation', ...}; {'error': ...} on bad input."),
            demo_commands=[
                {"command": 'execution = tool.execute(distribution="binomial", params={"n": 10, "p": 0.3}, '
                            'operation="P(X >= 7)")',
                 "description": "P(at least 7 successes in 10 trials with p = 0.3), with the exact fraction."},
                {"command": 'execution = tool.execute(distribution="normal", params={"mu": 100, "sigma": 15}, '
                            'operation="P(85 <= X <= 115)")',
                 "description": "Probability that a normal value falls within one sd of the mean."},
                {"command": 'execution = tool.execute(distribution="t", params={"df": 10}, operation="quantile", '
                            'q=0.975)',
                 "description": "Critical value t(0.975, 10)."},
                {"command": 'execution = tool.execute(distribution="poisson", params={"lam": 3}, operation="pmf", '
                            'x=2)',
                 "description": "P(X = 2), P(X <= 2) and P(X > 2) for a Poisson(3)."},
                {"command": 'execution = tool.execute(action="combinatorics", operation="nCr", n=52, r=5)',
                 "description": "Number of 5-card hands."},
                {"command": 'execution = tool.execute(action="bayes", prior=0.01, sensitivity=0.9, '
                            'specificity=0.95)',
                 "description": "Chance of having a condition after a positive test, explained."},
                {"command": 'execution = tool.execute(action="birthday", people=23)',
                 "description": "Chance that two of 23 people share a birthday."},
            ],
            user_metadata={
                "limitation": "Univariate distributions only (no joint distributions or convolutions). Conventions: "
                              "geometric and negative binomial count trials unless count='failures'; exponential "
                              "takes a rate (or scale = mean). Continuous P(X = x) is 0. Accuracy about 1e-12; "
                              "exact fractions only for discrete distributions with rational parameters and up to "
                              "2,000 summed terms.",
                "best_practice": "State the distribution and its parameters explicitly and write the event as "
                                 "operation='P(X >= k)' (inclusive/exclusive bounds are respected for discrete "
                                 "distributions). For hypothesis tests on raw data use Statistics_Tool.",
            },
        )

    def execute(self, action: str = "", distribution: str = "", operation: str = "", params: Any = None,
                x: Any = None, x2: Any = None, q: Any = None, n: Any = None, r: Any = None, counts: Any = None,
                prior: Any = None, sensitivity: Any = None, specificity: Any = None, likelihoods: Any = None,
                values: Any = None, probabilities: Any = None, people: Any = None, days: Any = 365,
                target: Any = None, **extra: Any) -> Dict[str, Any]:
        notes: List[str] = []
        try:
            result = self._run(action, distribution, operation, params, x, x2, q, n, r, counts, prior, sensitivity,
                               specificity, likelihoods, values, probabilities, people, days, target, extra, notes)
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, ArithmeticError, TypeError, IndexError, KeyError) as exc:
            return error_result(f"Could not compute: {type(exc).__name__}: {clip(exc, 200)}")
        if notes:
            result["notes"] = notes
        return _fit(_clean(result))

    def _run(self, action: Any, distribution: Any, operation: Any, params: Any, x: Any, x2: Any, q: Any, n: Any,
             r: Any, counts: Any, prior: Any, sensitivity: Any, specificity: Any, likelihoods: Any, values: Any,
             probabilities: Any, people: Any, days: Any, target: Any, extra: Dict[str, Any],
             notes: List[str]) -> Dict[str, Any]:
        if len(extra) > 30:
            raise ToolError("Too many arguments.")
        merged = _parse_params(params)
        for key, value in extra.items():
            merged.setdefault(key, value)
        act = _PROB_ACTIONS.get(_norm_key(action)) if action else None
        if action and act is None:
            if _DIST_ALIASES.get(_norm_key(action)):
                distribution, act = distribution or action, "distribution"
            else:
                raise ToolError(f"Unknown action '{clip(action, 40)}'. Use distribution, combinatorics, bayes, "
                                "expected_value or birthday.")
        priors = merged.pop("priors", None)
        fpr = merged.pop("false_positive_rate", None) or merged.pop("fpr", None)
        if act is None:
            if distribution:
                act = "distribution"
            elif prior is not None or priors is not None or likelihoods is not None or sensitivity is not None:
                act = "bayes"
            elif values is not None:
                act = "expected_value"
            elif people is not None or target is not None:
                act = "birthday"
            elif operation and (_COMB_OPS.get(_norm_key(operation)) or counts is not None):
                act = "combinatorics"
            else:
                raise ToolError("Say what to compute: a distribution (distribution='binomial', params={...}, "
                                "operation='P(X >= 3)'), action='combinatorics', 'bayes', 'expected_value' or "
                                "'birthday'.")
        if act == "combinatorics":
            r_value = r if r is not None else merged.get("k")
            return _combinatorics(str(operation or ""), n if n is not None else merged.get("n"), r_value,
                                  counts if counts is not None else merged.get("word"))
        if act == "bayes":
            return _bayes(prior, sensitivity, specificity, fpr, likelihoods, priors, notes)
        if act == "expected_value":
            if values is None:
                raise ToolError("Give values (and probabilities) for the expected value.")
            return _expected_value(values, probabilities, notes)
        if act == "birthday":
            return _birthday(people if people is not None else n, days, target, notes)
        if not distribution:
            raise ToolError("Give distribution, e.g. distribution='binomial', params={'n': 10, 'p': 0.3}.")
        if n is not None:
            merged.setdefault("n", n)
        if r is not None:
            merged.setdefault("r", r)
        if x is None and "k" in merged and _DIST_ALIASES.get(_norm_key(distribution)) != "hypergeometric":
            x = merged.pop("k")
        dist = _make_distribution(str(distribution), merged, notes)
        x_value = _to_float(x, "x") if x not in (None, "") else None
        x2_value = _to_float(x2, "x2") if x2 not in (None, "") else None
        q_value = None
        if q not in (None, ""):
            q_value = _to_float(q, "q")
            if 1 < q_value <= 100:
                notes.append(f"q={q_value:g} was read as a percentage.")
                q_value /= 100
            if not 0 <= q_value <= 1:
                raise ToolError("q must be a probability between 0 and 1.")
        spec = _parse_operation(operation, x_value, x2_value, q_value)
        return _distribution_result(dist, spec, x_value, q_value, notes)


# --------------------------------------------------------------------------- #
# Matrix helpers (exact, on lists of lists of Fraction)
# --------------------------------------------------------------------------- #
Matrix = List[List[Fraction]]


def _parse_matrix(value: Any, name: str, max_rows: int = MAX_DIM, max_cols: int = MAX_DIM) -> Matrix:
    if value is None or value == "" or value == []:
        raise ToolError(f"Give {name}, e.g. [[1, 2], [3, 4]] or '1 2; 3 4'.")
    rows, _, _ = _parse_rows(value, name)
    if len(rows) > max_rows or len(rows[0]) > max_cols:
        raise ToolError(f"{name} is {len(rows)}x{len(rows[0])}; at most {max_rows}x{max_cols} is supported.")
    return [[_to_fraction(v, f"{name} entry") for v in row] for row in rows]


def _parse_vector(value: Any, name: str) -> List[Fraction]:
    m = _parse_matrix(value, name, max_rows=100, max_cols=100)
    if len(m) == 1:
        return m[0]
    if all(len(row) == 1 for row in m):
        return [row[0] for row in m]
    raise ToolError(f"{name} must be a vector (one row or one column), not a {len(m)}x{len(m[0])} matrix.")


def _identity(n: int) -> Matrix:
    return [[Fraction(int(i == j)) for j in range(n)] for i in range(n)]


def _matmul(a: Matrix, b: Matrix) -> Matrix:
    cols = list(zip(*b, strict=False))
    return [[sum((x * y for x, y in zip(row, col, strict=False)), Fraction(0)) for col in cols] for row in a]


def _transpose(m: Matrix) -> Matrix:
    return [list(col) for col in zip(*m, strict=False)]


def _rref(m: Matrix, limit: Optional[int] = None) -> Tuple[Matrix, List[int]]:
    """Reduced row echelon form (exact Gauss-Jordan) and the pivot columns; pivots only in the first ``limit``."""
    R = [row[:] for row in m]
    rows, cols = len(R), len(R[0])
    limit = cols if limit is None else limit
    pivots: List[int] = []
    r = 0
    for c in range(limit):
        if r == rows:
            break
        piv = next((i for i in range(r, rows) if R[i][c] != 0), None)
        if piv is None:
            continue
        R[r], R[piv] = R[piv], R[r]
        lead = R[r][c]
        R[r] = [v / lead for v in R[r]]
        for i in range(rows):
            if i != r and R[i][c] != 0:
                factor = R[i][c]
                R[i] = [a - factor * b for a, b in zip(R[i], R[r], strict=False)]
        pivots.append(c)
        r += 1
    return R, pivots


def _det(m: Matrix) -> Fraction:
    A = [row[:] for row in m]
    n = len(A)
    det = Fraction(1)
    for c in range(n):
        piv = next((i for i in range(c, n) if A[i][c] != 0), None)
        if piv is None:
            return Fraction(0)
        if piv != c:
            A[c], A[piv] = A[piv], A[c]
            det = -det
        det *= A[c][c]
        for i in range(c + 1, n):
            if A[i][c] != 0:
                factor = A[i][c] / A[c][c]
                A[i] = [a - factor * b for a, b in zip(A[i], A[c], strict=False)]
    return det


def _inverse(m: Matrix) -> Optional[Matrix]:
    n = len(m)
    R, pivots = _rref([row + ident for row, ident in zip(m, _identity(n), strict=False)], limit=n)
    if len(pivots) < n:
        return None
    return [row[n:] for row in R]


def _rank(m: Matrix) -> int:
    return len(_rref(m)[1])


def _null_space(m: Matrix) -> List[List[Fraction]]:
    R, pivots = _rref(m)
    cols = len(m[0])
    basis = []
    for free in (c for c in range(cols) if c not in pivots):
        v = [Fraction(0)] * cols
        v[free] = Fraction(1)
        for i, pc in enumerate(pivots):
            v[pc] = -R[i][free]
        basis.append(v)
    return basis


def _integer_vector(v: List[Fraction]) -> List[Fraction]:
    """Scale a rational vector to coprime integers (first nonzero entry positive)."""
    lcm = 1
    for x in v:
        lcm = lcm * x.denominator // math.gcd(lcm, x.denominator)
    ints = [int(x * lcm) for x in v]
    g = 0
    for i in ints:
        g = math.gcd(g, i)
    g = g or 1
    first = next((i for i in ints if i != 0), 1)
    sign = -1 if first < 0 else 1
    return [Fraction(sign * i // g) for i in ints]


def _lu(m: Matrix) -> Tuple[Matrix, Matrix, Matrix, int]:
    """PA = LU with partial pivoting (largest |pivot|); returns P, L, U and the number of row swaps."""
    n = len(m)
    U = [row[:] for row in m]
    L = [[Fraction(0)] * n for _ in range(n)]
    perm = list(range(n))
    swaps = 0
    for k in range(n):
        piv = max(range(k, n), key=lambda i: abs(U[i][k]))
        if U[piv][k] == 0:
            continue
        if piv != k:
            U[k], U[piv] = U[piv], U[k]
            perm[k], perm[piv] = perm[piv], perm[k]
            L[k][:k], L[piv][:k] = L[piv][:k], L[k][:k]
            swaps += 1
        for i in range(k + 1, n):
            factor = U[i][k] / U[k][k]
            L[i][k] = factor
            U[i] = [a - factor * b for a, b in zip(U[i], U[k], strict=False)]
    for i in range(n):
        L[i][i] = Fraction(1)
    P = [[Fraction(int(perm[i] == j)) for j in range(n)] for i in range(n)]
    return P, L, U, swaps


def _charpoly(m: Matrix) -> List[Fraction]:
    """Coefficients [1, c_{n-1}, ..., c_0] of det(λI - A) by the Faddeev-LeVerrier algorithm (exact)."""
    n = len(m)
    coeffs = [Fraction(1)]
    M = [[Fraction(0)] * n for _ in range(n)]
    c = Fraction(1)
    for k in range(1, n + 1):
        AM = _matmul(m, M)
        M = [[AM[i][j] + (c if i == j else 0) for j in range(n)] for i in range(n)]
        AM = _matmul(m, M)
        c = -sum((AM[i][i] for i in range(n)), Fraction(0)) / k
        coeffs.append(c)
    return coeffs


def _poly_str(coeffs: List[Fraction], var: str = "λ") -> str:
    degree = len(coeffs) - 1
    parts: List[str] = []
    for i, c in enumerate(coeffs):
        if c == 0:
            continue
        power = degree - i
        magnitude = abs(c)
        if magnitude == 1 and power > 0:
            coef = ""
        elif magnitude.denominator == 1:
            coef = str(_entry(magnitude))
        else:
            coef = f"({_entry(magnitude)})" if power > 0 else str(_entry(magnitude))
        term = coef + (var if power >= 1 else "") + (f"^{power}" if power > 1 else "")
        sign = "-" if c < 0 else "+"
        parts.append(f"{'-' if sign == '-' else ''}{term}" if not parts else f" {sign} {term}")
    return "".join(parts) or "0"


def _poly_eval(coeffs: Sequence[Any], x: Any) -> Any:
    value: Any = 0
    for c in coeffs:
        value = value * x + c
    return value


def _sqrt_fraction(value: Fraction) -> Optional[Fraction]:
    """The exact square root of a non-negative Fraction if it is rational, else None."""
    num, den = value.numerator, value.denominator
    rn, rd = math.isqrt(num), math.isqrt(den)
    return Fraction(rn, rd) if rn * rn == num and rd * rd == den else None


def _surd(value: Fraction) -> Tuple[Fraction, int]:
    """√value = coef·√radicand with an integer radicand stripped of small square factors."""
    num = value.numerator * value.denominator
    coef = Fraction(1, value.denominator)
    for f in range(2, 1000):
        sq = f * f
        if sq > num:
            break
        while num % sq == 0:
            num //= sq
            coef *= f
    return coef, num


def _quadratic_roots(b: Fraction, c: Fraction) -> List[Dict[str, Any]]:
    """Roots of x² + b·x + c with exact values or exact radical forms."""
    disc = b * b - 4 * c
    center = -b / 2
    if disc >= 0:
        root = _sqrt_fraction(disc)
        if root is not None:
            return [{"exact": center + root / 2}, {"exact": center - root / 2}]
        coef, radicand = _surd(disc)
        half = coef / 2
        size = math.sqrt(float(disc)) / 2
        out = []
        for sign in (1, -1):
            text_coef = "" if half == 1 else (f"{_entry(half)}" if half.denominator == 1 else f"({_entry(half)})")
            form = (f"{_entry(center)} {'+' if sign > 0 else '-'} " if center != 0 else ("" if sign > 0 else "-")) \
                + f"{text_coef}√{radicand}"
            out.append({"value": float(center) + sign * size, "form": form})
        return out
    coef, radicand = _surd(-disc)
    half = coef / 2
    imag = math.sqrt(float(-disc)) / 2
    out = []
    for sign in (1, -1):
        text_coef = "" if half == 1 else (f"{_entry(half)}" if half.denominator == 1 else f"({_entry(half)})")
        radical = "" if radicand == 1 else f"√{radicand}"
        imag_text = f"{text_coef}{radical}" or "1"
        form = (f"{_entry(center)} {'+' if sign > 0 else '-'} " if center != 0 else ("" if sign > 0 else "-")) \
            + f"{imag_text}·i"
        out.append({"value": complex(float(center), sign * imag), "form": form})
    return out


def _cubic_numeric(b: float, c: float, d: float) -> List[complex]:
    """Roots of x³ + b·x² + c·x + d (Cardano / trigonometric form, then Newton polishing)."""
    p = c - b * b / 3
    q = 2 * b ** 3 / 27 - b * c / 3 + d
    shift = -b / 3
    disc = (q / 2) ** 2 + (p / 3) ** 3
    roots: List[complex]
    if abs(p) < 1e-300 and abs(q) < 1e-300:
        roots = [complex(shift)] * 3
    elif disc > 0:
        sq = math.sqrt(disc)
        u = math.copysign(abs(-q / 2 + sq) ** (1 / 3), -q / 2 + sq)
        v = math.copysign(abs(-q / 2 - sq) ** (1 / 3), -q / 2 - sq)
        roots = [complex(u + v + shift), complex(-(u + v) / 2 + shift, math.sqrt(3) / 2 * (u - v)),
                 complex(-(u + v) / 2 + shift, -math.sqrt(3) / 2 * (u - v))]
    else:
        radius = math.sqrt(-p / 3)
        arg = max(-1.0, min(1.0, 3 * q / (2 * p) * math.sqrt(-3 / p))) if p != 0 else 0.0
        phi = math.acos(arg)
        roots = [complex(2 * radius * math.cos(phi / 3 - 2 * math.pi * k / 3) + shift) for k in range(3)]
    coeffs = [1.0, b, c, d]
    polished = []
    for root in roots:
        z = root
        for _ in range(50):
            f = _poly_eval(coeffs, z)
            df = 3 * z * z + 2 * b * z + c
            if df == 0:
                break
            step = f / df
            z -= step
            if abs(step) <= 1e-16 * max(1.0, abs(z)):
                break
        polished.append(z if abs(_poly_eval(coeffs, z)) <= abs(_poly_eval(coeffs, root)) else root)
    return polished


def _eigenvalues_exact(m: Matrix) -> Tuple[List[Dict[str, Any]], List[Fraction]]:
    """Eigenvalues of a 1x1, 2x2 or 3x3 matrix: entries with 'exact' (Fraction) or 'value' (+ radical 'form')."""
    n = len(m)
    coeffs = _charpoly(m)
    if n == 1:
        return [{"exact": m[0][0]}], coeffs
    if n == 2:
        return _quadratic_roots(coeffs[1], coeffs[2]), coeffs
    numeric = _cubic_numeric(*(float(c) for c in coeffs[1:]))
    scale = max(1.0, max(abs(float(c)) for c in coeffs))
    for z in numeric:
        if abs(z.imag) > 1e-6 * scale:
            continue
        for den in (1, 1000, 10 ** 6):
            candidate = Fraction(z.real).limit_denominator(den)
            if _poly_eval(coeffs, candidate) == 0:
                b2 = coeffs[1] + candidate
                c2 = coeffs[2] + candidate * b2
                return [{"exact": candidate}] + _quadratic_roots(b2, c2), coeffs
    return [{"value": z if abs(z.imag) > 1e-12 * scale else z.real} for z in numeric], coeffs


def _numeric_null_space(M: List[List[complex]], tol: float = 1e-7) -> List[List[complex]]:
    R = [row[:] for row in M]
    rows, cols = len(R), len(R[0])
    scale = max((abs(v) for row in R for v in row), default=1.0) or 1.0
    pivots: List[int] = []
    r = 0
    for c in range(cols):
        if r == rows:
            break
        piv = max(range(r, rows), key=lambda i: abs(R[i][c]))
        if abs(R[piv][c]) <= tol * scale:
            continue
        R[r], R[piv] = R[piv], R[r]
        lead = R[r][c]
        R[r] = [v / lead for v in R[r]]
        for i in range(rows):
            if i != r:
                factor = R[i][c]
                R[i] = [a - factor * b for a, b in zip(R[i], R[r], strict=False)]
        pivots.append(c)
        r += 1
    basis = []
    for free in (c for c in range(cols) if c not in pivots):
        v = [0j] * cols
        v[free] = 1 + 0j
        for i, pc in enumerate(pivots):
            v[pc] = -R[i][free]
        norm = math.sqrt(sum(abs(x) ** 2 for x in v))
        big = max(v, key=abs)
        phase = big / abs(big) if abs(big) else 1
        basis.append([x / (norm * phase) for x in v])
    return basis


def _vector_out(v: List[Any]) -> List[Any]:
    out = []
    for x in v:
        if isinstance(x, Fraction):
            out.append(_entry(x))
        elif isinstance(x, complex) and abs(x.imag) < 1e-12:
            out.append(float(f"{x.real:.10g}") + 0.0)
        elif isinstance(x, complex):
            out.append(_complex_str(x))
        else:
            out.append(float(f"{x:.10g}") + 0.0)
    return out


def _eigen(m: Matrix) -> Dict[str, Any]:
    n = len(m)
    result: Dict[str, Any] = {}
    if n > 3:
        coeffs = _charpoly(m)
        result["characteristic_polynomial"] = _poly_str(coeffs)
        result.update(_power_iteration([[float(v) for v in row] for row in m]))
        result["note"] = ("Closed-form eigenvalues are given for matrices up to 3x3; for larger ones power iteration "
                          "finds the eigenvalue of largest magnitude and its eigenvector. Sum of all eigenvalues = "
                          f"trace = {_entry(sum((m[i][i] for i in range(n)), Fraction(0)))}; product = determinant "
                          f"= {_entry(_det(m))}.")
        return result
    roots, coeffs = _eigenvalues_exact(m)
    result["characteristic_polynomial"] = _poly_str(coeffs)
    groups: List[Dict[str, Any]] = []
    for root in roots:
        for group in groups:
            if "exact" in root and "exact" in group and root["exact"] == group["exact"]:
                group["algebraic_multiplicity"] += 1
                break
            if "exact" not in root and "exact" not in group and abs(root["value"] - group["value"]) < 1e-9 * \
                    max(1.0, abs(root["value"])):
                group["algebraic_multiplicity"] += 1
                break
        else:
            groups.append(dict(root, algebraic_multiplicity=1))
    entries = []
    diagonalizable = True
    for group in groups:
        entry: Dict[str, Any] = {}
        if "exact" in group:
            lam = group["exact"]
            entry["value"] = _entry(lam)
            if lam.denominator != 1:
                entry["decimal"] = float(lam)
            shifted = [[m[i][j] - (lam if i == j else 0) for j in range(n)] for i in range(n)]
            vectors = [_vector_out(_integer_vector(v)) for v in _null_space(shifted)]
        else:
            lam_c = complex(group["value"])
            entry["value"] = group["value"] if isinstance(group["value"], float) else _complex_str(lam_c)
            if group.get("form"):
                entry["exact"] = group["form"]
            shifted_c = [[complex(m[i][j]) - (lam_c if i == j else 0) for j in range(n)] for i in range(n)]
            tol = 1e-7 if group["algebraic_multiplicity"] == 1 else 1e-5
            vectors = [_vector_out(v) for v in _numeric_null_space(shifted_c, tol)]
        entry["algebraic_multiplicity"] = group["algebraic_multiplicity"]
        entry["eigenvectors"] = vectors
        if len(vectors) < group["algebraic_multiplicity"]:
            diagonalizable = False
            entry["geometric_multiplicity"] = len(vectors)
        entries.append(entry)
    result["eigenvalues"] = entries
    result["diagonalizable"] = diagonalizable
    result["checks"] = {"trace": _entry(sum((m[i][i] for i in range(n)), Fraction(0))), "determinant": _entry(_det(m)),
                        "note": "The eigenvalues (with multiplicity) sum to the trace and multiply to the determinant."}
    return result


def _power_iteration(A: List[List[float]], max_iter: int = 5000) -> Dict[str, Any]:
    n = len(A)
    v = [1.0 + 0.1 * i for i in range(n)]
    lam = 0.0
    converged = False
    iterations = 0
    for iterations in range(1, max_iter + 1):
        w = [sum(a * b for a, b in zip(row, v, strict=False)) for row in A]
        idx = max(range(n), key=lambda i: abs(w[i]))
        if w[idx] == 0:
            return {"dominant_eigenvalue": 0.0, "dominant_eigenvector": _vector_out(v), "converged": True,
                    "iterations": iterations, "method": "power iteration",
                    "note_zero": "A maps the start vector to 0, so 0 is an eigenvalue (the matrix is singular)."}
        v_new = [x / w[idx] for x in w]
        change = max(abs(a - b) for a, b in zip(v_new, v, strict=False))
        v = v_new
        if change < 1e-13:
            converged = True
            break
    Av = [sum(a * b for a, b in zip(row, v, strict=False)) for row in A]
    lam = sum(a * b for a, b in zip(v, Av, strict=False)) / sum(x * x for x in v)
    norm = math.sqrt(sum(x * x for x in v))
    unit = [x / norm for x in v]
    residual = math.sqrt(sum((a - lam * b) ** 2 for a, b in zip(Av, v, strict=False))) / norm
    out = {"method": "power iteration", "dominant_eigenvalue": lam, "dominant_eigenvector": _vector_out(unit),
           "converged": converged, "iterations": iterations, "residual_norm": residual}
    if not converged:
        out["warning"] = ("Power iteration did not converge: the largest-magnitude eigenvalues may be a complex pair "
                          "or equal in size with opposite signs; the estimate is unreliable.")
    return out


def _matrix_fields(m: Matrix, key: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {key: [[_entry(v) for v in row] for row in m]}
    if any(v.denominator != 1 for row in m for v in row):
        out[f"{key}_decimal"] = [[_approx(v) for v in row] for row in m]
    return out


def _vector_fields(v: List[Fraction], key: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {key: [_entry(x) for x in v]}
    if any(x.denominator != 1 for x in v):
        out[f"{key}_decimal"] = [_approx(x) for x in v]
    return out


def _sqrt_text(value: Fraction) -> Tuple[Any, Optional[str]]:
    root = _sqrt_fraction(value)
    if root is not None:
        return _approx(root), _exact(root)
    coef, radicand = _surd(value)
    text = ("" if coef == 1 else (f"{_entry(coef)}" if coef.denominator == 1 else f"({_entry(coef)})")) + \
        f"√{radicand}"
    return math.sqrt(float(value)), text


_MATRIX_OPS = {
    "add": "add", "+": "add", "sum": "add", "plus": "add", "addition": "add",
    "subtract": "subtract", "-": "subtract", "minus": "subtract", "difference": "subtract", "sub": "subtract",
    "subtraction": "subtract",
    "multiply": "multiply", "*": "multiply", "product": "multiply", "matmul": "multiply", "times": "multiply",
    "mul": "multiply", "multiplication": "multiply", "@": "multiply", "matrix_multiply": "multiply",
    "scalar": "scalar", "scale": "scalar", "scalar_multiply": "scalar", "scalar_multiplication": "scalar",
    "transpose": "transpose", "t": "transpose",
    "determinant": "determinant", "det": "determinant",
    "inverse": "inverse", "inv": "inverse", "invert": "inverse", "reciprocal": "inverse",
    "rank": "rank",
    "rref": "rref", "row_reduce": "rref", "reduced_row_echelon_form": "rref", "gauss_jordan": "rref",
    "echelon": "rref", "row_echelon": "rref", "reduced_row_echelon": "rref", "gaussian_elimination": "rref",
    "solve": "solve", "linear_system": "solve", "system": "solve", "solve_system": "solve", "ax=b": "solve",
    "trace": "trace", "tr": "trace",
    "power": "power", "pow": "power", "^": "power", "exponent": "power", "matrix_power": "power",
    "lu": "lu", "lu_decomposition": "lu", "lu_factorization": "lu", "plu": "lu",
    "eigen": "eigen", "eigenvalues": "eigen", "eigenvectors": "eigen", "eig": "eigen", "eigenvalue": "eigen",
    "eigenvector": "eigen", "eigendecomposition": "eigen", "spectrum": "eigen",
    "characteristic_polynomial": "charpoly", "charpoly": "charpoly", "char_poly": "charpoly",
    "dot": "dot", "dot_product": "dot", "inner": "dot", "inner_product": "dot", "scalar_product": "dot",
    "cross": "cross", "cross_product": "cross", "vector_product": "cross",
    "summary": "summary", "info": "summary", "properties": "summary", "describe": "summary", "analyze": "summary",
}


class Matrix_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Matrix_Tool",
            tool_description=(
                "Exact linear algebra on matrices up to 12x12 given as nested lists or text rows ('1 2; 3 4'). "
                "Integer, decimal and fraction entries are kept exact with rational arithmetic (decimals shown "
                "alongside). Operations: add, subtract, multiply, scalar, transpose, determinant, inverse, rank, "
                "rref, solve (Ax = b: unique, none, or a parametric family of solutions), trace, power, lu (PA = LU "
                "with partial pivoting), eigen (closed form for 2x2 and 3x3, complex allowed; power iteration for "
                "the dominant eigenpair of larger matrices), characteristic_polynomial, dot and cross products, and "
                "summary. For statistics on data use Statistics_Tool."),
            tool_version="1.0.0",
            input_types={
                "operation": "str - add, subtract, multiply, scalar, transpose, determinant, inverse, rank, rref, "
                             "solve, trace, power, lu, eigen, characteristic_polynomial, dot, cross or summary "
                             "(default).",
                "a": "list or str - The matrix A, e.g. [[1, 2], [3, 4]], '1 2; 3 4' or '[[1/2, 0], [0, 2]]'; a "
                     "vector such as [1, 2, 3] for dot/cross.",
                "b": "list or str - The second matrix (add, subtract, multiply), the right-hand side b of Ax = b "
                     "(a vector, or a matrix for several right-hand sides), or the second vector (dot, cross).",
                "scalar": "float or str - The factor for operation='scalar', e.g. 3 or '1/2'.",
                "exponent": "int - The integer power for operation='power' (negative powers use the inverse; "
                            "|exponent| <= 1000).",
            },
            output_type=("dict - {'operation', 'result' (exact entries: ints or 'p/q' strings), 'result_decimal' "
                         "(when not all integers), and operation-specific fields such as 'determinant', 'rank', "
                         "'solution_type', 'solution', 'general_solution', 'eigenvalues', 'P'/'L'/'U'}; "
                         "{'error': ...} on bad input."),
            demo_commands=[
                {"command": 'execution = tool.execute(operation="inverse", a=[[2, 1], [7, 4]])',
                 "description": "Exact inverse of a 2x2 matrix."},
                {"command": 'execution = tool.execute(operation="solve", a="1 2 -1; 2 -1 3; 3 1 2", b=[1, 4, 5])',
                 "description": "Solve a dependent 3x3 system: returns the parametric family of solutions."},
                {"command": 'execution = tool.execute(operation="eigen", a=[[2, 0, 0], [0, 3, 4], [0, 4, 9]])',
                 "description": "Eigenvalues and eigenvectors of a 3x3 matrix."},
                {"command": 'execution = tool.execute(operation="multiply", a="1 2; 3 4", b="5; 6")',
                 "description": "Matrix times column vector."},
                {"command": 'execution = tool.execute(operation="determinant", a="0.5 1.25; 2 -3")',
                 "description": "Determinant with decimal entries, computed exactly."},
                {"command": 'execution = tool.execute(operation="cross", a=[1, 0, 0], b=[0, 1, 0])',
                 "description": "Cross product of two 3-D vectors."},
            ],
            user_metadata={
                "limitation": "Real (rational) entries only; no symbolic entries such as 'x' or 'sqrt(2)' (give "
                              "decimals instead). At most 12x12. Eigenvalues are exact or in radical form only for "
                              "2x2 and 3x3 (3x3 needs one rational eigenvalue for radical forms, otherwise decimals); "
                              "larger matrices get only the dominant eigenpair by power iteration plus the exact "
                              "characteristic polynomial.",
                "best_practice": "Give fractions as strings like '1/3' to keep them exact. For Ax = b pass A as a and "
                                 "b as a list; the result says whether the solution is unique, absent (with a "
                                 "least-squares solution when A has full column rank) or a parametric family.",
            },
        )

    def execute(self, operation: str = "summary", a: Any = None, b: Any = None, scalar: Any = None,
                exponent: Any = None, matrix: Any = None, power: Any = None) -> Dict[str, Any]:
        try:
            result = self._run(operation, a if a is not None else matrix, b, scalar,
                               exponent if exponent is not None else power)
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, ArithmeticError, TypeError, IndexError) as exc:
            return error_result(f"Could not compute {operation}: {type(exc).__name__}: {clip(exc, 200)}")
        return _fit(_clean(result))

    def _run(self, operation: Any, a: Any, b: Any, scalar: Any, exponent: Any) -> Dict[str, Any]:
        key = _norm_key(operation or "summary")
        op = _MATRIX_OPS.get(key) or _MATRIX_OPS.get(key.replace("_", ""))
        if op is None:
            raise ToolError(f"Unknown operation '{clip(operation, 40)}'. Use add, subtract, multiply, scalar, "
                            "transpose, determinant, inverse, rank, rref, solve, trace, power, lu, eigen, "
                            "characteristic_polynomial, dot, cross or summary.")
        result: Dict[str, Any] = {"operation": op}
        if op in ("dot", "cross"):
            u, v = _parse_vector(a, "a"), _parse_vector(b, "b")
            if len(u) != len(v):
                raise ToolError(f"The vectors have different lengths ({len(u)} and {len(v)}).")
            if op == "dot":
                dot = sum((x * y for x, y in zip(u, v, strict=False)), Fraction(0))
                result["result"] = _entry(dot)
                if dot.denominator != 1:
                    result["result_decimal"] = _approx(dot)
                nu = sum((x * x for x in u), Fraction(0))
                nv = sum((x * x for x in v), Fraction(0))
                result["norm_a"], exact_a = _sqrt_text(nu)
                result["norm_b"], exact_b = _sqrt_text(nv)
                if exact_a and not _sqrt_fraction(nu):
                    result["norm_a_exact"] = exact_a
                if exact_b and not _sqrt_fraction(nv):
                    result["norm_b_exact"] = exact_b
                if nu and nv:
                    cosine = max(-1.0, min(1.0, float(dot) / math.sqrt(float(nu) * float(nv))))
                    result["angle_degrees"] = math.degrees(math.acos(cosine))
                    result["orthogonal"] = dot == 0
                return result
            if len(u) == 2:
                z = u[0] * v[1] - u[1] * v[0]
                result.update({"result": _entry(z), "note": "For 2-D vectors the cross product is the scalar "
                                                            "z-component a1·b2 - a2·b1 (signed parallelogram area)."})
                return result
            if len(u) != 3:
                raise ToolError("The cross product needs two 3-D (or 2-D) vectors.")
            cross = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]]
            result.update(_vector_fields(cross, "result"))
            result["magnitude"], magnitude_exact = _sqrt_text(sum((x * x for x in cross), Fraction(0)))
            if magnitude_exact:
                result["magnitude_exact"] = magnitude_exact
            return result
        A = _parse_matrix(a, "a")
        rows, cols = len(A), len(A[0])
        square = rows == cols
        result["shape"] = f"{rows}x{cols}"

        def need_square() -> None:
            if not square:
                raise ToolError(f"{op} needs a square matrix; a is {rows}x{cols}.")

        if op in ("add", "subtract"):
            B = _parse_matrix(b, "b")
            if (len(B), len(B[0])) != (rows, cols):
                raise ToolError(f"Cannot {op} a {rows}x{cols} and a {len(B)}x{len(B[0])} matrix: shapes must match.")
            sign = 1 if op == "add" else -1
            result.update(_matrix_fields([[x + sign * y for x, y in zip(ra, rb, strict=False)] for ra, rb in zip(A, B, strict=False)], "result"))
            return result
        if op == "multiply":
            if b is None or b == "":
                raise ToolError("multiply needs b (a matrix or vector); for a number use operation='scalar'.")
            if isinstance(b, (int, float, Fraction)) and not isinstance(b, bool):
                op, scalar = "scalar", b
            else:
                B = _parse_matrix(b, "b", max_rows=MAX_DIM, max_cols=MAX_DIM)
                if len(B) == 1 and len(B[0]) == cols and cols != 1 and rows != 1:
                    B = _transpose(B)  # a flat list times a matrix: treat it as a column vector
                if len(B) != cols:
                    raise ToolError(f"Cannot multiply {rows}x{cols} by {len(B)}x{len(B[0])}: the columns of a must "
                                    "equal the rows of b.")
                product = _matmul(A, B)
                result["shape"] = f"{rows}x{len(B[0])}"
                result.update(_matrix_fields(product, "result"))
                return result
        if op == "scalar":
            if scalar in (None, ""):
                raise ToolError("operation='scalar' needs scalar, e.g. scalar=3 or scalar='1/2'.")
            factor = _to_fraction(scalar, "scalar")
            result.update(_matrix_fields([[factor * x for x in row] for row in A], "result"))
            return result
        if op == "transpose":
            result["shape"] = f"{cols}x{rows}"
            result.update(_matrix_fields(_transpose(A), "result"))
            return result
        if op == "rank":
            result["rank"] = _rank(A)
            result["full_rank"] = result["rank"] == min(rows, cols)
            return result
        if op == "rref":
            R, pivots = _rref(A)
            result.update(_matrix_fields(R, "result"))
            result["pivot_columns"] = [p + 1 for p in pivots]
            result["rank"] = len(pivots)
            return result
        if op == "solve":
            return self._solve(A, b, result)
        if op == "trace":
            need_square()
            result["result"] = sum((A[i][i] for i in range(rows)), Fraction(0))
            return result
        if op == "determinant":
            need_square()
            det = _det(A)
            result["result"] = det
            if det.denominator != 1:
                result["result_decimal"] = _approx(det)
            result["invertible"] = det != 0
            return result
        if op == "inverse":
            need_square()
            inverse = _inverse(A)
            det = _det(A)
            result["determinant"] = det
            if inverse is None:
                result.update({"invertible": False, "rank": _rank(A),
                               "message": "The matrix is singular (determinant 0), so it has no inverse. Use rref or "
                                          "solve for systems with this matrix."})
                return result
            result["invertible"] = True
            result.update(_matrix_fields(inverse, "result"))
            return result
        if op == "power":
            need_square()
            k = _to_int(exponent if exponent not in (None, "") else scalar, "exponent", -1000, 1000)
            base = A
            if k < 0:
                base = _inverse(A)
                if base is None:
                    raise ToolError("Negative powers need an invertible matrix; this one is singular.")
            k_abs = abs(k)
            bits = max(max(v.numerator.bit_length(), v.denominator.bit_length()) for row in base for v in row)
            if k_abs * (bits + rows.bit_length()) > 60_000:
                raise ToolError("The entries of that power would be enormous; use a smaller exponent.")
            out = _identity(rows)
            square_m = base
            while k_abs:
                if k_abs & 1:
                    out = _matmul(out, square_m)
                k_abs >>= 1
                if k_abs:
                    square_m = _matmul(square_m, square_m)
            result["exponent"] = k
            result.update(_matrix_fields(out, "result"))
            return result
        if op == "lu":
            need_square()
            P, L, U, swaps = _lu(A)
            result["equation"] = "P·A = L·U (P permutation, L unit lower triangular, U upper triangular)"
            result.update(_matrix_fields(P, "P"))
            result.update(_matrix_fields(L, "L"))
            result.update(_matrix_fields(U, "U"))
            result["row_swaps"] = swaps
            det_u = Fraction(1)
            for i in range(rows):
                det_u *= U[i][i]
            result["determinant"] = det_u * (-1) ** swaps
            if det_u == 0:
                result["note"] = "U has a zero on its diagonal: the matrix is singular."
            return result
        if op == "eigen":
            need_square()
            result.update(_eigen(A))
            return result
        if op == "charpoly":
            need_square()
            coeffs = _charpoly(A)
            result["polynomial"] = _poly_str(coeffs)
            result["coefficients"] = [_entry(c) for c in coeffs]
            result["definition"] = "det(λI - A), coefficients from the highest power down"
            return result
        # summary
        result["rank"] = _rank(A)
        result["square"] = square
        frob = sum((v * v for row in A for v in row), Fraction(0))
        result["frobenius_norm"] = math.sqrt(float(frob))
        if square:
            det = _det(A)
            result["trace"] = sum((A[i][i] for i in range(rows)), Fraction(0))
            result["determinant"] = det
            result["invertible"] = det != 0
            result["symmetric"] = all(A[i][j] == A[j][i] for i in range(rows) for j in range(cols))
            result["characteristic_polynomial"] = _poly_str(_charpoly(A))
            result["diagonal"] = all(A[i][j] == 0 for i in range(rows) for j in range(cols) if i != j)
            result["upper_triangular"] = all(A[i][j] == 0 for i in range(rows) for j in range(i))
            result["lower_triangular"] = all(A[i][j] == 0 for i in range(rows) for j in range(i + 1, cols))
        return result

    def _solve(self, A: Matrix, b: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        rows, cols = len(A), len(A[0])
        if b is None or b == "":
            raise ToolError("solve needs b, the right-hand side of Ax = b, e.g. b=[1, 2, 3].")
        B = _parse_matrix(b, "b", max_rows=MAX_DIM, max_cols=MAX_DIM)
        if len(B) == 1 and len(B[0]) == rows and rows != 1:
            B = _transpose(B)
        if len(B) != rows:
            raise ToolError(f"b has {len(B)} rows but A has {rows}; they must match.")
        k = len(B[0])
        R, pivots = _rref([ra + rb for ra, rb in zip(A, B, strict=False)], limit=cols)
        rank_a = len(pivots)
        inconsistent = any(all(v == 0 for v in R[i][:cols]) and any(v != 0 for v in R[i][cols:])
                           for i in range(rows))
        result["rank_A"] = rank_a
        result["unknowns"] = cols
        if inconsistent:
            result["solution_type"] = "none"
            result["message"] = "The system is inconsistent (a row reduces to 0 = nonzero), so it has no solution."
            if k == 1 and rank_a == cols:
                At = _transpose(A)
                normal = _inverse(_matmul(At, A))
                if normal is not None:
                    x = [row[0] for row in _matmul(normal, _matmul(At, B))]
                    result.update(_vector_fields(x, "least_squares_solution"))
                    result["least_squares_note"] = "x minimizing |Ax - b| (from the normal equations AᵀA x = Aᵀb)."
            return result
        names = [f"x{i + 1}" for i in range(cols)]
        if rank_a == cols:
            result["solution_type"] = "unique"
            solution = [[Fraction(0)] * k for _ in range(cols)]
            for i, pc in enumerate(pivots):
                solution[pc] = R[i][cols:]
            if k == 1:
                vector = [row[0] for row in solution]
                result.update(_vector_fields(vector, "solution"))
                result["equations"] = [f"{name} = {_entry(v)}" for name, v in zip(names, vector, strict=False)]
            else:
                result.update(_matrix_fields(solution, "solution"))
            return result
        result["solution_type"] = "infinitely many"
        if k != 1:
            result["message"] = ("The system has infinitely many solutions; solve one right-hand side at a time for "
                                 "a parametric description.")
            return result
        free = [c for c in range(cols) if c not in pivots]
        particular = [Fraction(0)] * cols
        for i, pc in enumerate(pivots):
            particular[pc] = R[i][cols]
        basis = []
        for f in free:
            v = [Fraction(0)] * cols
            v[f] = Fraction(1)
            for i, pc in enumerate(pivots):
                v[pc] = -R[i][f]
            basis.append(v)
        params = [f"t{i + 1}" for i in range(len(free))]
        equations = []
        for c in range(cols):
            if c in free:
                equations.append(f"{names[c]} = {params[free.index(c)]} (free)")
                continue
            terms = [] if particular[c] == 0 else [str(_entry(particular[c]))]
            for p_name, v in zip(params, basis, strict=False):
                coef = v[c]
                if coef == 0:
                    continue
                magnitude = abs(coef)
                coef_text = "" if magnitude == 1 else (f"{_entry(magnitude)}·" if magnitude.denominator == 1
                                                      else f"({_entry(magnitude)})·")
                sign = "-" if coef < 0 else "+"
                terms.append(f"{sign} {coef_text}{p_name}" if terms else f"{'-' if sign == '-' else ''}{coef_text}"
                                                                         f"{p_name}")
            equations.append(f"{names[c]} = {' '.join(terms) if terms else '0'}")
        result["free_variables"] = [names[f] for f in free]
        result["particular_solution"] = [_entry(v) for v in particular]
        result["null_space_basis"] = [[_entry(x) for x in v] for v in basis]
        result["equations"] = equations
        result["general_solution"] = "x = (" + ", ".join(str(_entry(v)) for v in particular) + ")" + "".join(
            f" + {p}·(" + ", ".join(str(_entry(x)) for x in v) + ")" for p, v in zip(params, basis, strict=False))
        return result
