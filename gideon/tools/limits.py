"""Bound decoded tool requests before copying or dispatching them."""

from math import isfinite


class ToolLimitError(ValueError):
    """A local execution budget was exceeded."""


MAX_CALLS = 16
MAX_DEPTH = 8
MAX_ITEMS = 512
MAX_CHARS = 16_384


def check_batch(calls):
    items = chars = 0

    def visit(value, depth):
        nonlocal items, chars
        items += 1
        if depth > MAX_DEPTH or items > MAX_ITEMS:
            raise ToolLimitError("Tool batch structure limit exceeded.")
        if isinstance(value, str):
            chars += len(value)
            if chars > MAX_CHARS:
                raise ToolLimitError("Tool batch text limit exceeded.")
        elif isinstance(value, dict):
            for key, child in value.items():
                visit(key, depth + 1)
                visit(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                visit(child, depth + 1)
        elif isinstance(value, int) and value.bit_length() > 4096:
            raise ToolLimitError("Tool integer limit exceeded.")
        elif isinstance(value, float) and not isfinite(value):
            raise ToolLimitError("Tool numeric limit exceeded.")

    for count, (name, arguments) in enumerate(calls, 1):
        if count > MAX_CALLS:
            raise ToolLimitError("Tool call count limit exceeded.")
        visit(name, 0)
        visit(arguments, 0)
