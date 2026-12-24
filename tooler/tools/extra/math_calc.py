"""Math tools: a safe scientific calculator, a unit converter and number theory helpers.

All three run locally with the standard library (``ast``, ``math``, ``fractions``, ``decimal``): no network, no API
key. The calculator never calls ``eval``: it walks the parsed expression and allows only numbers, arithmetic,
comparisons and a fixed list of functions and constants, with limits on input length (2,000 characters), nesting
(100 levels), power size (~10,000 digits) and factorials (up to 5,000!). Number theory inputs are bounded too
(factorization up to 10^30, with a time cap).
"""

from __future__ import annotations

import ast
import difflib
import math
import operator
import random
import re
import time
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import compress, islice
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool, time_left
from ._common import ToolError, clip, error_result

LOG10_2 = math.log10(2)


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def int_digits(n: int) -> int:
    """Decimal digits of |n|, without str() (which Python refuses past 4,300 digits)."""
    n = abs(n)
    if n < 10:
        return 1
    d = int((n.bit_length() - 1) * LOG10_2) + 1
    while n >= 10 ** d:
        d += 1
    while d > 1 and n < 10 ** (d - 1):
        d -= 1
    return d


def int_text(n: int, max_digits: int = 1000) -> Tuple[str, int]:
    """``n`` as text (scientific with 20 leading digits past ``max_digits``) and its digit count."""
    digits = int_digits(n)
    if digits <= max_digits:
        return str(n), digits
    lead = str(abs(n) // 10 ** (digits - 20))
    return f"{'-' if n < 0 else ''}{lead[0]}.{lead[1:]}e+{digits - 1}", digits


# =========================================================================== #
# Scientific calculator
# =========================================================================== #
MAX_INPUT = 2000
MAX_DEPTH = 100
MAX_POW_DIGITS = 10_000
MAX_INT_BITS = 70_000  # ~21,000 digits: the largest integer any step may produce
MAX_FACTORIAL = 5000
MAX_STATEMENTS = 50

_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
_CMPOPS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
           ast.Gt: operator.gt, ast.GtE: operator.ge}
FUNCTIONS = ("sin cos tan asin acos atan atan2 sinh cosh tanh log ln log10 log2 exp sqrt cbrt factorial comb perm "
             "gcd lcm floor ceil abs round min max sum hypot degrees radians").split()
CONSTANTS = ("pi", "e", "tau", "inf")
_LIST_FUNCS = ("min", "max", "sum", "hypot", "gcd", "lcm")
_SIN_DEG = {0: 0, 30: Fraction(1, 2), 90: 1, 150: Fraction(1, 2), 180: 0, 210: Fraction(-1, 2), 270: -1,
            330: Fraction(-1, 2)}
_ASSIGN = re.compile(r"^\s*([A-Za-z_]\w*)\s*=(?!=)(.*)$", re.S)
_TRANSLATE = str.maketrans({"^": "**", "×": "*", "÷": "/", "−": "-", "π": "pi", "·": "*"})


class CalcError(Exception):
    """A calculator error the model can act on."""


def _decimal_pi() -> Decimal:
    """pi to the current decimal context's precision (the recipe from the decimal module's docs)."""
    with localcontext() as ctx:
        ctx.prec += 2
        lasts, t, s, n, na, d, da = 0, Decimal(3), Decimal(3), 1, 0, 0, 24
        while s != lasts:
            lasts = s
            n, na = n + na, na + 8
            d, da = d + da, da + 32
            t = (t * n) / d
            s += t
    return +s


def _clean_float(x: float) -> Any:
    if math.isnan(x) or math.isinf(x):
        return str(x)
    y = float(f"{x:.15g}")
    return int(y) if y.is_integer() and abs(y) < 1e15 else y


def describe_value(value: Any, precision: Optional[int] = None) -> Dict[str, Any]:
    """A calculator value as JSON-friendly fields."""
    if isinstance(value, bool):
        return {"result": value}
    if isinstance(value, list):
        return {"result": [describe_value(v, precision)["result"] for v in value[:100]]}
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return describe_value(value.numerator, precision)
        with localcontext() as ctx:
            ctx.prec = precision or 20
            approx = Decimal(value.numerator) / Decimal(value.denominator)
        if max(int_digits(value.numerator), int_digits(value.denominator)) > 1000:
            return {"result": str(approx), "exact": False, "note": "The exact fraction is too long to show."}
        return {"result": f"{value.numerator}/{value.denominator}", "exact": True, "decimal": str(approx)}
    if isinstance(value, int):
        text, digits = int_text(value)
        return {"result": value} if digits <= 15 else {"result": text, "digits": digits}
    if isinstance(value, Decimal):
        if not value.is_finite():
            return {"result": str(value)}
        with localcontext() as ctx:
            ctx.prec = precision or 28
            v = (+value).normalize()
        return {"result": format(v, "f") if -7 <= v.adjusted() < ctx.prec else str(v)}
    return {"result": _clean_float(float(value))}


class _Calculator:
    def __init__(self, mode: str, degrees: bool, precision: Optional[int]) -> None:
        self.mode = mode  # "float", "exact" or "decimal"
        self.degrees = degrees
        self.precision = precision
        self.variables: Dict[str, Any] = {}
        self.notes: List[str] = []
        self.inexact = False
        self.source = ""

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    # values ------------------------------------------------------------- #
    def to_dec(self, x: Any) -> Any:
        if self.mode == "decimal" and isinstance(x, float):
            return Decimal(repr(x))
        return x

    def checked(self, value: Any) -> Any:
        if isinstance(value, complex):
            raise CalcError("The result is a complex number (e.g. a fractional power of a negative number), "
                            "which this calculator does not support.")
        big = value.bit_length() if isinstance(value, int) else (
            max(value.numerator.bit_length(), value.denominator.bit_length()) if isinstance(value, Fraction) else 0)
        if big > MAX_INT_BITS:
            raise CalcError("A step would produce a number with more than about 21,000 digits.")
        if self.mode == "exact" and isinstance(value, float):
            self.inexact = True
        return value

    def ratio(self, fr: Any) -> Any:
        """An exact table value (int or Fraction) in the current mode."""
        fr = Fraction(fr)
        if fr.denominator == 1:
            return fr.numerator
        if self.mode == "exact":
            return fr
        if self.mode == "decimal":
            return Decimal(fr.numerator) / Decimal(fr.denominator)
        return float(fr)

    def from_float(self, value: float, name: str) -> Any:
        if self.mode == "decimal":
            self.note(f"{name}() is computed in double precision (about 15 significant digits).")
            return Decimal(repr(value))
        return self.checked(value)

    def integer(self, x: Any, name: str) -> int:
        if isinstance(x, (bool, int)):
            return int(x)
        if isinstance(x, float) and x.is_integer() or isinstance(x, (Fraction, Decimal)) and x == int(x):
            return int(x)
        raise CalcError(f"{name}() needs whole numbers, got {describe_value(x)['result']}.")

    def literal(self, node: ast.Constant) -> Any:
        v = node.value
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise CalcError("Only real numbers are allowed (no strings, names in quotes or complex numbers).")
        if isinstance(v, float) and self.mode != "float":
            text = (ast.get_source_segment(self.source, node) or repr(v)).replace("_", "")
            try:
                return Fraction(text) if self.mode == "exact" else Decimal(text)
            except (ValueError, ArithmeticError):
                return Fraction(v) if self.mode == "exact" else Decimal(repr(v))
        return v

    def constant(self, name: str) -> Any:
        if self.mode == "decimal":
            if name == "inf":
                return Decimal("Infinity")
            if name == "e":
                return Decimal(1).exp()
            return _decimal_pi() * (2 if name == "tau" else 1)
        if self.mode == "exact" and name != "inf":
            self.note(f"{name} is irrational, so results that use it are decimal approximations.")
        return {"pi": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf}[name]

    # operators ---------------------------------------------------------- #
    def check_pow(self, a: Any, b: Any) -> None:
        if isinstance(b, Fraction) and b.denominator == 1:
            b = b.numerator
        if not isinstance(a, (int, Fraction)) or not isinstance(b, int):
            return
        base = abs(Fraction(a))
        if base in (0, 1) or b == 0:
            return
        try:
            size = abs(b) * max(math.log10(base.numerator), math.log10(base.denominator), 1e-300)
        except OverflowError:
            size = math.inf
        if size > MAX_POW_DIGITS:
            raise CalcError(f"That power would have about {size:.3g} digits; the limit is {MAX_POW_DIGITS:,}.")

    def binop(self, op: ast.operator, a: Any, b: Any) -> Any:
        if isinstance(a, list) or isinstance(b, list):
            raise CalcError(f"Lists are only allowed as arguments of {', '.join(_LIST_FUNCS)}.")
        a, b = self.to_dec(a), self.to_dec(b)
        exactish = isinstance(a, (int, Fraction)) and isinstance(b, (int, Fraction))
        if isinstance(op, ast.Pow):
            self.check_pow(a, b)
            result = Fraction(a) ** b if self.mode == "exact" and exactish and b < 0 else a ** b
        elif isinstance(op, ast.Div) and exactish and self.mode == "exact":
            result = Fraction(a) / Fraction(b)
        elif isinstance(op, ast.Div) and exactish and self.mode == "decimal":
            result = Decimal(a) / Decimal(b)
        else:
            result = _BINOPS[type(op)](a, b)
        return self.checked(result)

    # functions ---------------------------------------------------------- #
    def degree_trig(self, name: str, x: Any) -> Any:
        try:
            k = float(x)
        except (OverflowError, ValueError):
            return None
        if not k.is_integer():
            return None
        k = int(k) % 360
        s, c = _SIN_DEG.get(k), _SIN_DEG.get((k + 90) % 360)
        if name == "sin":
            return None if s is None else self.ratio(s)
        if name == "cos":
            return None if c is None else self.ratio(c)
        if k % 90 == 0:
            if c == 0:
                raise CalcError(f"tan({k}°) is undefined.")
            return 0
        if k % 45 == 0:
            return 1 if k in (45, 225) else -1
        return None

    def call(self, name: str, args: List[Any]) -> Any:
        args = [self.to_dec(a) for a in args]
        if name in _LIST_FUNCS:
            flat: List[Any] = []
            for a in args:
                flat.extend(self.to_dec(x) for x in a) if isinstance(a, list) else flat.append(a)
            if not flat:
                raise CalcError(f"{name}() needs at least one number.")
            if name in ("min", "max"):
                return (min if name == "min" else max)(flat)
            if name == "sum":
                total: Any = 0
                for x in flat:
                    total = self.binop(ast.Add(), total, x)
                return total
            if name == "hypot":
                return self.from_float(math.hypot(*[float(x) for x in flat]), name)
            ints = [self.integer(x, name) for x in flat]
            return self.checked(math.gcd(*ints) if name == "gcd" else math.lcm(*ints))
        if any(isinstance(a, list) for a in args):
            raise CalcError(f"{name}() takes numbers, not a list.")
        arity = {"atan2": (2, 2), "log": (1, 2), "comb": (2, 2), "perm": (1, 2), "round": (1, 2)}.get(name, (1, 1))
        if not arity[0] <= len(args) <= arity[1]:
            want = arity[0] if arity[0] == arity[1] else f"{arity[0]} or {arity[1]}"
            raise CalcError(f"{name}() takes {want} argument(s), got {len(args)}.")
        x = args[0]
        if name in ("sin", "cos", "tan"):
            if self.degrees:
                exact = self.degree_trig(name, x)
                if exact is not None:
                    return exact
                return self.from_float(getattr(math, name)(math.radians(float(x))), name)
            return self.from_float(getattr(math, name)(float(x)), name)
        if name in ("asin", "acos", "atan", "atan2"):
            value = getattr(math, name)(*[float(a) for a in args])
            return self.from_float(math.degrees(value) if self.degrees else value, name)
        if name in ("sinh", "cosh", "tanh"):
            return self.from_float(getattr(math, name)(float(x)), name)
        if name in ("log", "ln", "log10", "log2"):
            base = {"log10": 10, "log2": 2}.get(name, args[1] if len(args) == 2 else None)
            if x <= 0 or (base is not None and (base <= 0 or base == 1)):
                raise CalcError(f"{name}() needs a positive number (and a positive base other than 1).")
            if self.mode == "decimal":
                result = Decimal(x).ln()
                return result / Decimal(base).ln() if base is not None else result
            if base is None:
                return self.checked(math.log(x))
            if base in (2, 10):
                return self.checked(math.log2(x) if base == 2 else math.log10(x))
            return self.checked(math.log(x) / math.log(base))
        if name == "exp":
            return Decimal(x).exp() if self.mode == "decimal" else self.checked(math.exp(float(x)))
        if name in ("sqrt", "cbrt"):
            power = 2 if name == "sqrt" else 3
            if power == 2 and x < 0:
                raise CalcError("sqrt() of a negative number is not a real number.")
            if isinstance(x, (int, Fraction)):
                fr, sign = abs(Fraction(x)), -1 if x < 0 else 1
                roots = [_int_root(fr.numerator, power), _int_root(fr.denominator, power)]
                if roots[0] is not None and roots[1] is not None:
                    return self.ratio(sign * Fraction(roots[0], roots[1]))
            if self.mode == "decimal":
                d = Decimal(x)
                return d.sqrt() if power == 2 else (1 if d >= 0 else -1) * abs(d) ** (Decimal(1) / 3)
            return self.checked(math.sqrt(float(x)) if power == 2 else math.cbrt(float(x)))
        if name == "factorial":
            n = self.integer(x, name)
            if n < 0 or n > MAX_FACTORIAL:
                raise CalcError(f"factorial() takes a whole number from 0 to {MAX_FACTORIAL:,}.")
            return math.factorial(n)
        if name in ("comb", "perm"):
            ints = [self.integer(a, name) for a in args]
            if any(v < 0 for v in ints) or ints[0] > 10_000:
                raise CalcError(f"{name}() takes whole numbers 0 <= k, n <= 10,000.")
            return self.checked(math.comb(*ints) if name == "comb" else math.perm(*ints))
        if name in ("floor", "ceil"):
            return (math.floor if name == "floor" else math.ceil)(x)
        if name == "abs":
            return abs(x)
        if name == "round":
            if len(args) == 1:
                return round(x)
            digits = self.integer(args[1], name)
            return round(x, max(-100, min(digits, 100)))
        # degrees / radians
        if self.mode == "decimal":
            pi = _decimal_pi()
            return Decimal(x) * 180 / pi if name == "degrees" else Decimal(x) * pi / 180
        return self.checked(getattr(math, name)(float(x)))

    # tree walk ---------------------------------------------------------- #
    def eval(self, node: ast.AST, depth: int = 0) -> Any:
        if depth > MAX_DEPTH:
            raise CalcError(f"The expression nests more than {MAX_DEPTH} levels deep; split it with variables.")
        if isinstance(node, ast.Expression):
            return self.eval(node.body, depth)
        if isinstance(node, ast.Constant):
            return self.literal(node)
        if isinstance(node, ast.BinOp):
            chain = []  # walk left-nested chains (1+2+3+...) iteratively, so long sums do not count as nesting
            while isinstance(node, ast.BinOp):
                chain.append(node)
                node = node.left
            value = self.eval(node, depth + 1)
            for item in reversed(chain):
                if type(item.op) not in _BINOPS:
                    raise CalcError(f"The operator {type(item.op).__name__} is not allowed; use + - * / // % **.")
                value = self.binop(item.op, value, self.eval(item.right, depth + 1))
            return value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = self.eval(node.operand, depth + 1)
            if isinstance(value, list):
                raise CalcError("A list cannot be negated.")
            return -value if isinstance(node.op, ast.USub) else +value
        if isinstance(node, ast.Compare):
            left = self.to_dec(self.eval(node.left, depth + 1))
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self.to_dec(self.eval(comparator, depth + 1))
                if type(op) not in _CMPOPS or isinstance(left, list) or isinstance(right, list):
                    raise CalcError("Only == != < <= > >= between numbers are allowed.")
                if not _CMPOPS[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.Name):
            if node.id in self.variables:
                return self.variables[node.id]
            if node.id in CONSTANTS:
                return self.constant(node.id)
            hint = difflib.get_close_matches(node.id, list(self.variables) + FUNCTIONS + list(CONSTANTS), 1)
            raise CalcError(f"Unknown name '{node.id}'." + (f" Did you mean '{hint[0]}'?" if hint else "")
                            + " Define variables first, e.g. 'x = 2; x**2'.")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS:
                raise CalcError("Only these functions are allowed: " + ", ".join(FUNCTIONS) + ".")
            if node.keywords or any(isinstance(a, ast.Starred) for a in node.args):
                raise CalcError("Pass function arguments by position, e.g. log(8, 2).")
            return self.call(node.func.id, [self.eval(a, depth + 1) for a in node.args])
        if isinstance(node, (ast.List, ast.Tuple)):
            return [self.eval(e, depth + 1) for e in node.elts]
        raise CalcError(f"'{type(node).__name__}' is not allowed: use numbers, + - * / // % ** (or ^), "
                        "comparisons, variables and the listed functions.")

    def run_statement(self, text: str) -> Tuple[Optional[str], Any]:
        target = None
        match = _ASSIGN.match(text)
        if match:
            target, text = match.group(1), match.group(2)
            if target in FUNCTIONS or target in CONSTANTS:
                raise CalcError(f"'{target}' is a built-in name and cannot be assigned.")
        depth = level = 0
        for ch in text:
            level += 1 if ch in "([" else -1 if ch in ")]" else 0
            depth = max(depth, level)
        if depth > MAX_DEPTH:
            raise CalcError(f"The expression nests more than {MAX_DEPTH} levels deep.")
        self.source = text.strip()
        try:
            tree = ast.parse(self.source, mode="eval")
        except SyntaxError as exc:
            raise CalcError(f"Could not parse '{clip(self.source, 80)}': {exc.msg}.") from None
        except (RecursionError, MemoryError, ValueError):
            raise CalcError("The expression is too deeply nested or malformed.") from None
        value = self.eval(tree)
        self.variables["ans"] = value
        if target:
            self.variables[target] = value
        return target, value


def _int_root(n: int, power: int) -> Optional[int]:
    """The exact integer ``power``-th root of n >= 0, or None."""
    if power == 2:
        r = math.isqrt(n)
        return r if r * r == n else None
    if n.bit_length() > 3000:
        return None
    r = int(round(n ** (1 / 3))) if n < 2 ** 1000 else 1 << (n.bit_length() // 3)
    for _ in range(200):  # Newton steps for big n
        if r ** 3 <= n < (r + 1) ** 3:
            break
        r = max(1, (2 * r + n // (r * r)) // 3)
    for cand in (r - 1, r, r + 1):
        if cand >= 0 and cand ** 3 == n:
            return cand
    return None


class Scientific_Calculator_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Scientific_Calculator_Tool",
            tool_description="Evaluates math expressions and formulas safely (no code is run): arithmetic, powers, "
                             "comparisons, trig/log/exp/roots, factorial/comb/perm/gcd/lcm, min/max/sum/round and "
                             "the constants pi, e, tau, inf. Several statements with variables ('r = 3; pi*r**2'), "
                             "degrees or radians, exact fractions (exact=True) and high precision (precision=50). "
                             "Prefer this over Python_Code_Generator_Tool for plain arithmetic and formulas.",
            tool_version="1.0.0",
            input_types={
                "expression": "str - One or more expressions separated by ';' or newlines, e.g. 'sqrt(2)*3^2' or "
                              "'r = 3; pi*r**2'. '^' means power; 'ans' is the previous result. At most 2,000 "
                              "characters.",
                "angle_unit": "str - 'radians' (default) or 'degrees': the unit of sin/cos/tan inputs and of "
                              "asin/acos/atan/atan2 results.",
                "exact": "bool - Rational arithmetic with fractions (1/3 + 1/6 = 1/2) plus a decimal approximation. "
                         "Default False.",
                "precision": "int - Significant digits (1-1000) for high-precision decimal arithmetic; sqrt, exp, "
                             "log/ln and pi use that precision, other functions double precision.",
            },
            output_type="dict - {'result': number or string, 'expression', 'mode': 'float'|'exact'|'decimal', "
                        "'steps': [...] when there are several statements, 'variables', 'notes'}; exact fractions add "
                        "'exact': True and 'decimal'; huge integers add 'digits'; {'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(expression="250000 * (1 + 0.045/12)**(12*30)")',
                 "description": "Compound interest: 4.5% a year, compounded monthly, for 30 years."},
                {"command": 'execution = tool.execute(expression="r = 0.25; h = 2; pi * r**2 * h")',
                 "description": "Volume of a cylinder, using variables."},
                {"command": 'execution = tool.execute(expression="sin(30) + cos(60)", angle_unit="degrees")',
                 "description": "Trigonometry in degrees."},
                {"command": 'execution = tool.execute(expression="1/3 + 1/6 - 2/7", exact=True)',
                 "description": "Exact fraction arithmetic."},
                {"command": 'execution = tool.execute(expression="sqrt(2)", precision=50)',
                 "description": "Fifty significant digits."},
            ],
            user_metadata={
                "limitation": "No symbolic algebra (it cannot solve equations, simplify, differentiate or "
                              "integrate), no complex numbers, matrices, loops or user-defined functions. Powers "
                              "with more than ~10,000 digits, factorials above 5,000, nesting deeper than 100 and "
                              "inputs over 2,000 characters are refused. Float results show 15 significant digits.",
                "best_practice": "Prefer this over Python_Code_Generator_Tool for plain arithmetic and formulas; "
                                 "put a whole multi-step formula in one call with variables. Use exact=True for "
                                 "fractions and big-integer arithmetic, precision=N for many digits, and "
                                 "angle_unit='degrees' for degree trigonometry. For unit conversions use "
                                 "Unit_Converter_Tool; for primes and factorization use Number_Theory_Tool.",
            },
        )

    def execute(self, expression: str = "", angle_unit: str = "radians", exact: bool = False,
                precision: Optional[int] = None) -> Dict[str, Any]:
        text = str(expression or "").strip()
        if not text:
            return error_result("Give an expression, e.g. expression='2*(3+4)**2'.")
        if len(text) > MAX_INPUT:
            return error_result(f"The expression has {len(text):,} characters; the limit is {MAX_INPUT:,}.")
        unit = str(angle_unit or "radians").strip().lower()
        if unit not in ("rad", "radian", "radians", "deg", "degree", "degrees"):
            return error_result("angle_unit must be 'radians' or 'degrees'.")
        try:
            digits = int(precision) if precision not in (None, "", 0, "0") else None
        except (TypeError, ValueError):
            return error_result("precision must be a whole number of significant digits, e.g. 50.")
        if digits is not None and not 1 <= digits <= 1000:
            return error_result("precision must be between 1 and 1000 digits.")
        exact_mode = _as_bool(exact)
        mode = "exact" if exact_mode else "decimal" if digits else "float"
        calc = _Calculator(mode, unit.startswith("deg"), digits)
        statements = [s.strip() for s in re.split(r"[;\n]", text.translate(_TRANSLATE))]
        statements = [s for s in statements if s and not s.startswith("#")]
        if len(statements) > MAX_STATEMENTS:
            return error_result(f"At most {MAX_STATEMENTS} statements per call.")
        steps: List[Dict[str, Any]] = []
        current = ""
        try:
            with localcontext() as ctx:
                ctx.prec = (digits or 28) + 10
                for current in statements:
                    target, value = calc.run_statement(current)
                    step = {"input": clip(current, 200), **describe_value(value, digits)}
                    if target:
                        step["assigned"] = target
                    steps.append(step)
        except CalcError as exc:
            return error_result(str(exc), statement=clip(current, 200))
        except ZeroDivisionError:
            return error_result("Division by zero.", statement=clip(current, 200))
        except OverflowError:
            return error_result("A number became too large for floating point (over ~1.8e308). Use integers, "
                                "exact=True or precision=N for very large values.", statement=clip(current, 200))
        except (ValueError, ArithmeticError) as exc:
            return error_result(f"Math error: {exc or type(exc).__name__} (e.g. a value outside a function's "
                                "domain).", statement=clip(current, 200))
        except TypeError as exc:
            return error_result(f"Unsupported operation: {exc}.", statement=clip(current, 200))
        except RecursionError:
            return error_result("The expression is too deeply nested.", statement=clip(current, 200))
        last = steps[-1]
        out: Dict[str, Any] = {"expression": clip(text, 300), **{k: v for k, v in last.items()
                                                                 if k not in ("input", "assigned")}, "mode": mode}
        if mode == "exact" and calc.inexact:
            out["exact"] = False
            calc.note("Part of the calculation used floating point, so the result is approximate.")
        if calc.degrees:
            out["angle_unit"] = "degrees"
        if len(steps) > 1:
            out["steps"] = steps
        names = {k: describe_value(v, digits)["result"] for k, v in calc.variables.items() if k != "ans"}
        if names:
            out["variables"] = names
        if calc.notes:
            out["notes"] = calc.notes
        return out


# =========================================================================== #
# Unit converter
# =========================================================================== #
# Each unit: (symbol, name, factor to the dimension's base unit, extra aliases separated by '|').
# Factors are the exact legal definitions where one exists (inch = 0.0254 m, pound = 0.45359237 kg, ...).
_US_GAL = 3.785411784e-3
_IMP_GAL = 4.54609e-3
_LENGTHS = [("m", "meter", 1.0), ("km", "kilometer", 1e3), ("cm", "centimeter", 1e-2), ("mm", "millimeter", 1e-3),
            ("in", "inch", 0.0254), ("ft", "foot", 0.3048), ("yd", "yard", 0.9144), ("mi", "mile", 1609.344)]


def _plural(name: str) -> str:
    return {"foot": "feet", "inch": "inches", "century": "centuries", "hertz": "hertz",
            "millennium": "millennia"}.get(name, name + "s")


def _powered(power: int) -> List[Tuple[str, str, float, str]]:
    word, short = ("square", "sq") if power == 2 else ("cubic", "cu")
    units = []
    for sym, name, factor in _LENGTHS:
        names = [name, _plural(name)] + ([name.replace("meter", "metre"), _plural(name).replace("meter", "metre")]
                                         if "meter" in name else [])
        aliases = [f"{short} {sym}", f"{short}{sym}", f"{sym} {short}", f"{sym}{power}"]
        aliases += [f"{word} {n}" for n in names] + [f"{short} {n}" for n in names]
        units.append((f"{sym}{power}", f"{word} {name}", factor ** power, "|".join(aliases)))
    return units


_DIMENSIONS: Dict[str, Tuple[str, List[Tuple[str, str, float, str]]]] = {
    "length": ("m", [
        ("m", "meter", 1.0, "metre|metres"), ("km", "kilometer", 1e3, "kilometre|kilometres|kms"),
        ("cm", "centimeter", 1e-2, "centimetre|centimetres"), ("mm", "millimeter", 1e-3, "millimetre|millimetres"),
        ("um", "micrometer", 1e-6, "micron|microns|micrometre"), ("nm", "nanometer", 1e-9, "nanometre"),
        ("Å", "angstrom", 1e-10, "ångström"), ("in", "inch", 0.0254, "\"|inches"), ("ft", "foot", 0.3048, "'|feet"),
        ("yd", "yard", 0.9144, ""), ("mi", "mile", 1609.344, "statute mile"),
        ("nmi", "nautical mile", 1852.0, "NM"), ("mil", "thou", 2.54e-5, ""), ("fur", "furlong", 201.168, ""),
        ("au", "astronomical unit", 149597870700.0, "AU"), ("ly", "light-year", 9.4607304725808e15, "light year|lightyear"),
        ("pc", "parsec", 3.0856775814913673e16, "")]),
    "area": ("m2", _powered(2) + [
        ("ha", "hectare", 1e4, ""), ("are", "are", 100.0, ""), ("acre", "acre", 4046.8564224, "ac")]),
    "volume": ("m3", [u for u in _powered(3) if u[0] != "cm3"] + [
        ("L", "liter", 1e-3, "l|litre|litres|ltr"), ("mL", "milliliter", 1e-6, "ml|millilitre|cc|cm3|cubic centimeter|"
                                                                          "cubic centimeters|cubic centimetre"),
        ("cL", "centiliter", 1e-5, "cl|centilitre"), ("dL", "deciliter", 1e-4, "dl|decilitre"),
        ("gal", "US gallon", _US_GAL, "gallon|gallons|us gal|gal us"), ("qt", "US quart", _US_GAL / 4, "quart"),
        ("pt", "US pint", _US_GAL / 8, "pint"), ("cup", "US cup", _US_GAL / 16, "cups"),
        ("fl oz", "US fluid ounce", _US_GAL / 128, "floz|fl. oz|fluid ounce|fluid ounces|oz fl"),
        ("tbsp", "tablespoon", _US_GAL / 256, "tbs|tbl|tblsp"), ("tsp", "teaspoon", _US_GAL / 768, "tsps"),
        ("metric cup", "metric cup", 2.5e-4, ""), ("imp gal", "imperial gallon", _IMP_GAL, "uk gallon|uk gal"),
        ("imp pt", "imperial pint", _IMP_GAL / 8, "uk pint|uk pt"),
        ("imp fl oz", "imperial fluid ounce", _IMP_GAL / 160, "uk fl oz|uk fluid ounce"),
        ("bbl", "oil barrel", 0.158987294928, "barrel|barrels")]),
    "mass": ("kg", [
        ("kg", "kilogram", 1.0, "kilo|kilos|kilogramme"), ("g", "gram", 1e-3, "gramme|grammes|gm"),
        ("mg", "milligram", 1e-6, ""), ("ug", "microgram", 1e-9, "mcg"),
        ("t", "tonne", 1e3, "metric ton|metric tons|metric tonne"), ("lb", "pound", 0.45359237, "lbs"),
        ("oz", "ounce", 0.028349523125, ""), ("st", "stone", 6.35029318, ""),
        ("ton", "short ton", 907.18474, "us ton|us tons"), ("long ton", "long ton", 1016.0469088, "uk ton|imperial ton"),
        ("ct", "carat", 2e-4, ""), ("gr", "grain", 6.479891e-5, ""), ("ozt", "troy ounce", 0.0311034768, "oz t")]),
    "temperature": ("K", [
        ("C", "degree Celsius", 0.0, "celsius|degc|deg c|centigrade|degrees celsius|degrees c"),
        ("F", "degree Fahrenheit", 0.0, "fahrenheit|degf|deg f|degrees fahrenheit|degrees f"),
        ("K", "kelvin", 0.0, "degk|degrees kelvin"),
        ("R", "degree Rankine", 0.0, "rankine|degr")]),
    "time": ("s", [
        ("s", "second", 1.0, "sec|secs"), ("ms", "millisecond", 1e-3, "msec"), ("us", "microsecond", 1e-6, ""),
        ("ns", "nanosecond", 1e-9, ""), ("min", "minute", 60.0, "mins"), ("h", "hour", 3600.0, "hr|hrs"),
        ("d", "day", 86400.0, ""), ("wk", "week", 604800.0, ""), ("fortnight", "fortnight", 1209600.0, ""),
        ("mo", "month", 2629746.0, ""), ("yr", "year", 31556952.0, "y|years|annum"),
        ("decade", "decade", 315569520.0, ""), ("century", "century", 3155695200.0, ""),
        ("millennium", "millennium", 31556952000.0, "")]),
    "speed": ("m/s", [
        ("m/s", "meter per second", 1.0, "mps|meter/second|meters/second|metre/second|metres/second"),
        ("km/h", "kilometer per hour", 1 / 3.6, "kph|kmh|km/hr|kmph|km/hour|kilometer/hour|kilometre/hour"),
        ("mph", "mile per hour", 0.44704, "mi/h|mile/hour|mi/hr"), ("kn", "knot", 0.514444444444444, "kt|kts"),
        ("ft/s", "foot per second", 0.3048, "fps|foot/second|feet/second"),
        ("km/s", "kilometer per second", 1e3, "")]),
    "acceleration": ("m/s2", [
        ("m/s2", "meter per second squared", 1.0, "m/s/s|meter/second squared|meters/second squared"),
        ("ft/s2", "foot per second squared", 0.3048, "ft/s/s"),
        ("g0", "standard gravity", 9.80665, "G|gee|g-force|gn")]),
    "data size": ("B", []),
    "data rate": ("bit/s", []),
    "pressure": ("Pa", [
        ("Pa", "pascal", 1.0, ""), ("hPa", "hectopascal", 100.0, ""), ("kPa", "kilopascal", 1e3, ""),
        ("MPa", "megapascal", 1e6, ""), ("GPa", "gigapascal", 1e9, ""), ("bar", "bar", 1e5, "bars"),
        ("mbar", "millibar", 100.0, ""), ("atm", "standard atmosphere", 101325.0, "atmosphere|atmospheres"),
        ("psi", "pound per square inch", 6894.757293168361, "lbf/in2|pounds/square inch"),
        ("ksi", "kilopound per square inch", 6894757.293168361, ""), ("torr", "torr", 101325 / 760, ""),
        ("mmHg", "millimeter of mercury", 133.322387415, "mm hg"), ("inHg", "inch of mercury", 3386.389, "in hg")]),
    "energy": ("J", [
        ("J", "joule", 1.0, ""), ("kJ", "kilojoule", 1e3, ""), ("MJ", "megajoule", 1e6, ""),
        ("GJ", "gigajoule", 1e9, ""), ("cal", "calorie", 4.184, "small calorie"),
        ("kcal", "kilocalorie", 4184.0, "Cal|food calorie|food calories"), ("Wh", "watt-hour", 3600.0, "watt hour"),
        ("kWh", "kilowatt-hour", 3.6e6, "kilowatt hour|kilowatt hours"), ("MWh", "megawatt-hour", 3.6e9, ""),
        ("GWh", "gigawatt-hour", 3.6e12, ""), ("eV", "electronvolt", 1.602176634e-19, "electron volt"),
        ("BTU", "British thermal unit", 1055.05585262, "btu"), ("therm", "therm (US)", 105480400.0, ""),
        ("ft lbf", "foot-pound", 1.3558179483314004, "ft-lbf|foot pound|foot pounds|ft lb"),
        ("erg", "erg", 1e-7, "")]),
    "power": ("W", [
        ("W", "watt", 1.0, ""), ("mW", "milliwatt", 1e-3, ""), ("kW", "kilowatt", 1e3, ""),
        ("MW", "megawatt", 1e6, ""), ("GW", "gigawatt", 1e9, ""),
        ("hp", "horsepower (mechanical)", 745.6998715822702, "horsepower|bhp"),
        ("PS", "metric horsepower", 735.49875, "metric hp|cv"), ("BTU/h", "BTU per hour", 0.29307107017222, "btu/hr|btuh"),
        ("kcal/h", "kilocalorie per hour", 1.1622222222222222, ""),
        ("TR", "ton of refrigeration", 3516.8528420667, "refrigeration ton")]),
    "force": ("N", [
        ("N", "newton", 1.0, ""), ("kN", "kilonewton", 1e3, ""), ("mN", "millinewton", 1e-3, ""),
        ("dyn", "dyne", 1e-5, ""), ("lbf", "pound-force", 4.4482216152605, "pound force|pounds force"),
        ("kgf", "kilogram-force", 9.80665, "kilogram force|kp"), ("ozf", "ounce-force", 0.27801385095378125, ""),
        ("kip", "kip", 4448.2216152605, "kips")]),
    "angle": ("rad", [
        ("rad", "radian", 1.0, ""), ("deg", "degree", math.pi / 180, "°"), ("grad", "gradian", math.pi / 200, "gon"),
        ("arcmin", "arcminute", math.pi / 10800, "minute of arc"), ("arcsec", "arcsecond", math.pi / 648000,
                                                                     "second of arc"),
        ("turn", "turn", 2 * math.pi, "rev|revolution|revolutions|rotation"), ("mrad", "milliradian", 1e-3, "")]),
    "frequency": ("Hz", [
        ("Hz", "hertz", 1.0, ""), ("kHz", "kilohertz", 1e3, ""), ("MHz", "megahertz", 1e6, ""),
        ("GHz", "gigahertz", 1e9, ""), ("THz", "terahertz", 1e12, ""),
        ("rpm", "revolution per minute", 1 / 60, "rev/min|revolutions/minute"), ("rps", "revolution per second", 1.0,
                                                                                  "rev/s"),
        ("bpm", "beat per minute", 1 / 60, "beats/minute")]),
    "density": ("kg/m3", [
        ("kg/m3", "kilogram per cubic meter", 1.0, "kilograms/cubic meter"),
        ("g/cm3", "gram per cubic centimeter", 1e3, "g/cc|g/mL|grams/cubic centimeter"),
        ("g/L", "gram per liter", 1.0, "grams/liter"), ("kg/L", "kilogram per liter", 1e3, ""),
        ("mg/L", "milligram per liter", 1e-3, ""), ("lb/ft3", "pound per cubic foot", 16.018463373960138, "pcf"),
        ("lb/in3", "pound per cubic inch", 27679.904710203125, ""),
        ("lb/gal", "pound per US gallon", 119.82642731689663, "")]),
    "fuel economy": ("km/L", [
        ("km/L", "kilometer per liter", 1.0, "kmpl|kpl|kilometers/liter"),
        ("mpg", "mile per US gallon", 1609.344 / 3785.411784, "mpg us|us mpg|mi/gal|miles/gallon|mile/gallon"),
        ("mpg imp", "mile per imperial gallon", 1609.344 / 4546.09, "imperial mpg|uk mpg|mpg uk"),
        ("L/100km", "liter per 100 kilometers", 100.0, "liters/100km|litres/100km|liters/100 km|l/100 km")]),
}
_SI_DATA = [("k", "kilo", 1e3), ("M", "mega", 1e6), ("G", "giga", 1e9), ("T", "tera", 1e12), ("P", "peta", 1e15),
            ("E", "exa", 1e18)]
_IEC_DATA = [("Ki", "kibi", 2 ** 10), ("Mi", "mebi", 2 ** 20), ("Gi", "gibi", 2 ** 30), ("Ti", "tebi", 2 ** 40),
             ("Pi", "pebi", 2 ** 50)]
_DIMENSIONS["data size"][1].extend([("B", "byte", 1.0, "bytes|octet"), ("bit", "bit", 0.125, "b|bits")])
_DIMENSIONS["data size"][1].extend((f"{p}B", f"{n}byte", f, f"{p.upper()}B|{n}bytes") for p, n, f in _SI_DATA)
_DIMENSIONS["data size"][1].extend((f"{p}B", f"{n}byte", float(f), "") for p, n, f in _IEC_DATA)
_DIMENSIONS["data size"][1].extend((f"{p}bit", f"{n}bit", f / 8, f"{p}b|{p.upper()}b") for p, n, f in _SI_DATA)
_DIMENSIONS["data size"][1].extend((f"{p}bit", f"{n}bit", f / 8, "") for p, n, f in _IEC_DATA[:3])
_DIMENSIONS["data rate"][1].extend([("bit/s", "bit per second", 1.0, "bps|b/s"),
                                    ("B/s", "byte per second", 8.0, "Bps|byte/s|bytes/s")])
_DIMENSIONS["data rate"][1].extend((f"{p}bit/s", f"{n}bit per second", f, f"{p}bps|{p.upper()}bps|{p}b/s")
                                   for p, n, f in _SI_DATA[:4])
_DIMENSIONS["data rate"][1].extend((f"{p}B/s", f"{n}byte per second", f * 8, f"{p}Bps|{p.upper()}B/s")
                                   for p, n, f in _SI_DATA[:4])
_DIMENSIONS["data rate"][1].extend((f"{p}B/s", f"{n}byte per second", f * 8.0, "") for p, n, f in _IEC_DATA[:3])

_COOKING = ["mL", "L", "tsp", "tbsp", "fl oz", "cup", "metric cup", "pt", "qt", "gal", "imp pt", "imp fl oz", "g",
            "kg", "oz", "lb"]
_DIMENSION_ALIASES = {"distance": "length", "weight": "mass", "temp": "temperature", "duration": "time",
                      "velocity": "speed", "data": "data size", "storage": "data size", "file size": "data size",
                      "bandwidth": "data rate", "throughput": "data rate", "fuel": "fuel economy",
                      "consumption": "fuel economy", "cooking": "cooking", "kitchen": "cooking", "work": "energy",
                      "heat": "energy", "rotation": "frequency", "capacity": "volume"}
_UNIT_TRANS = str.maketrans({"²": "2", "³": "3", "µ": "u", "μ": "u", "°": "", "º": "", "·": " ", "⋅": " ",
                             "×": " ", "*": " ", "′": "'", "″": "\"", "’": "'", "”": "\""})


class _Unit:
    __slots__ = ("dim", "sym", "name", "factor")

    def __init__(self, dim: str, sym: str, name: str, factor: float) -> None:
        self.dim, self.sym, self.name, self.factor = dim, sym, name, factor

    @property
    def label(self) -> str:
        return {"C": "°C", "F": "°F", "R": "°R"}.get(self.sym, self.sym)

    def to_base(self, x: float) -> float:
        if self.dim == "temperature":
            return {"C": x + 273.15, "F": (x - 32) * 5 / 9 + 273.15, "K": x, "R": x * 5 / 9}[self.sym]
        if self.sym == "L/100km":
            if x == 0:
                raise ToolError("0 L/100km has no distance-per-volume equivalent (it would be infinite).")
            return 100.0 / x
        return x * self.factor

    def from_base(self, b: float) -> float:
        if self.dim == "temperature":
            return {"C": b - 273.15, "F": (b - 273.15) * 9 / 5 + 32, "K": b, "R": b * 9 / 5}[self.sym]
        if self.sym == "L/100km":
            if b == 0:
                raise ToolError("A fuel economy of 0 has no L/100km equivalent (it would be infinite).")
            return 100.0 / b
        return b / self.factor


def _norm_unit(text: Any) -> str:
    t = str(text or "").strip()
    if t in ("°", "º"):
        return "deg"
    t = t.translate(_UNIT_TRANS).replace("^", "")
    t = re.sub(r"\s+per\s+", "/", t, flags=re.I)
    t = re.sub(r"\s*/\s*", "/", t)
    return re.sub(r"\s+", " ", t).strip().rstrip(".")


def _build_index() -> Tuple[Dict[str, _Unit], Dict[str, List[_Unit]], Dict[str, List[_Unit]]]:
    exact: Dict[str, _Unit] = {}
    lower: Dict[str, List[_Unit]] = {}
    by_dim: Dict[str, List[_Unit]] = {}
    for dim, (_, units) in _DIMENSIONS.items():
        for sym, name, factor, extra in units:
            unit = _Unit(dim, sym, name, factor)
            by_dim.setdefault(dim, []).append(unit)
            for alias in [sym, name, _plural(name)] + [a for a in extra.split("|") if a]:
                key = _norm_unit(alias)
                exact.setdefault(key, unit)
                hits = lower.setdefault(key.lower(), [])
                if unit not in hits:
                    hits.append(unit)
    return exact, lower, by_dim


_EXACT_UNITS, _LOWER_UNITS, _UNITS_BY_DIM = _build_index()


def find_unit(text: Any) -> Tuple[_Unit, Optional[str]]:
    """The unit named by ``text`` (symbol, name, plural or alias) and a note if the name was ambiguous."""
    raw = str(text or "").strip()
    t = _norm_unit(raw)
    if not t:
        raise ToolError("A unit is missing, e.g. 'km', 'mph' or 'GiB'.")
    if t in _EXACT_UNITS:
        return _EXACT_UNITS[t], None
    low = t.lower()
    for cand in (low, re.sub(r"(?<=[a-z]{2})s\b", "", low), re.sub(r"(?<=[a-z]{2})es\b", "", low)):
        hits = _LOWER_UNITS.get(cand)
        if hits:
            note = None
            if len(hits) > 1:
                note = (f"'{raw}' could mean {' or '.join(f'{u.name} ({u.sym})' for u in hits[:3])}; read as "
                        f"{hits[0].name}. Use the exact symbol to choose.")
            return hits[0], note
    close = difflib.get_close_matches(low, list(_LOWER_UNITS), n=4, cutoff=0.75)
    hint = f" Did you mean {', '.join(repr(c) for c in close)}?" if close else \
        " Use action='list_units' to see the units of a dimension."
    raise ToolError(f"Unknown unit {raw!r}.{hint}")


def _sig(x: float, digits: int = 12) -> Any:
    if not math.isfinite(x):
        return str(x)
    value = float(f"{x:.{digits}g}")
    return int(value) if value.is_integer() and abs(value) < 1e15 else value


def _fmt(x: float, digits: int) -> str:
    if x == 0:
        return "0"
    text = f"{x:.{digits}g}"
    if "e" not in text and abs(x) >= 1e4:
        text = f"{float(text):,.{max(0, digits - int_digits(int(abs(x))))}f}".rstrip("0").rstrip(".")
    return text


_NUMBER = r"[-+]?(?:\d+\s+\d+/\d+|\d+/\d+|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?)"
_AMOUNT_RE = re.compile(r"(?:^|(?<=\s))(" + _NUMBER + r")\s*(?=\S|$)")


def _number(text: str) -> float:
    text = text.replace(",", "").strip()
    mixed = re.fullmatch(r"([-+]?)(\d+)\s+(\d+)/(\d+)", text)
    if mixed:
        value = int(mixed.group(2)) + int(mixed.group(3)) / int(mixed.group(4))
        return -value if mixed.group(1) == "-" else value
    if re.fullmatch(r"[-+]?\d+/\d+", text):
        num, den = text.split("/")
        if int(den) == 0:
            raise ToolError("Division by zero in the value.")
        return int(num) / int(den)
    return float(text)


def _amounts(text: str) -> List[Tuple[float, str]]:
    """'5 ft 3 in' -> [(5, 'ft'), (3, 'in')]; '100 km/h' -> [(100, 'km/h')]."""
    text = text.strip()
    marks = list(_AMOUNT_RE.finditer(text))
    if not marks or marks[0].start() != 0:
        raise ToolError(f"Could not find a number at the start of {text!r}; write e.g. '100 km/h' or '5 ft 3 in'.")
    out = []
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        unit = text[mark.end():end].strip().rstrip(",+").strip()
        if unit.lower() in ("and", "&"):
            unit = ""
        unit = re.sub(r"\s+(?:and|&)$", "", unit)
        out.append((_number(mark.group(1)), unit))
    return out


def _split_query(text: str) -> Tuple[str, str]:
    for pattern in (r"^(.*?)\s*(?:->|=>|→|=)\s*(.+)$", r"^(.*\S)\s+(?:to|into|as|in terms of)\s+(.+)$",
                    r"^(.*\S)\s+in\s+(.+)$"):
        m = re.match(pattern, text, re.I | re.S)
        if m:
            return m.group(1).strip(), m.group(2).strip(" ?")
    return text.strip(), ""


def _targets(text: str) -> List[_Unit]:
    """One unit, or several for a compound result ('ft in', 'h+min+s', 'lb and oz')."""
    try:
        return [find_unit(text)[0]]
    except ToolError:
        parts = [p for p in re.split(r"\s*(?:\+|,|\band\b|&|\s)\s*", text) if p]
        if len(parts) < 2:
            raise
        return [find_unit(p)[0] for p in parts]


class Unit_Converter_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Unit_Converter_Tool",
            tool_description="Converts quantities between units, from free text ('100 km/h to mph', '5 ft 3 in to "
                             "cm', '72 F in C', '3.5 GiB to MB') or value/from_unit/to_unit: length, area, volume, "
                             "mass, temperature, time, speed, acceleration, data size (SI kB/MB and IEC KiB/MiB, bits "
                             "and bytes), data rate, pressure, energy, power, force, angle, frequency, density, fuel "
                             "economy (mpg <-> L/100km) and cooking measures. Lists the units of a dimension. Not for "
                             "currencies: use Currency_Exchange_Tool.",
            tool_version="1.0.0",
            input_types={
                "query": "str - Free text 'VALUE UNIT to UNIT', e.g. '100 km/h to mph' or '160 cm to ft in' (a "
                         "compound target gives feet and inches). Alternative to value/from_unit/to_unit.",
                "value": "float - The number to convert (a compound text like '5 ft 3 in' also works).",
                "from_unit": "str - The unit of value: symbol, name or plural, e.g. 'km/h', 'pounds', 'GiB', 'F'.",
                "to_unit": "str or list - The target unit, a compound target ('ft in', 'h min'), or a list of units. "
                           "Omit it to convert to every unit of the dimension.",
                "action": "str - 'convert' (default) or 'list_units'.",
                "dimension": "str - For list_units: e.g. 'length', 'data size', 'fuel economy', 'cooking'. Omit "
                             "to list the dimensions.",
                "precision": "int - Significant digits in result_text (default 6, 1-15).",
            },
            output_type="dict - {'value', 'from_unit', 'to_unit', 'dimension', 'result', 'result_text', 'formula', "
                        "'notes'}; several targets give 'results': [...]; list_units gives {'dimension', "
                        "'base_unit', 'units': [...]}; {'error': ...} on failure or a dimension mismatch.",
            demo_commands=[
                {"command": 'execution = tool.execute(query="100 km/h to mph")', "description": "Speed."},
                {"command": 'execution = tool.execute(query="5 ft 3 in to cm")', "description": "Compound length."},
                {"command": 'execution = tool.execute(value=98.6, from_unit="F", to_unit="C")',
                 "description": "Temperature (affine conversion)."},
                {"command": 'execution = tool.execute(value=6.5, from_unit="L/100km", to_unit="mpg")',
                 "description": "Fuel economy (an inverse conversion)."},
                {"command": 'execution = tool.execute(action="list_units", dimension="data size")',
                 "description": "List the units of a dimension."},
            ],
            user_metadata={
                "limitation": "Fixed factors only: no currencies, no density-dependent conversions (cups of flour to "
                              "grams), no compound unit algebra beyond the listed units. 'gal', 'cup', 'pt' and "
                              "'mpg' are US measures (imperial ones are 'imp gal', 'imp pt', 'mpg imp'); 'ton' is "
                              "the US short ton ('t' is the metric tonne); month and year are Gregorian averages.",
                "best_practice": "Use exact symbols when case matters: 'MB' megabytes vs 'Mb' megabits, 'mW' vs "
                                 "'MW'. For a formula that mixes units, convert here first, then compute with "
                                 "Scientific_Calculator_Tool.",
            },
        )

    def execute(self, query: str = "", value: Any = None, from_unit: str = "", to_unit: Any = "",
                action: str = "convert", dimension: str = "", precision: Any = 6) -> Dict[str, Any]:
        action = str(action or "convert").strip().lower().replace(" ", "_")
        if action in ("list", "units", "list_units", "listunits"):
            return self._list(dimension)
        if action != "convert":
            return error_result("action must be 'convert' or 'list_units'.")
        try:
            digits = max(1, min(int(float(precision)), 15)) if precision not in (None, "") else 6
        except (TypeError, ValueError):
            return error_result("precision must be a whole number of significant digits, e.g. 6.")
        query = str(query or "").strip()
        if len(query) > 500 or len(str(from_unit or "")) > 100 or len(str(to_unit or "")) > 300:
            return error_result("The query is too long; give one quantity and its target unit.")
        try:
            left, right = _split_query(query) if query else ("", "")
            if not left:
                if value in (None, ""):
                    return error_result("Give query='100 km/h to mph', or value, from_unit and to_unit.")
                left = f"{value} {from_unit or ''}".strip()
            amounts = _amounts(left)
            if len(amounts) == 1 and not amounts[0][1] and from_unit:
                amounts = [(amounts[0][0], str(from_unit))]
            if any(not unit for _, unit in amounts):
                return error_result("Give the unit of the value, e.g. from_unit='km' or query='5 km to mi'.")
            notes: List[str] = []
            units = []
            for _, unit_text in amounts:
                unit, note = find_unit(unit_text)
                units.append(unit)
                if note:
                    notes.append(note)
            dim = units[0].dim
            if any(u.dim != dim for u in units):
                return error_result("The parts of the value have different dimensions: "
                                    + ", ".join(f"{u.sym} ({u.dim})" for u in units) + ".")
            if len(units) > 1 and dim in ("temperature", "fuel economy"):
                return error_result(f"A {dim} cannot be given in several parts.")
            base = sum(u.to_base(x) for (x, _), u in zip(amounts, units, strict=True))
            if dim == "temperature" and base < -1e-9:
                return error_result("That temperature is below absolute zero (0 K).")
            target_text = to_unit if to_unit not in (None, "", []) else right
            from_label = "+".join(u.label for u in units)
            shown = amounts[0][0] if len(amounts) == 1 else " ".join(f"{_sig(x)} {u.label}"
                                                                     for (x, _), u in zip(amounts, units, strict=True))
            out: Dict[str, Any] = {"value": _sig(shown) if isinstance(shown, float) else shown,
                                   "from_unit": from_label, "dimension": dim}
            if isinstance(target_text, (list, tuple)) or not str(target_text).strip():
                names = [str(t) for t in target_text] if isinstance(target_text, (list, tuple)) \
                    else [u.sym for u in _UNITS_BY_DIM[dim]]
                results = []
                for name in names[:40]:
                    unit, note = find_unit(name)
                    if unit.dim != dim:
                        raise ToolError(self._mismatch(units[0], unit))
                    converted = unit.from_base(base)
                    results.append({"to_unit": unit.label, "result": _sig(converted),
                                    "result_text": f"{_fmt(converted, digits)} {unit.label}"})
                    if note:
                        notes.append(note)
                out["results"] = results
            else:
                targets = _targets(str(target_text))
                for unit in targets:
                    if unit.dim != dim:
                        raise ToolError(self._mismatch(units[0], unit))
                if len(targets) == 1:
                    unit = targets[0]
                    converted = unit.from_base(base)
                    out.update(to_unit=unit.label, result=_sig(converted),
                               result_text=f"{_fmt(converted, digits)} {unit.label}")
                    if len(units) == 1 and units[0] is not unit:
                        out["formula"] = self._formula(units[0], unit, digits)
                else:
                    if dim in ("temperature", "fuel economy"):
                        return error_result(f"A {dim} cannot be split into several units.")
                    out.update(to_unit="+".join(u.label for u in targets), **self._compound(base, targets, digits))
            notes += self._notes(units + (targets if "results" not in out else []), dim)
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, OverflowError, ZeroDivisionError) as exc:
            return error_result(f"Could not convert that: {exc}")
        if notes:
            out["notes"] = list(dict.fromkeys(notes))
        return out

    @staticmethod
    def _mismatch(a: _Unit, b: _Unit) -> str:
        text = f"Cannot convert {a.dim} ({a.label}) to {b.dim} ({b.label}): the dimensions differ."
        if {a.dim, b.dim} == {"volume", "mass"}:
            text += " Volume to mass needs the substance's density (mass = density x volume)."
        elif {a.dim, b.dim} <= {"length", "time", "speed"}:
            text += " Length, time and speed are related by distance = speed x time; use Scientific_Calculator_Tool."
        elif {a.dim, b.dim} == {"energy", "power"}:
            text += " Energy = power x time (e.g. kWh = kW x h)."
        return text

    @staticmethod
    def _formula(a: _Unit, b: _Unit, digits: int) -> str:
        if a.dim == "temperature":
            slope = b.from_base(a.to_base(1.0)) - b.from_base(a.to_base(0.0))
            offset = b.from_base(a.to_base(0.0))
            text = f"{b.label} = {a.label} x {_fmt(slope, digits)}"
            if abs(offset) > 1e-12:
                text += f" {'+' if offset > 0 else '-'} {_fmt(abs(offset), digits)}"
            return text
        if (a.sym == "L/100km") != (b.sym == "L/100km"):
            return f"{b.label} = {_fmt(b.from_base(a.to_base(1.0)), digits)} / ({a.label})"
        return f"1 {a.label} = {_fmt(b.from_base(a.to_base(1.0)), digits)} {b.label}"

    @staticmethod
    def _compound(base: float, targets: List[_Unit], digits: int) -> Dict[str, Any]:
        targets = sorted(targets, key=lambda u: -u.factor)
        sign, rest = (-1 if base < 0 else 1), abs(base)
        parts = []
        for i, unit in enumerate(targets):
            amount = rest / unit.factor
            if i < len(targets) - 1:
                whole = math.floor(amount + 1e-9)
                rest = max(0.0, rest - whole * unit.factor)
                parts.append({"unit": unit.label, "value": whole})
            else:
                parts.append({"unit": unit.label, "value": _sig(amount, min(digits, 12))})
        if sign < 0:
            parts[0]["value"] = -parts[0]["value"]
        text = " ".join(f"{p['value'] if isinstance(p['value'], int) else _fmt(p['value'], digits)} {p['unit']}"
                        for p in parts)
        return {"result": text, "parts": parts, "result_text": text}

    @staticmethod
    def _notes(units: List[_Unit], dim: str) -> List[str]:
        syms = {u.sym for u in units}
        notes = []
        if syms & {"gal", "qt", "pt", "cup", "fl oz", "tbsp", "tsp", "mpg"}:
            notes.append("US customary measures; imperial ones are 'imp gal', 'imp pt', 'imp fl oz', 'mpg imp'.")
        if "ton" in syms:
            notes.append("'ton' is the US short ton (907.18 kg); the metric tonne is 't', the UK ton 'long ton'.")
        if syms & {"mo", "yr", "decade", "century", "millennium"}:
            notes.append("Months and years are Gregorian averages (30.436875 and 365.2425 days).")
        if dim in ("data size", "data rate") and any(re.match(r"[kMGTPE]B", s) for s in syms):
            notes.append("kB/MB/GB are decimal (SI, 1 GB = 10^9 bytes); KiB/MiB/GiB are binary (1 GiB = 2^30).")
        if "cal" in syms:
            notes.append("'cal' is the small calorie (4.184 J); food Calories are kilocalories ('kcal').")
        if "hp" in syms:
            notes.append("hp is mechanical horsepower (745.7 W); metric horsepower is 'PS'.")
        return notes

    @staticmethod
    def _list(dimension: Any) -> Dict[str, Any]:
        key = str(dimension or "").strip().lower().replace("_", " ")
        key = _DIMENSION_ALIASES.get(key, key)
        if not key:
            return {"dimensions": {dim: len(units) for dim, units in _UNITS_BY_DIM.items()},
                    "extra": {"cooking": "kitchen measures (volume and mass)"},
                    "note": "Call again with dimension='<name>' to list its units."}
        if key == "cooking":
            units = [_EXACT_UNITS[s] for s in _COOKING]
            return {"dimension": "cooking", "units": [{"symbol": u.sym, "name": u.name, "dimension": u.dim}
                                                      for u in units],
                    "note": "Volume and mass cannot be converted into each other without a density."}
        if key not in _UNITS_BY_DIM:
            close = difflib.get_close_matches(key, list(_UNITS_BY_DIM) + list(_DIMENSION_ALIASES), n=3, cutoff=0.6)
            return error_result(f"Unknown dimension {dimension!r}." + (f" Did you mean {', '.join(close)}?" if close
                                                                       else "") + " Dimensions: "
                                + ", ".join(_UNITS_BY_DIM) + ", cooking.")
        return {"dimension": key, "base_unit": _DIMENSIONS[key][0],
                "units": [{"symbol": u.label, "name": u.name} for u in _UNITS_BY_DIM[key]]}


# =========================================================================== #
# Number theory
# =========================================================================== #
MAX_DIGITS = 1000
MAX_FACTOR = 10 ** 30
MAX_NTH = 1_000_000
MAX_FIB = 100_000
MAX_COLLATZ_STEPS = 100_000
_MR_BASES = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41)
_MR_LIMIT = 3_317_044_064_679_887_385_961_981  # the 13 bases above are deterministic below this


def _sieve(limit: int) -> bytearray:
    flags = bytearray([1]) * (limit + 1)
    flags[0:2] = b"\x00\x00"
    for p in range(2, math.isqrt(limit) + 1):
        if flags[p]:
            flags[p * p::p] = bytes(len(range(p * p, limit + 1, p)))
    return flags


_SMALL_PRIMES = [p for p, f in enumerate(_sieve(10_000)) if f]


def _miller_rabin(n: int, bases: Any) -> bool:
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for a in bases:
        a %= n
        if a in (0, 1, n - 1):
            continue
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def is_prime(n: int) -> Tuple[bool, bool]:
    """(is n prime, is the answer certain). Deterministic below ~3.3e24, probabilistic (error < 4^-37) above."""
    if n < 2:
        return False, True
    for p in _SMALL_PRIMES[:168]:  # primes below 1000
        if n % p == 0:
            return n == p, True
    if n < 1_000_000:
        return True, True
    if n < _MR_LIMIT:
        return _miller_rabin(n, _MR_BASES), True
    rng = random.Random(n)
    prime = _miller_rabin(n, _MR_BASES + tuple(rng.randrange(2, n - 1) for _ in range(24)))
    return prime, not prime


def _brent(n: int, deadline: float) -> Optional[int]:
    """A non-trivial factor of the odd composite n by Pollard's rho (Brent's variant), or None at the deadline."""
    rng = random.Random(n)
    while time.monotonic() < deadline:
        y, c, m = rng.randrange(1, n), rng.randrange(1, n), 256
        g = r = q = 1
        x = ys = y
        while g == 1:
            x = y
            for _ in range(r):
                y = (y * y + c) % n
            k = 0
            while k < r and g == 1:
                ys = y
                for _ in range(min(m, r - k)):
                    y = (y * y + c) % n
                    q = q * abs(x - y) % n
                g = math.gcd(q, n)
                k += m
            r *= 2
            if g == 1 and time.monotonic() > deadline:
                return None
        if g == n:
            g = 1
            while g == 1:
                ys = (ys * ys + c) % n
                g = math.gcd(abs(x - ys), n)
        if g != n:
            return g
    return None


def factorize(n: int, seconds: float = 8.0) -> Tuple[Dict[int, int], List[int], bool]:
    """Prime factors of n >= 1 as {prime: exponent}, composites left unfactored at the time cap, and whether every
    prime factor is certain."""
    deadline = time.monotonic() + max(0.5, min(seconds, time_left(30) - 5))
    factors: Dict[int, int] = {}
    for p in _SMALL_PRIMES:
        if p * p > n:
            break
        while n % p == 0:
            factors[p] = factors.get(p, 0) + 1
            n //= p
    left: List[int] = []
    certain = True
    stack = [n] if n > 1 else []
    while stack:
        m = stack.pop()
        prime, sure = is_prime(m)
        if prime:
            factors[m] = factors.get(m, 0) + 1
            certain = certain and sure
            continue
        root = math.isqrt(m)
        d = root if root * root == m else _brent(m, deadline)
        if d is None:
            left.append(m)
        else:
            stack += [d, m // d]
    return dict(sorted(factors.items())), sorted(left), certain


def _parse_int(value: Any, name: str, max_digits: int = MAX_DIGITS) -> int:
    if isinstance(value, bool):
        raise ToolError(f"{name} must be a whole number, not {value!r}.")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer() or abs(value) >= 2 ** 53:
            raise ToolError(f"{name} must be a whole number; give large numbers as text (e.g. '2^89-1') to keep "
                            "every digit.")
        n = int(value)
    else:
        text = re.sub(r"[\s_,]", "", str(value or ""))
        if not text:
            raise ToolError(f"Give {name}, e.g. {name}=97.")
        if len(text) > max_digits + 20:
            raise ToolError(f"{name} is too long (at most {max_digits:,} digits).")
        if re.fullmatch(r"[-+]?\d+", text):
            n = int(text)
        else:
            try:
                _, result = _Calculator("exact", False, None).run_statement(text.translate(_TRANSLATE))
            except (CalcError, ArithmeticError, ValueError, TypeError, RecursionError) as exc:
                raise ToolError(f"Could not read {name} {clip(text, 60)!r}: {exc}") from None
            if isinstance(result, Fraction) and result.denominator == 1:
                result = int(result)
            if isinstance(result, bool) or not isinstance(result, int):
                raise ToolError(f"{name} must be a whole number, e.g. 97 or '2^61-1'.")
            n = result
    if int_digits(n) > max_digits:
        raise ToolError(f"{name} has more than {max_digits:,} digits.")
    return n


def _factor_text(factors: Dict[int, int]) -> str:
    return " x ".join(f"{p}^{e}" if e > 1 else str(p) for p, e in factors.items()) or "1"


def _to_base(n: int, base: int) -> str:
    if base == 10:
        return str(n)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    sign, n = ("-" if n < 0 else ""), abs(n)
    if base in (2, 8, 16):
        return sign + format(n, {2: "b", 8: "o", 16: "x"}[base])
    out = []
    while True:
        n, r = divmod(n, base)
        out.append(digits[r])
        if not n:
            break
    return sign + "".join(reversed(out))


_ROMAN = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"),
          (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]
_ROMAN_RE = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")


def to_roman(n: int) -> str:
    out = []
    for value, letters in _ROMAN:
        count, n = divmod(n, value)
        out.append(letters * count)
    return "".join(out)


def _fib_pair(n: int, mod: Optional[int] = None) -> Tuple[int, int]:
    """(F(n), F(n+1)) by fast doubling."""
    a, b = 0, 1
    for bit in bin(n)[2:]:
        c, d = a * (2 * b - a), a * a + b * b
        if mod:
            c, d = c % mod, d % mod
        a, b = (d, (c + d) % mod if mod else c + d) if bit == "1" else (c, d)
    return a, b


_NT_ACTIONS = {"prime": "is_prime", "isprime": "is_prime", "primality": "is_prime", "factor": "factorize",
               "factorise": "factorize", "factors": "factorize", "factorization": "factorize",
               "prime_factors": "factorize", "next": "next_prime", "prev": "prev_prime", "previous_prime": "prev_prime",
               "nth": "nth_prime", "inverse": "modinv", "mod_inverse": "modinv", "modular_inverse": "modinv",
               "powmod": "modpow", "mod_pow": "modpow", "phi": "totient", "euler_phi": "totient",
               "divisor": "divisors", "perfect": "classify", "abundant": "classify", "deficient": "classify",
               "number_type": "classify", "convert_base": "base", "base_conversion": "base", "radix": "base",
               "roman_numeral": "roman", "digits": "digit_sum", "digitsum": "digit_sum", "fib": "fibonacci",
               "hailstone": "collatz", "3n+1": "collatz"}
_NT_ALL = ("is_prime", "factorize", "next_prime", "prev_prime", "nth_prime", "gcd", "lcm", "modinv", "modpow",
           "totient", "divisors", "classify", "base", "roman", "digit_sum", "fibonacci", "collatz")


class Number_Theory_Tool(BaseTool):
    tool_category = "Math"
    load_with_all = False

    def __init__(self) -> None:
        super().__init__(
            tool_name="Number_Theory_Tool",
            tool_description="Exact integer number theory: primality (deterministic Miller-Rabin below ~3.3e24, "
                             "probabilistic above, saying which), factorization (trial division plus Pollard's rho, "
                             "up to 10^30), next/previous/nth prime, gcd/lcm (with Bezout coefficients), modular "
                             "inverse and power, Euler's totient, divisors, perfect/abundant/deficient, base "
                             "conversion (2-36), Roman numerals, digit sums, Fibonacci numbers and Collatz sequences. "
                             "For general arithmetic use Scientific_Calculator_Tool.",
            tool_version="1.0.0",
            input_types={
                "action": "str - One of: is_prime, factorize, next_prime, prev_prime, nth_prime, gcd, lcm, modinv, "
                          "modpow, totient, divisors, classify, base, roman, digit_sum, fibonacci, collatz.",
                "n": "int or str - The number (text keeps big values exact; '2^61-1' style expressions work). For "
                     "nth_prime and fibonacci the index; for base a numeral in from_base; for roman a number or a "
                     "numeral like 'MCMXCIV'.",
                "numbers": "list - For gcd/lcm: two or more integers (or a comma-separated string).",
                "a": "int - For modinv/modpow: the base a (a^-1 mod m, a^b mod m).",
                "b": "int - For modpow: the exponent.",
                "m": "int - The modulus for modinv/modpow, or fibonacci modulo m.",
                "from_base": "int - For base: the base of n (2-36, default 10; 0x/0b/0o prefixes are read).",
                "to_base": "int or list - For base: target base(s) (default 2, 8, 10, 16); for digit_sum the base "
                           "of the digits (default 10).",
            },
            output_type="dict - Depends on the action, e.g. is_prime: {'n', 'is_prime', 'certain', 'method'}; "
                        "factorize: {'n', 'factors': [{'prime', 'exponent'}], 'factorization', 'complete'}; "
                        "{'error': ...} on failure.",
            demo_commands=[
                {"command": 'execution = tool.execute(action="is_prime", n="2^61-1")',
                 "description": "Primality of a Mersenne number."},
                {"command": 'execution = tool.execute(action="factorize", n=600851475143)',
                 "description": "Prime factorization."},
                {"command": 'execution = tool.execute(action="gcd", numbers=[84, 126, 210])',
                 "description": "Greatest common divisor and least common multiple."},
                {"command": 'execution = tool.execute(action="modinv", a=17, m=3120)',
                 "description": "Modular inverse (as in RSA key generation)."},
                {"command": 'execution = tool.execute(action="base", n="ff", from_base=16, to_base=2)',
                 "description": "Base conversion."},
                {"command": 'execution = tool.execute(action="roman", n=1994)', "description": "Roman numerals."},
            ],
            user_metadata={
                "limitation": "Integers only. Inputs up to 1,000 digits; factorization, totient and divisors up to "
                              "10^30 with an 8-second cap (a product of two large primes may stay unfactored, which "
                              "is reported); nth_prime up to the 1,000,000th; next/prev prime up to 10^100; "
                              "Fibonacci up to F(100000) (any n with m); Collatz up to 100,000 steps. Primality "
                              "above ~3.3e24 is probabilistic.",
                "best_practice": "Pass big numbers as strings or expressions ('10^18+9') so no digit is lost. Use "
                                 "Scientific_Calculator_Tool for ordinary arithmetic and Statistics_Tool for data.",
            },
        )

    def execute(self, action: str = "", n: Any = None, numbers: Any = None, a: Any = None, b: Any = None,
                m: Any = None, from_base: Any = 10, to_base: Any = None) -> Dict[str, Any]:
        act = re.sub(r"[\s-]+", "_", str(action or "").strip().lower())
        act = _NT_ACTIONS.get(act, act)
        if not act:
            act = "gcd" if numbers not in (None, "", []) else "modpow" if b not in (None, "") else \
                "modinv" if m not in (None, "") and a not in (None, "") else \
                "roman" if isinstance(n, str) and re.fullmatch(r"\s*[MDCLXVI]+\s*", n.upper()) and n.strip() \
                else "factorize"
        if act not in _NT_ALL:
            return error_result(f"Unknown action {action!r}. Use one of: {', '.join(_NT_ALL)}.")
        try:
            return getattr(self, "_" + act)(n=n, numbers=numbers, a=a, b=b, m=m, from_base=from_base,
                                            to_base=to_base)
        except ToolError as exc:
            return error_result(str(exc))
        except (ValueError, OverflowError, ZeroDivisionError, MemoryError) as exc:
            return error_result(f"Could not compute that: {exc}")

    @staticmethod
    def _is_prime(n: Any, **_: Any) -> Dict[str, Any]:
        value = _parse_int(n, "n")
        prime, certain = is_prime(value)
        small = next((p for p in _SMALL_PRIMES[:168] if value % p == 0), None) if value >= 2 else None
        method = "definition" if value < 2 else "trial division" if value < 1_000_000 or small else \
            "deterministic Miller-Rabin (13 bases)" if value < _MR_LIMIT else "Miller-Rabin with 37 bases"
        out: Dict[str, Any] = {"n": int_text(value)[0], "is_prime": prime, "certain": certain, "method": method}
        if small and small != value:
            out["smallest_factor"] = small
        if value < 2:
            out["note"] = "Primes are integers greater than 1."
        if prime and not certain:
            out["note"] = "Probable prime: a composite passes with probability below 4^-37."
        return out

    @staticmethod
    def _factorize(n: Any, **_: Any) -> Dict[str, Any]:
        value = _parse_int(n, "n", 40)
        if value == 0:
            raise ToolError("0 has no prime factorization.")
        if abs(value) > MAX_FACTOR:
            raise ToolError("Factorization is limited to |n| <= 10^30.")
        factors, left, certain = factorize(abs(value))
        out: Dict[str, Any] = {"n": value, "factors": [{"prime": p, "exponent": e} for p, e in factors.items()],
                               "factorization": ("-1 x " if value < 0 else "") + _factor_text(factors),
                               "is_prime": len(factors) == 1 and list(factors.values()) == [1] and not left,
                               "complete": not left}
        notes = []
        if left:
            out["unfactored"] = [str(x) for x in left]
            notes.append("Time cap reached: the unfactored part is composite but its factors are large.")
            out["factorization"] = " x ".join(([out["factorization"]] if factors else ["-1"] if value < 0 else [])
                                              + [f"({x})" for x in left])
        if not certain:
            notes.append("Some factors above ~3.3e24 are probable primes (Miller-Rabin).")
        if notes:
            out["notes"] = notes
        return out

    @staticmethod
    def _next_prime(n: Any, direction: int = 1, **_: Any) -> Dict[str, Any]:
        value = _parse_int(n, "n", 101)
        if abs(value) > 10 ** 100:
            raise ToolError("next_prime/prev_prime are limited to n <= 10^100.")
        if direction < 0 and value <= 2:
            raise ToolError("There is no prime below 2.")
        deadline = time.monotonic() + max(1.0, min(10.0, time_left(30) - 5))
        cand = max(value + direction, 2) if direction > 0 else value - 1
        while time.monotonic() < deadline:
            prime, certain = is_prime(cand)
            if prime:
                return {"n": int_text(value)[0], ("next_prime" if direction > 0 else "prev_prime"): int_text(cand)[0],
                        "gap": abs(cand - value), "certain": certain}
            cand += direction
        raise ToolError("No prime found within the time limit.")

    def _prev_prime(self, n: Any, **kw: Any) -> Dict[str, Any]:
        return self._next_prime(n, direction=-1)

    @staticmethod
    def _nth_prime(n: Any, **_: Any) -> Dict[str, Any]:
        k = _parse_int(n, "n", 8)
        if not 1 <= k <= MAX_NTH:
            raise ToolError(f"nth_prime needs 1 <= n <= {MAX_NTH:,}.")
        limit = 30 if k < 6 else int(k * (math.log(k) + math.log(math.log(k)))) + 10
        flags = _sieve(limit)
        prime = next(islice(compress(range(limit + 1), flags), k - 1, None))
        return {"n": k, "nth_prime": prime, "note": "The 1st prime is 2."}

    @staticmethod
    def _gcd(numbers: Any = None, n: Any = None, a: Any = None, b: Any = None, **_: Any) -> Dict[str, Any]:
        raw = numbers if numbers not in (None, "", []) else n if n not in (None, "") else \
            [x for x in (a, b) if x not in (None, "")]
        items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,;\s]+", str(raw).strip())
        values = [_parse_int(x, "numbers") for x in items if str(x).strip()]
        if len(values) < 2:
            raise ToolError("Give at least two integers, e.g. numbers=[84, 126].")
        if len(values) > 100:
            raise ToolError("At most 100 numbers.")
        g = 0
        lcm = 1
        for v in values:
            g = math.gcd(g, v)
            lcm = 0 if v == 0 or lcm == 0 else abs(lcm * v) // math.gcd(lcm, v)
            if int_digits(lcm) > 20_000:
                raise ToolError("The lcm grows past 20,000 digits.")
        out: Dict[str, Any] = {"numbers": [int_text(v)[0] for v in values][:20], "gcd": int_text(g)[0],
                               "lcm": int_text(lcm)[0], "coprime": g == 1}
        if len(values) == 2:
            x0, x1, r0, r1 = 1, 0, values[0], values[1]
            y0, y1 = 0, 1
            while r1:
                q = r0 // r1
                r0, r1, x0, x1, y0, y1 = r1, r0 - q * r1, x1, x0 - q * x1, y1, y0 - q * y1
            if r0 < 0:
                r0, x0, y0 = -r0, -x0, -y0
            out["bezout"] = {"x": int_text(x0)[0], "y": int_text(y0)[0],
                             "identity": f"{values[0]}*({x0}) + {values[1]}*({y0}) = {r0}"
                             if int_digits(values[0]) + int_digits(values[1]) < 200 else "a*x + b*y = gcd"}
        return out

    def _lcm(self, **kw: Any) -> Dict[str, Any]:
        return self._gcd(**kw)

    @staticmethod
    def _modinv(a: Any = None, n: Any = None, m: Any = None, **_: Any) -> Dict[str, Any]:
        base = _parse_int(a if a not in (None, "") else n, "a")
        mod = _parse_int(m, "m")
        if mod < 2:
            raise ToolError("The modulus m must be at least 2.")
        g = math.gcd(base, mod)
        if g != 1:
            raise ToolError(f"No inverse: gcd({base if int_digits(base) < 50 else 'a'}, "
                            f"{mod if int_digits(mod) < 50 else 'm'}) = {int_text(g)[0]}, not 1.")
        inv = pow(base, -1, mod)
        return {"a": int_text(base)[0], "m": int_text(mod)[0], "inverse": int_text(inv)[0],
                "check": f"a x inverse mod m = {base * inv % mod}"}

    @staticmethod
    def _modpow(a: Any = None, b: Any = None, m: Any = None, n: Any = None, **_: Any) -> Dict[str, Any]:
        base = _parse_int(a if a not in (None, "") else n, "a")
        exp = _parse_int(b, "b")
        mod = _parse_int(m, "m")
        if mod < 1:
            raise ToolError("The modulus m must be at least 1.")
        if exp < 0 and math.gcd(base, mod) != 1:
            raise ToolError("A negative exponent needs a and m to be coprime (the inverse must exist).")
        return {"a": int_text(base)[0], "b": int_text(exp)[0], "m": int_text(mod)[0],
                "result": int_text(pow(base, exp, mod))[0]}

    @staticmethod
    def _factored(n: Any, what: str) -> Tuple[int, Dict[int, int]]:
        value = _parse_int(n, "n", 40)
        if value < 1 or value > MAX_FACTOR:
            raise ToolError(f"{what} needs 1 <= n <= 10^30.")
        factors, left, _ = factorize(value)
        if left:
            raise ToolError(f"Could not factor n within the time cap, so {what} is unknown (n has large prime "
                            "factors).")
        return value, factors

    def _totient(self, n: Any, **_: Any) -> Dict[str, Any]:
        value, factors = self._factored(n, "the totient")
        phi = value
        for p in factors:
            phi = phi // p * (p - 1)
        return {"n": value, "totient": phi, "factorization": _factor_text(factors),
                "meaning": "How many of 1..n are coprime to n."}

    def _divisors(self, n: Any, **_: Any) -> Dict[str, Any]:
        value, factors = self._factored(n, "the divisor list")
        count = math.prod(e + 1 for e in factors.values())
        sigma = math.prod((p ** (e + 1) - 1) // (p - 1) for p, e in factors.items())
        out: Dict[str, Any] = {"n": value, "divisor_count": count, "divisor_sum": sigma,
                               "factorization": _factor_text(factors)}
        if count <= 5000:
            divs = [1]
            for p, e in factors.items():
                divs = [d * p ** k for d in divs for k in range(e + 1)]
            divs.sort()
            out["divisors"] = divs[:200]
            if count > 200:
                out["note"] = f"First 200 of {count} divisors."
        else:
            out["note"] = f"{count:,} divisors: too many to list."
        return out

    def _classify(self, n: Any, **_: Any) -> Dict[str, Any]:
        value, factors = self._factored(n, "the classification")
        sigma = math.prod((p ** (e + 1) - 1) // (p - 1) for p, e in factors.items())
        aliquot = sigma - value
        kind = "perfect" if aliquot == value else "abundant" if aliquot > value else "deficient"
        return {"n": value, "classification": kind, "aliquot_sum": aliquot,
                "meaning": "Aliquot sum = sum of the divisors below n; perfect if equal to n, abundant if larger."}

    @staticmethod
    def _base(n: Any, from_base: Any = 10, to_base: Any = None, **_: Any) -> Dict[str, Any]:
        text = re.sub(r"[\s_]", "", str(n if n is not None else "")).lower()
        if not text:
            raise ToolError("Give n, e.g. n='ff' with from_base=16.")
        if len(text) > 400:
            raise ToolError("n is too long for base conversion (at most 400 characters).")
        sign = "-" if text.startswith("-") else ""
        text = text.lstrip("+-")
        src = _parse_int(from_base if from_base not in (None, "") else 10, "from_base", 3)
        prefix = {"0x": 16, "0b": 2, "0o": 8}.get(text[:2])
        if prefix and (src in (10, prefix)):
            src, text = prefix, text[2:]
        if not 2 <= src <= 36:
            raise ToolError("from_base must be between 2 and 36.")
        try:
            value = int(sign + text, src)
        except ValueError:
            raise ToolError(f"{clip(text, 40)!r} is not a valid base-{src} numeral.") from None
        targets = to_base if isinstance(to_base, (list, tuple)) else \
            re.split(r"[,;\s]+", str(to_base).strip()) if to_base not in (None, "") else [2, 8, 10, 16]
        reps: Dict[str, str] = {}
        for t in targets[:10]:
            tb = _parse_int(t, "to_base", 3)
            if not 2 <= tb <= 36:
                raise ToolError("to_base must be between 2 and 36.")
            reps[str(tb)] = _to_base(value, tb)
        return {"input": clip(sign + text, 100), "from_base": src, "decimal": str(value), "representations": reps}

    @staticmethod
    def _roman(n: Any, **_: Any) -> Dict[str, Any]:
        text = str(n if n is not None else "").strip()
        if re.fullmatch(r"[MDCLXVImdclxvi]+", text):
            numeral = text.upper()
            values = {"M": 1000, "D": 500, "C": 100, "L": 50, "X": 10, "V": 5, "I": 1}
            total = 0
            for i, ch in enumerate(numeral):
                v = values[ch]
                total += -v if i + 1 < len(numeral) and values[numeral[i + 1]] > v else v
            if not _ROMAN_RE.match(numeral) or not 1 <= total <= 3999:
                raise ToolError(f"{numeral!r} is not a standard Roman numeral"
                                + (f" (it reads as {total}, written {to_roman(total)})." if 1 <= total <= 3999
                                   else "."))
            return {"numeral": numeral, "value": total}
        value = _parse_int(n, "n", 5)
        if not 1 <= value <= 3999:
            raise ToolError("Standard Roman numerals cover 1 to 3999.")
        return {"value": value, "numeral": to_roman(value)}

    @staticmethod
    def _digit_sum(n: Any, to_base: Any = None, **_: Any) -> Dict[str, Any]:
        value = abs(_parse_int(n, "n"))
        base = _parse_int(to_base if to_base not in (None, "") else 10, "to_base", 3)
        if not 2 <= base <= 36:
            raise ToolError("to_base must be between 2 and 36.")
        digits = _to_base(value, base)
        total = sum(int(ch, 36) for ch in digits)
        root = 0 if value == 0 else 1 + (value - 1) % (base - 1)
        return {"n": int_text(value)[0], "base": base, "digit_count": len(digits), "digit_sum": total,
                "digital_root": root, "palindrome": digits == digits[::-1]}

    @staticmethod
    def _fibonacci(n: Any, m: Any = None, **_: Any) -> Dict[str, Any]:
        mod = _parse_int(m, "m") if m not in (None, "") else None
        k = _parse_int(n, "n", 19 if mod else 7)
        if mod is not None and mod < 1:
            raise ToolError("The modulus m must be at least 1.")
        if mod is None and abs(k) > MAX_FIB:
            raise ToolError(f"Without a modulus, n is limited to |n| <= {MAX_FIB:,}; give m for F(n) mod m.")
        value = _fib_pair(abs(k), mod)[0]
        if k < 0 and k % 2 == 0:
            value = -value % mod if mod else -value
        text, count = int_text(value)
        out: Dict[str, Any] = {"n": k, "fibonacci": text, "digits": count}
        if mod:
            out = {"n": k, "m": mod, "fibonacci_mod_m": value}
        elif 0 <= k <= 30:
            out["sequence"] = [_fib_pair(i)[0] for i in range(k + 1)]
        if count > 1000 and not mod:
            out["note"] = "Shown in scientific form: the full value has too many digits."
        return out

    @staticmethod
    def _collatz(n: Any, **_: Any) -> Dict[str, Any]:
        value = _parse_int(n, "n", 40)
        if not 1 <= value <= MAX_FACTOR:
            raise ToolError("collatz needs 1 <= n <= 10^30.")
        seq, x, peak, steps = [value], value, value, 0
        while x != 1 and steps < MAX_COLLATZ_STEPS:
            x = x // 2 if x % 2 == 0 else 3 * x + 1
            steps += 1
            peak = max(peak, x)
            if len(seq) < 60:
                seq.append(x)
        out: Dict[str, Any] = {"n": value, "steps": steps, "reached_1": x == 1, "max_value": peak,
                               "sequence": seq}
        if steps >= 60:
            out["note"] = f"Sequence shows the first 60 of {steps + 1} terms."
        if x != 1:
            out["note"] = f"Stopped after {MAX_COLLATZ_STEPS:,} steps without reaching 1."
        return out
