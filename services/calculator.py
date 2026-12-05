"""Bounded decimal arithmetic for the calculator tool."""
import ast
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
import operator
import re

OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
MAX_VALUE = Decimal("1e12")


def calculate(expression):
    if not re.fullmatch(r"[0-9.()+*/% \t-]+", expression) or "//" in expression or "**" in expression:
        raise ValueError("Use decimal numbers, +, -, *, /, parentheses and percent literals such as 18%.")
    nesting = 0
    for character in expression:
        nesting += (character == "(") - (character == ")")
        if nesting > 12:
            raise ValueError("The expression is nested too deeply.")
    expression = re.sub(r"(\d+(?:\.\d*)?|\.\d+)\s*%", r"(\1/100)", expression)
    if "%" in expression:
        raise ValueError("Percent applies to a numeric literal, for example 2500 * 18%.")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as error:
        raise ValueError("The expression is incomplete or invalid.") from error
    if sum(1 for _ in ast.walk(tree)) > 70:
        raise ValueError("The expression is too complicated.")

    def evaluate(node, depth=0):
        if depth > 12:
            raise ValueError("The expression is nested too deeply.")
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            value = Decimal(ast.get_source_segment(expression.strip(), node))
        elif isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            value = evaluate(node.operand, depth + 1)
            if isinstance(node.op, ast.USub):
                value = -value
        elif isinstance(node, ast.BinOp) and type(node.op) in OPERATIONS:
            left = evaluate(node.left, depth + 1)
            right = evaluate(node.right, depth + 1)
            if isinstance(node.op, ast.Div) and right == 0:
                raise ValueError("Division by zero.")
            value = OPERATIONS[type(node.op)](left, right)
        else:
            raise ValueError("Only basic arithmetic is supported.")
        if not value.is_finite() or abs(value) > MAX_VALUE:
            raise ValueError("A value is outside the supported magnitude.")
        return value

    try:
        with localcontext() as context:
            context.prec = 34
            value = evaluate(tree.body)
            rounded = value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
            return {
                "value": format(rounded.normalize(), "f") if rounded else "0",
                "rounded_2_places": format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f"),
            }
    except DecimalException as error:
        raise ValueError("The expression cannot be represented as a bounded decimal.") from error
