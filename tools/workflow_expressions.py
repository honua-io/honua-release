"""Evaluate GitHub Actions expressions statically; a value known only at run time stays an Unresolved."""
from __future__ import annotations

from dataclasses import dataclass
import re

TOKEN = re.compile(r"\s*(?:(?P<text>'(?:[^']|'')*')|(?P<number>-?\d+(?:\.\d+)?(?![\w.-]))|(?P<op>&&|\|\||==|!=|<=|>=|[!()<>,.\[\]])"
                   r"|(?P<name>[A-Za-z_][\w.*-]*))")
TEMPLATE = re.compile(r'\$\{\{(.*?)\}\}', re.DOTALL)
CONSTANTS = {'true': True, 'false': False, 'null': None}
# Status functions say when a job runs, not whether a caller can reach it.
STATUS_FUNCTIONS = {'always', 'success', 'failure', 'cancelled'}
COMPARISONS = {'==', '!=', '<', '>', '<=', '>='}


@dataclass(frozen=True)
class Unresolved:
    """An expression whose value only a run knows."""
    expression: str


def _tokens(expression: str) -> list[tuple[str, str]]:
    found, position = [], 0
    expression = expression.strip()
    while position < len(expression):
        match = TOKEN.match(expression, position)
        if not match:
            raise ValueError(f'unsupported workflow expression: {expression!r}')
        found.append((match.lastgroup, match.group(match.lastgroup)))
        position = match.end()
    return found


class _Parser:
    def __init__(self, expression: str, values: dict) -> None:
        self.tokens, self.values, self.position = _tokens(expression), values, 0

    def peek(self) -> str | None:
        return self.tokens[self.position][1] if self.position < len(self.tokens) else None

    def take(self) -> tuple[str, str]:
        token = self.tokens[self.position]
        self.position += 1
        return token

    def either(self):
        value = self.both()
        while self.peek() == '||':
            self.take()
            other = self.both()
            if isinstance(value, Unresolved):
                value = Unresolved(f'{value.expression} || {other}')
            else:
                value = value or other
        return value

    def both(self):
        value = self.comparison()
        while self.peek() == '&&':
            self.take()
            other = self.comparison()
            if isinstance(value, Unresolved):
                known_false = not isinstance(other, Unresolved) and not other
                value = False if known_false else Unresolved(f'{value.expression} && {other}')
            else:
                value = other if value else value
        return value

    def comparison(self):
        value = self.unary()
        if self.peek() in COMPARISONS:
            _, operator = self.take()
            other = self.unary()
            if isinstance(value, Unresolved) or isinstance(other, Unresolved) or operator not in ('==', '!='):
                return Unresolved(f'{value} {operator} {other}')
            return (value == other) is (operator == '==')
        return value

    def unary(self):
        if self.peek() == '!':
            self.take()
            value = self.unary()
            return Unresolved(f'!{value.expression}') if isinstance(value, Unresolved) else not value
        if self.peek() == '(':
            self.take()
            value = self.either()
            self.take()
            return value
        return self.atom()

    def atom(self):
        kind, text = self.take()
        if kind == 'text':
            return text[1:-1].replace("''", "'")
        if kind == 'number':
            return float(text)
        if self.peek() == '(':
            return self.members(self.call(text), text)
        if text in CONSTANTS:
            return CONSTANTS[text]
        return self.members(self.values.get(text, Unresolved(text)), text)

    def members(self, value, text: str):
        """`value`, or a run-time value when the expression reads a member of it."""
        path = text
        while self.peek() in ('[', '.'):
            opening = self.take()[1]
            path += opening + str(self.either() if opening == '[' else self.take()[1])
            if opening == '[':
                self.take()
                path += ']'
        return value if path == text else Unresolved(path)

    def call(self, name: str):
        self.take()
        arguments = []
        while self.peek() != ')':
            arguments.append(self.either())
            if self.peek() == ',':
                self.take()
        self.take()
        if name in STATUS_FUNCTIONS:
            return Unresolved(f'{name}()')
        if name == 'format' and not any(isinstance(item, Unresolved) for item in arguments):
            return re.sub(r'\{(\d+)\}', lambda match: str(arguments[int(match.group(1)) + 1]), arguments[0])
        return Unresolved(f'{name}({arguments})')


def evaluate(expression: object, values: dict):
    """The value of an `if:` or a `${{ }}` body, given the names (`inputs.x`, `matrix.y`) already known."""
    if not isinstance(expression, str):
        return expression
    whole = TEMPLATE.fullmatch(expression.strip())
    return _Parser(whole.group(1) if whole else expression, values).either()


def render(text: object, values: dict):
    """A workflow value with its `${{ }}` parts filled in; run-time parts keep their expression."""
    if not isinstance(text, str) or '${{' not in text:
        return text
    if TEMPLATE.fullmatch(text.strip()) and text.count('${{') == 1:
        return evaluate(text, values)

    def fill(match: re.Match) -> str:
        value = evaluate(match.group(1), values)
        if isinstance(value, Unresolved):
            return '${{' + value.expression + '}}'
        return '' if value is None else str(value).lower() if isinstance(value, bool) else str(value)

    return TEMPLATE.sub(fill, text)
