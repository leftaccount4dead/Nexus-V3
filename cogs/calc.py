"""Advanced calculator: algebra, equations, and calculus via SymPy.

SymPy is lazy-imported so the bot still boots without it
(`pip install sympy` to enable). All heavy math runs in a thread.
"""

import asyncio
import re

import discord
from discord.ext import commands

from core import store, ui

MAX_LEN = 200
TIMEOUT = 10.0

_SYMBOLS = ("x", "y", "z", "t")


def need_sympy():
    try:
        import sympy
        return sympy
    except ImportError:
        return None


def parse_expr(sympy, text: str):
    """Parse user math into a SymPy expression with a locked namespace."""
    text = (text or "").strip().replace("^", "**")
    if not text or len(text) > MAX_LEN:
        raise ValueError("expression too long (max 200 chars)")
    if re.search(r"(__|import|exec|eval|open|os\.|sys\.|lambda)", text):
        raise ValueError("blocked keyword")
    text = _implicit_mult(text)
    scope = {name: sympy.Symbol(name) for name in _SYMBOLS}
    scope.update({
        "pi": sympy.pi, "e": sympy.E, "E": sympy.E,
        "oo": sympy.oo, "inf": sympy.oo,
        "sin": sympy.sin, "cos": sympy.cos, "tan": sympy.tan,
        "asin": sympy.asin, "acos": sympy.acos, "atan": sympy.atan,
        "exp": sympy.exp, "log": sympy.log, "ln": sympy.log,
        "sqrt": sympy.sqrt, "Abs": sympy.Abs, "abs": sympy.Abs,
        "factorial": sympy.factorial,
    })
    return sympy.sympify(text, locals=scope)


def _implicit_mult(text: str) -> str:
    """Insert * where humans omit it: 3x -> 3*x, 2(x+1) -> 2*(x+1).

    Function names (sin, log, ...) are never split: only a digit or ')'
    gains a '*', plus single variable letters directly before '('.
    """
    text = re.sub(r"(\d)(?=[a-zA-Z(])", r"\1*", text)
    text = re.sub(r"(\))(?=[a-zA-Z0-9(])", r"\1*", text)
    text = re.sub(r"(?<![a-zA-Z])([xyzte])(?=\()", r"\1*", text)
    return text


def split_pipes(args: str, expected: int):
    parts = [p.strip() for p in (args or "").split("|")]
    while len(parts) < expected:
        parts.append("")
    return parts[:expected]


def fmt(value) -> str:
    text = str(value)
    return text if len(text) <= 400 else text[:397] + "..."


class Calc(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot

    async def _run(self, ctx, label: str, func, *args):
        sympy = need_sympy()
        if sympy is None:
            await ui.send(ctx, ui.err("sympy not installed — pip install sympy"))
            return
        try:
            result = await asyncio.wait_for(asyncio.to_thread(func, sympy, *args), TIMEOUT)
        except asyncio.TimeoutError:
            await ui.send(ctx, ui.err("took too long — simplify it"))
            return
        except Exception as exc:
            await ui.send(ctx, ui.err(f"can't parse that ({str(exc)[:80]})"))
            return
        await ui.send(ctx, ui.panel(label, [fmt(line) for line in result]), 20)

    @staticmethod
    def _do_eval(sympy, expr):
        parsed = parse_expr(sympy, expr)
        out = [f"= {parsed}"]
        try:
            out.append(f"≈ {sympy.N(parsed)}")
        except Exception:
            pass
        return out

    @staticmethod
    def _do_solve(sympy, eq, var):
        var = (var or "").strip() or "x"
        symbol = sympy.Symbol(var)
        if "=" in eq:
            left, _, right = eq.partition("=")
            equation = sympy.Eq(parse_expr(sympy, left), parse_expr(sympy, right))
        else:
            equation = sympy.Eq(parse_expr(sympy, eq), 0)
        solutions = sympy.solve(equation, symbol)
        if not solutions:
            return ["no solution found"]
        return [f"{var} = {s}" for s in solutions]

    @staticmethod
    def _do_factor(sympy, expr):
        return [f"= {sympy.factor(parse_expr(sympy, expr))}"]

    @staticmethod
    def _do_expand(sympy, expr):
        return [f"= {sympy.expand(parse_expr(sympy, expr))}"]

    @staticmethod
    def _do_diff(sympy, expr, var):
        var = (var or "").strip() or "x"
        return [f"d/d{var} = {sympy.diff(parse_expr(sympy, expr), sympy.Symbol(var))}"]

    @staticmethod
    def _do_integrate(sympy, expr, var, lower, upper):
        var = (var or "").strip() or "x"
        symbol = sympy.Symbol(var)
        parsed = parse_expr(sympy, expr)
        if lower and upper:
            result = sympy.integrate(parsed, (symbol, parse_expr(sympy, lower), parse_expr(sympy, upper)))
            return [f"= {result}", f"≈ {sympy.N(result)}"]
        return [f"= {sympy.integrate(parsed, symbol)} + C"]

    @staticmethod
    def _do_limit(sympy, expr, var, point):
        var = (var or "").strip() or "x"
        return [f"= {sympy.limit(parse_expr(sympy, expr), sympy.Symbol(var), parse_expr(sympy, point))}"]

    @commands.group(name="calc", aliases=["math", "calculate"], invoke_without_command=True)
    async def calc(self, ctx, *, args: str = ""):
        """Evaluate, solve, and differentiate — see menu."""
        stripped = (args or "").strip()
        if stripped and stripped.lower() not in ("menu", "help"):
            if "=" in stripped:
                eq, _, var = stripped.partition("|")
                await self._run(ctx, "solve", self._do_solve, eq, var)
                return
            await self._run(ctx, "calc", self._do_eval, args)
            return
        await ctx.send(ui.calc_menu())

    @calc.command(name="solve", aliases=["eq"])
    async def calc_solve(self, ctx, *, args: str = ""):
        """Solve an equation: solve x**2 - 4 = 0 | x"""
        eq, _, var = args.partition("|")
        if not eq.strip():
            await ui.send(ctx, ui.err("usage: calc solve <equation> [| var]"))
            return
        await self._run(ctx, "solve", self._do_solve, eq, var)

    @calc.command(name="factor")
    async def calc_factor(self, ctx, *, args: str = ""):
        """Factor: factor x**2 - 4"""
        if not args.strip():
            await ui.send(ctx, ui.err("usage: calc factor <expression>"))
            return
        await self._run(ctx, "factor", self._do_factor, args)

    @calc.command(name="expand")
    async def calc_expand(self, ctx, *, args: str = ""):
        """Expand: expand (x + 1)**2"""
        if not args.strip():
            await ui.send(ctx, ui.err("usage: calc expand <expression>"))
            return
        await self._run(ctx, "expand", self._do_expand, args)

    @calc.command(name="diff", aliases=["dydx", "derivative"])
    async def calc_diff(self, ctx, *, args: str = ""):
        """Differentiate: diff x**3 | x"""
        expr, _, var = args.partition("|")
        if not expr.strip():
            await ui.send(ctx, ui.err("usage: calc diff <expression> [| var]"))
            return
        await self._run(ctx, "derivative", self._do_diff, expr, var)

    @calc.command(name="integrate", aliases=["int", "integral"])
    async def calc_integrate(self, ctx, *, args: str = ""):
        """Integrate: integrate x**2 | x  (definite: integrate x | x | 0 | 1)"""
        expr, var, lower, upper = split_pipes(args, 4)
        if not expr:
            await ui.send(ctx, ui.err("usage: calc integrate <expr> [| var] [| a] [| b]"))
            return
        await self._run(ctx, "integral", self._do_integrate, expr, var, lower, upper)

    @calc.command(name="limit", aliases=["lim"])
    async def calc_limit(self, ctx, *, args: str = ""):
        """Limit: limit sin(x)/x | x | 0"""
        expr, var, point = split_pipes(args, 3)
        if not expr or not point:
            await ui.send(ctx, ui.err("usage: calc limit <expr> | var | point"))
            return
        await self._run(ctx, "limit", self._do_limit, expr, var, point)


def setup(bot):
    bot.add_cog(Calc(bot))
