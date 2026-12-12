from decimal import Decimal, DivisionByZero, InvalidOperation

from discord.ext import commands

NUMBER_CHARS = set("0123456789.")
SUFFIXES = {
    "k": Decimal("1000"),
    "m": Decimal("1000000"),
}


class MathError(ValueError):
    pass


def format_number(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in {"", "-"}:
        return "0"
    return text


def tokenize(expr: str):
    text = (expr or "").strip().lower().replace("×", "x")
    if not text:
        raise MathError("empty")

    tokens = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "+-*/x()":
            tokens.append("*" if ch == "x" else ch)
            i += 1
            continue
        if ch in NUMBER_CHARS:
            start = i
            i += 1
            while i < len(text) and text[i] in NUMBER_CHARS:
                i += 1
            raw = text[start:i]
            if raw.count(".") > 1 or raw in {".", ""}:
                raise MathError(f"invalid number `{raw}`")
            multiplier = Decimal("1")
            if i < len(text) and text[i] in SUFFIXES:
                multiplier = SUFFIXES[text[i]]
                i += 1
            try:
                tokens.append(Decimal(raw) * multiplier)
            except InvalidOperation as error:
                raise MathError(f"invalid number `{raw}`") from error
            continue
        raise MathError(f"unexpected `{ch}`")
    return tokens


def parse_expression(tokens):
    def peek():
        return tokens[0] if tokens else None

    def take():
        return tokens.pop(0)

    def parse_factor():
        token = peek()
        if token == "+":
            take()
            return parse_factor()
        if token == "-":
            take()
            return -parse_factor()
        if token == "(":
            take()
            value = parse_expr()
            if peek() != ")":
                raise MathError("missing `)`")
            take()
            return value
        if isinstance(token, Decimal):
            return take()
        raise MathError("expected a number")

    def parse_term():
        value = parse_factor()
        while peek() in {"*", "/"}:
            op = take()
            right = parse_factor()
            if op == "*":
                value *= right
            else:
                if right == 0:
                    raise DivisionByZero
                value /= right
        return value

    def parse_expr():
        value = parse_term()
        while peek() in {"+", "-"}:
            op = take()
            right = parse_term()
            value = value + right if op == "+" else value - right
        return value

    result = parse_expr()
    if tokens:
        raise MathError("could not read the full expression")
    return result


def evaluate_math(expr: str) -> Decimal:
    return parse_expression(tokenize(expr))


class CalcCommands(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(name="math", aliases=["calc", "cal"])
    async def math(self, ctx: commands.Context, *, expr: str = ""):
        if not (expr or "").strip():
            await ctx.send("❌ Use: `m!math 1.5k / 1m`")
            return
        try:
            result = evaluate_math(expr)
        except DivisionByZero:
            await ctx.send("❌ Cannot divide by zero.")
            return
        except MathError as error:
            await ctx.send(f"❌ Invalid expression: {error}.")
            return
        except (InvalidOperation, ValueError):
            await ctx.send("❌ Invalid expression.")
            return
        await ctx.send(format_number(result))


async def setup(bot: commands.Bot):
    await bot.add_cog(CalcCommands(bot))
