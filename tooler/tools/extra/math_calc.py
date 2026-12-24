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
from typing import Any, Dict, List, Optional, Tuple

from ..base import BaseTool, time_left
from ._common import clip, error_result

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
            for op, comparator in zip(node.ops, node.comparators):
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
