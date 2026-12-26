import ast
import operator
import math
from typing import Any

from gideon.tools.base import Tool
from gideon.tools.limits import ToolLimitError


class CalculatorTool(Tool):
    @property
    def name(self) -> str:
        return "calculator"

    @property
    def description(self) -> str:
        return "Calculates a mathematical expression."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": "Mathematical expression to calculate.",
                }
            },
            "required": ["expression"],
            "additionalProperties": False,
        }

    _operators = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.Pow: operator.pow,
        ast.Mod: operator.mod,
        ast.USub: operator.neg,
    }

    def execute(self, **kwargs: Any) -> int | float:
        expression = kwargs["expression"]
        if not isinstance(expression, str):
            raise TypeError("Calculator expression must be a string.")
        if len(expression) > 256:
            raise ToolLimitError("Calculator input limit exceeded.")
        try:
            tree = ast.parse(expression, mode="eval")
        except (SyntaxError, RecursionError) as error:
            raise ValueError("Invalid calculator expression.") from error
        if sum(1 for _ in ast.walk(tree)) > 65:
            raise ToolLimitError("Calculator syntax tree limit exceeded.")

        return self._evaluate(tree.body)

    def _evaluate(self, node: ast.AST) -> int | float:
        try:
            value = self._operation(node)
        except OverflowError as error:
            raise ToolLimitError("Calculator numeric limit exceeded.") from error
        if isinstance(value, int):
            if value.bit_length() > 4096:
                raise ToolLimitError("Calculator integer limit exceeded.")
        elif not isinstance(value, float) or not math.isfinite(value):
            raise ToolLimitError("Calculator real number limit exceeded.")
        return value

    def _operation(self, node: ast.AST) -> int | float:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value

            raise ValueError("Only numbers are allowed.")

        if isinstance(node, ast.BinOp):
            operation = self._operators.get(type(node.op))

            if operation is None:
                raise ValueError("Unsupported operator.")

            left = self._evaluate(node.left)
            right = self._evaluate(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(right) > 1024:
                    raise ToolLimitError("Calculator exponent limit exceeded.")
                if isinstance(left, int) and isinstance(right, int) and right > 0:
                    # Lower bound rejects large powers before allocating the result.
                    if (left.bit_length() - 1) * right >= 4096:
                        raise ToolLimitError("Calculator integer limit exceeded.")
            return operation(left, right)

        if isinstance(node, ast.UnaryOp):
            operation = self._operators.get(type(node.op))

            if operation is None:
                raise ValueError("Unsupported operator.")

            return operation(self._evaluate(node.operand))

        raise ValueError("Unsupported expression.")
