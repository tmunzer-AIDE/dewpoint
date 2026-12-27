# SPDX-License-Identifier: Apache-2.0
"""Dewpoint's own check of JSON Schema (2020-12), for the keywords its schemas use.

`unread` says why a schema is not one the check reads. A schema it doesn't read is refused by name, never checked
against with the keyword left out.

`errors` and `fits` check a value against a schema. The work is counted in steps and stops at a budget: one for each
schema applied to a value, one for each keyword, one for each name or item a keyword walks, one for each value it
compares, and one more for each 64 characters (or 64 bits of a number) read. An `enum`'s entries are read once in a
check. A problem is a place and a rule, never text.

Its limits:
- Steps don't bound `pattern`: Python's regular expressions can take exponential time in the text's length. A step
  type's expression decides its own cost, and a workflow's own schemas may not use one.
- A check nests at most MAX_DEPTH schemas, not levels of the value. A recursive type applies several to each level (a
  property, its reference and a choice are three), so one that applies 4 is too costly at about 64 levels, and one that
  applies 5 at about 51.
- A `oneOf` tries every variant until two fit, so one of 40 variants or more over thousands of small rows can take
  more steps than an input is given."""

import math
import operator
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from dewpoint.engine.schema_refs import DEF_NAME, PREFIX

# What the value of a supported keyword must be.
Form = Literal[
    "type",  # a known type name, or a non-empty list of distinct ones
    "schema",  # one schema: an object or a boolean
    "schemas",  # a non-empty list of schemas
    "schema_list",  # a list of schemas
    "schema_map",  # an object of schemas, by names of the author's
    "names",  # a list of texts
    "names_map",  # an object of lists of texts, by names of the author's
    "list",
    "any",
    "count",  # a whole number, zero or more
    "number",
    "divisor",  # a number above zero
    "pattern",  # a regular expression that compiles
    "boolean",
    "text",
]

KEYWORDS: Final[Mapping[str, Form]] = {
    "type": "type",
    "enum": "list",
    "const": "any",
    "properties": "schema_map",
    "required": "names",
    "additionalProperties": "schema",
    "propertyNames": "schema",
    "items": "schema",
    "minItems": "count",
    "maxItems": "count",
    "uniqueItems": "boolean",
    "minLength": "count",
    "maxLength": "count",
    "pattern": "pattern",
    "minimum": "number",
    "maximum": "number",
    "minProperties": "count",
    "maxProperties": "count",
    "allOf": "schemas",
    "anyOf": "schemas",
    "oneOf": "schemas",
    "not": "schema",
    "$ref": "text",  # whether it resolves is `schema_refs.ref_problems`' business
    "$defs": "schema_map",
    "prefixItems": "schema_list",
    "contains": "schema",
    "minContains": "count",
    "maxContains": "count",
    "exclusiveMinimum": "number",
    "exclusiveMaximum": "number",
    "multipleOf": "divisor",
    "if": "schema",
    "then": "schema",
    "else": "schema",
    "dependentRequired": "names_map",
    "dependentSchemas": "schema_map",
}
SUPPORTED: Final = frozenset(KEYWORDS)
# Annotations: read and not checked, like any key starting with "x-". `$schema` only at the root, naming DIALECT.
IGNORED: Final = frozenset(
    {
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "$comment",
        "format",
        "$schema",
    }
)
DIALECT: Final = "https://json-schema.org/draft/2020-12/schema"
# Not read in a workflow's own schema: a regular expression can take exponential time.
OWN_REFUSED: Final = frozenset({"pattern", "uniqueItems"})
TYPES: Final = frozenset({"null", "boolean", "object", "array", "number", "integer", "string"})
# A finding's pointer repeats every name above it, so without limits the findings could be far larger than the schema:
# one on how many are kept, one on the characters of their pointers.
MAX_UNREAD: Final = 100
MAX_UNREAD_TEXT: Final = 65_536


@dataclass(frozen=True)
class Unread:
    pointer: str  # JSON pointer of the subschema holding the keyword
    keyword: str  # "" where the whole schema is neither an object nor a boolean
    why: Literal["unsupported", "malformed"]


# Where a subschema is: the place above it and the steps down from there. Written out as a pointer only for a finding.
_Place = tuple["_Place | None", tuple[str, ...]]


def _pointer(place: _Place | None) -> str:
    steps: list[str] = []
    while place is not None:
        place, below = place
        steps += reversed(below)
    return "".join("/" + step.replace("~", "~0").replace("/", "~1") for step in reversed(steps))


def _is_schema(value: Any) -> bool:
    return isinstance(value, Mapping | bool)


def _is_names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def _is_number(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int) and not isinstance(value, bool)


def _compiles(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        re.compile(value)
    # also: flags that contradict each other, too large a repeat, too deep a group
    except (re.error, ValueError, OverflowError, RecursionError):
        return False
    return True


def _held(form: Form, value: Any) -> list[tuple[tuple[str, ...], Any]] | None:
    """What stands where a schema stands in the value of a keyword of `form`, each with the steps to it from the
    keyword's holder, less the keyword itself. None: the value isn't the object or list the form asks for."""
    if form == "schema":
        return [((), value)]
    if form == "schema_map":
        return [((name,), sub) for name, sub in value.items()] if isinstance(value, Mapping) else None
    if not isinstance(value, list) or (form == "schemas" and not value):
        return None
    return [((str(index),), sub) for index, sub in enumerate(value)]


def _fits(form: Form, value: Any) -> bool:
    """Whether `value` has the form, for a form that holds no schema."""
    match form:
        case "type":
            names = value if isinstance(value, list) else [value]
            known = all(isinstance(name, str) and name in TYPES for name in names)
            return bool(names) and known and len(set(names)) == len(names)
        case "names":
            return _is_names(value)
        case "names_map":
            return isinstance(value, Mapping) and all(_is_names(names) for names in value.values())
        case "list":
            return isinstance(value, list)
        case "count":
            return _is_number(value) and value >= 0 and (isinstance(value, int) or value.is_integer())
        case "number":
            return _is_number(value)
        case "divisor":
            return _is_number(value) and value > 0
        case "pattern":
            return _compiles(value)
        case "boolean":
            return isinstance(value, bool)
        case "text":
            return isinstance(value, str)
        case _:  # "any"
            return True


def unread(schema: Any, *, own: bool = False) -> list[Unread]:
    """Why `schema` is not one the check reads: each keyword outside the supported and ignored sets (with `own`, also
    `pattern` and `uniqueItems`), and each supported keyword whose value has the wrong form. Empty: it is read.
    At most MAX_UNREAD findings, their pointers MAX_UNREAD_TEXT characters in all; a first pointer longer than that is
    cut, ending in "…". Linear, iterative, takes any JSON, builds no text from the schema's values."""
    if not _is_schema(schema):
        return [Unread("", "", "malformed")]
    found: list[Unread] = []
    text = 0  # the characters of the pointers kept
    pending: list[tuple[Any, _Place | None]] = [(schema, None)]
    while pending:
        node, place = pending.pop()
        if isinstance(node, bool):
            continue
        below: list[tuple[Any, _Place | None]] = []
        for key, value in node.items():
            why: Literal["unsupported", "malformed"] | None = None
            form = KEYWORDS.get(key)
            if own and key in OWN_REFUSED:
                why = "unsupported"
            elif key == "$schema":
                why = None if place is None and value == DIALECT else "unsupported"
            elif form is None:
                why = None if key in IGNORED or key.startswith("x-") else "unsupported"
            elif form in ("schema", "schemas", "schema_list", "schema_map"):
                held = _held(form, value)
                if held is None or not all(_is_schema(sub) for _, sub in held):
                    why = "malformed"
                below += [(sub, (place, (key, *steps))) for steps, sub in held or () if _is_schema(sub)]
            elif not _fits(form, value):
                why = "malformed"
            if why is not None:
                pointer = _pointer(place)
                if found and text + len(pointer) > MAX_UNREAD_TEXT:
                    return found
                if len(pointer) > MAX_UNREAD_TEXT:
                    pointer = pointer[: MAX_UNREAD_TEXT - 1] + "…"
                found.append(Unread(pointer, key, why))
                text += len(pointer)
                if len(found) == MAX_UNREAD or text >= MAX_UNREAD_TEXT:
                    return found
        pending += reversed(below)  # in the order written
    return found


# ---- checking a value ----

MAX_ERRORS: Final = 100  # the problems one check tells, unless its caller says otherwise
MAX_DEPTH: Final = 256  # schemas applied one inside another, and the levels of a value that is compared
MAX_KEPT: Final = 1_000  # the problems of failed branches one check keeps, where they are asked for


class TooCostly(Exception):
    """A check stopped: out of steps, too deep, or too much kept. What it hadn't come to isn't checked."""


class NotRead(ValueError):
    """The check came to something in the schema that it doesn't read: `unread` or `ref_problems` names it."""


class Budget:
    """The steps left to one or more checks."""

    __slots__ = ("left",)

    def __init__(self, steps: int) -> None:
        self.left = steps

    def spend(self, steps: int = 1) -> None:
        if steps > self.left:
            self.left = 0
            raise TooCostly
        self.left -= steps


@dataclass(frozen=True, slots=True)
class Problem:
    """A place in a value and the rule it breaks there. It refers to the value and the schema, and copies neither.
    `required` and `dependentRequired` are told once for a place, however many names are missing."""

    path: tuple[str | int, ...]
    keyword: str  # "" where the schema is `false`
    rule: Any  # the keyword's own value in the schema; False where the schema is `false`
    instance: Any  # the value at the place; the name where `in_names`; what a `false` schema refused, at its holder's
    schema: Mapping[str, Any] | bool  # the schema holding the keyword
    in_names: bool = False  # found while checking a property's name (`propertyNames`), at the object holding it
    matched: int = 0  # `oneOf`: how many branches fit, 0 or 2 (the check stops at the second)
    branches: tuple[tuple["Problem", ...], ...] = ()  # each failed branch's problems, where they were asked for


def values_in(value: Any) -> int:
    """How many objects, lists, texts, numbers, booleans and nulls `value` holds, itself included."""
    count = 0
    pending = [value]
    while pending:
        node = pending.pop()
        count += 1
        if isinstance(node, dict):
            pending += node.values()
        elif isinstance(node, list):
            pending += node
    return count


INPUT_STEPS: Final = 100_000
# Measured (the table in test_schema_check_cost.py): every ordinary input spends at most half of what it is given.
STEPS_PER_VALUE: Final = 80
MAX_INPUT_STEPS: Final = 11_000_000


def input_budget(value: Any) -> Budget:
    """The steps to check a run's input with: they grow with the input, up to a cap."""
    return Budget(min(MAX_INPUT_STEPS, INPUT_STEPS + STEPS_PER_VALUE * values_in(value)))


_OBJECT: Final = (dict, Mapping)
# Where the check is in the value: the place above and the step down from it. Written out only for a problem.
_At = tuple["_At | None", str | int]


def _below(at: _At | None, step: str | int, schema: Any) -> _At | None:
    """Where the value under `step` is told. The JSON Schema library tells the `false` schema of a property or an item
    at the object or list holding it, so that is where it is told here too."""
    return at if schema is False else (at, step)


class _Malformed(Exception):
    """The value of the keyword being applied doesn't have its form."""


class _Enough(Exception):
    """As many problems are told as were asked for."""


@dataclass(frozen=True, slots=True)
class _Told:
    """Where problems go. A check that only asks whether a value fits has none."""

    problems: list[Problem]
    in_names: bool = False


_OUTSIDE: Final[Mapping[Form, tuple[type, ...]]] = {
    "schema": (bool, *_OBJECT),
    "schemas": (list,),
    "schema_list": (list,),
    "schema_map": _OBJECT,
    "names": (list,),
    "names_map": _OBJECT,
    "pattern": (str,),
}


def _outlined(form: Form, rule: Any) -> bool:
    """Whether a keyword's value has its form from the outside, at a fixed cost. What it holds is judged as the check
    comes to it."""
    if form == "type":
        if isinstance(rule, str):
            return rule in TYPES
        return isinstance(rule, list) and len(rule) <= len(TYPES) and _fits(form, rule)
    outside = _OUTSIDE.get(form)
    if outside is None:
        return _fits(form, rule)
    return isinstance(rule, outside) and (form != "schemas" or bool(rule))


def _unread(keyword: str) -> NotRead:
    return NotRead(f"The check doesn't read this schema's `{keyword}`.")


def _beside(schema: Mapping[str, Any], keyword: str, default: Any) -> Any:
    """The value of a keyword that another one reads."""
    if keyword not in schema:
        return default
    if not _outlined(KEYWORDS[keyword], schema[keyword]):
        raise _unread(keyword)
    return schema[keyword]


def _weight(value: Any) -> int:
    """The steps, past the one each value costs, to read a long text or number whole."""
    if isinstance(value, str):
        return len(value) // 64
    if isinstance(value, int):
        return value.bit_length() // 64
    if isinstance(value, float):  # as the whole number it is keyed as; one under 2**63, or not whole, weighs nothing
        return max(0, math.frexp(value)[1]) // 64
    return 0


def _is_a(value: Any, name: str) -> bool:
    match name:
        case "string":
            return isinstance(value, str)
        case "object":
            return isinstance(value, dict)
        case "array":
            return isinstance(value, list)
        case "boolean":
            return isinstance(value, bool)
        case "null":
            return value is None
        case "integer":
            whole = isinstance(value, int) and not isinstance(value, bool)
            return whole or (isinstance(value, float) and value.is_integer())
        case _:  # "number"
            return isinstance(value, int | float) and not isinstance(value, bool)


def _same(one: Any, other: Any) -> bool:
    """JSON Schema's equality of two values, one of them at least neither object nor list: 1 is 1.0, true is not 1."""
    if isinstance(one, bool) or isinstance(other, bool):
        return one is other
    return bool(one == other)


def _multiple(value: int | float, of: int | float, spend: Callable[[int], None]) -> bool:
    """As the JSON Schema library answers, whose division is a float's where `of` is one: 0.5 is a multiple of 0.1.
    Where that division is past a float's range, the exact answer, paid for by the size of the numbers it takes."""
    if isinstance(value, float) and not math.isfinite(value):
        return False
    try:
        if isinstance(of, int):
            return value % of == 0
        quotient = value / of
        if math.isfinite(quotient):
            return quotient.is_integer()
    except OverflowError:
        pass
    above, below = value.as_integer_ratio()
    of_above, of_below = of.as_integer_ratio()
    spend(sum(n.bit_length() for n in (above, below, of_above, of_below)) // 64)
    return (above * of_below) % (below * of_above) == 0


def _leaf(value: Any) -> Any:
    """The key of a value that is neither an object nor a list. A number's is text: Python's hash of a number can be
    chosen, so numbers could be made to collide in a set, and a text's can't. The pair keeps it apart from texts, and
    from true and false."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            return ("number", value.hex())
        value = int(value)
    return ("number", hex(value))


def _shape(value: Any) -> Any:
    """What equal values have in common that is known without reading them: their kind, and the length of a text, a
    list or an object."""
    if isinstance(value, str | list | dict):
        return ("text" if isinstance(value, str) else "list" if isinstance(value, list) else "object", len(value))
    if value is None or isinstance(value, bool):
        return value
    return "number"


# The keys of an empty list and an empty object, which every one of them shares.
_EMPTY_LIST: Final = ("list",)
_EMPTY_OBJECT: Final = ("object", frozenset[Any]())


class _Check:
    """One check of a value. Each `_Rule` below is given the keyword's value, the value checked, the schema holding
    the keyword, the place, how many schemas are applied one inside another there, and where to tell problems; it
    answers whether the value fits. With nowhere to tell them (None), a schema stops at its first problem.

    Each schema applied takes two calls of the stack, so MAX_DEPTH of them fit Python's limit."""

    def __init__(self, schema: Any, budget: Budget, limit: int, branches: bool) -> None:
        self.root = schema
        self.defs = _beside(schema, "$defs", {}) if isinstance(schema, _OBJECT) else {}
        self.spend = budget.spend
        self.limit = limit
        self.branches = branches
        self.found: list[Problem] = []
        self.kept = 0  # problems of failed branches
        self.enums: dict[int, tuple[set[Any], set[Any]]] = {}  # the shapes and the keys of each `enum`'s entries

    def apply(self, schema: Any, value: Any, at: _At | None, depth: int, told: _Told | None) -> bool:
        self.spend()
        if depth > MAX_DEPTH:
            raise TooCostly
        if schema is True:
            return True
        if schema is False:
            return self.tell(told, at, "", False, value, schema)
        if not isinstance(schema, _OBJECT):
            raise _Malformed
        fits = True
        for keyword, rule in schema.items():
            self.spend()
            form = KEYWORDS.get(keyword)
            if form is None:
                known = keyword in IGNORED or keyword.startswith("x-")
                if not known or (keyword == "$schema" and (schema is not self.root or rule != DIALECT)):
                    raise _unread(keyword)
                continue
            if not _outlined(form, rule):
                raise _unread(keyword)
            check = _RULES.get(keyword)
            if check is None:  # read by the keyword it goes with
                continue
            try:
                held = check(self, rule, value, schema, at, depth, told)
            except _Malformed:
                raise _unread(keyword) from None
            if not held:
                if told is None:
                    return False
                fits = False
        return fits

    def tell(
        self,
        told: _Told | None,
        at: _At | None,
        keyword: str,
        rule: Any,
        value: Any,
        schema: Any,
        matched: int = 0,
        branches: tuple[tuple[Problem, ...], ...] = (),
    ) -> bool:
        """Tells a problem if they are asked for. Always False: the value doesn't fit."""
        if told is None:
            return False
        path: list[str | int] = []
        while at is not None:
            at, step = at
            path.append(step)
        self.spend(1 + len(path) // 8)
        told.problems.append(
            Problem(tuple(reversed(path)), keyword, rule, value, schema, told.in_names, matched, branches)
        )
        if told.problems is not self.found:
            self.kept += 1
            if self.kept > MAX_KEPT:
                raise TooCostly
        elif len(self.found) >= self.limit:
            raise _Enough
        return False

    def look_up(self, name: Any) -> None:
        """The cost of looking for a name in an object."""
        if not isinstance(name, str):
            raise _Malformed
        self.spend(1 + len(name) // 64)

    def key(self, value: Any) -> Any:
        """What `value` and the values equal to it have in common, and no other: 1 as 1.0, true apart from 1, an
        object's names in any order. A step for each value, two for an object or a list, and one for
        each 64 characters. Iterative."""
        self.spend(1 + _weight(value))
        if not isinstance(value, dict | list):
            return _leaf(value)
        done: list[Any] = []  # the keys of the values read, those of an object's or a list's together at the end
        todo: list[tuple[Any, int]] = [(value, 1)]  # paid for, with its level; 0 once what it holds is done
        while todo:
            node, level = todo.pop()
            if not isinstance(node, dict | list):
                self.spend(_weight(node))
                done.append(_leaf(node))
            elif level > MAX_DEPTH:
                raise TooCostly
            elif not node:
                self.spend()
                done.append(_EMPTY_LIST if isinstance(node, list) else _EMPTY_OBJECT)
            elif level:
                self.spend(1 + len(node))  # its own key, and what it holds before that is put on the list
                todo.append((node, 0))
                if isinstance(node, dict):
                    for name in node:
                        self.spend(_weight(name))
                todo += [(inner, level + 1) for inner in (node if isinstance(node, list) else node.values())]
            else:
                start = len(done) - len(node)
                inner_keys = done[start:]
                inner_keys.reverse()  # they were read last first
                del done[start:]
                # The text at the head makes every hash depend on a text's, which can't be chosen.
                done.append(
                    ("list", *inner_keys)
                    if isinstance(node, list)
                    else ("object", frozenset(zip(node, inner_keys, strict=True)))
                )
        return done[0]

    def equal(self, value: Any, other: Any) -> bool:
        """Whether two values are the same one. What they hold is read only where their kinds and lengths agree."""
        if isinstance(value, dict | list) and isinstance(other, dict | list):
            alike = isinstance(value, dict) == isinstance(other, dict) and len(value) == len(other)
            return alike and self.key(value) == self.key(other)
        if _weight(value) == _weight(other):
            self.spend(_weight(value))
        return _same(value, other)

    def among(self, value: Any, entries: list[Any]) -> bool:
        """Whether `value` equals one of an `enum`'s entries. Their keys are made once in a check, at the first value
        compared, so a long `enum` costs its length once and each value what its own key costs, or nothing where no
        entry has its shape. An `enum` is known by the list itself: the schema holds it as long as the check lasts."""
        known = self.enums.get(id(entries))
        if known is None:
            keys = {self.key(entry) for entry in entries}
            known = self.enums[id(entries)] = ({_shape(entry) for entry in entries}, keys)
        shapes, keys = known
        return _shape(value) in shapes and self.key(value) in keys


_Rule = Callable[[_Check, Any, Any, Mapping[str, Any], _At | None, int, _Told | None], bool]


def _type(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if isinstance(rule, str):
        return _is_a(value, rule) or c.tell(told, at, "type", rule, value, schema)
    for name in rule:
        c.spend()
        if _is_a(value, name):
            return True
    return c.tell(told, at, "type", rule, value, schema)


def _enum(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    return c.among(value, rule) or c.tell(told, at, "enum", rule, value, schema)


def _const(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    return c.equal(value, rule) or c.tell(told, at, "const", rule, value, schema)


def _size(keyword: str, kind: type, breaks: Callable[[int, Any], bool]) -> _Rule:
    """A limit on how many characters, items or properties a value of `kind` has."""

    def check(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
        if isinstance(value, kind) and breaks(len(value), rule):  # type: ignore[arg-type]  # str, list or dict
            return c.tell(told, at, keyword, rule, value, schema)
        return True

    return check


def _bound(keyword: str, breaks: Callable[[Any, Any], bool]) -> _Rule:
    """A limit on a number."""

    def check(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
        if not _is_a(value, "number"):
            return True
        c.spend(_weight(value))
        return not breaks(value, rule) or c.tell(told, at, keyword, rule, value, schema)

    return check


def _multiple_of(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not _is_a(value, "number"):
        return True
    c.spend(_weight(value) + _weight(rule))
    return _multiple(value, rule, c.spend) or c.tell(told, at, "multipleOf", rule, value, schema)


def _pattern(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, str):
        return True
    c.spend(len(value) // 64 + 1)
    try:
        found = re.search(rule, value)
    except (re.error, ValueError, OverflowError):
        raise _Malformed from None
    return found is not None or c.tell(told, at, "pattern", rule, value, schema)


def _properties(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, dict):
        return True
    fits = True
    fewer, more = (value, rule) if len(value) < len(rule) else (rule, value)
    for name in fewer:
        c.look_up(name)
        if name in more and not c.apply(rule[name], value[name], _below(at, name, rule[name]), depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _additional_properties(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if rule is True or not isinstance(value, dict):
        return True
    declared = _beside(schema, "properties", {})
    fits = True
    for name in value:
        c.look_up(name)
        if name in declared:
            continue
        if rule is False:
            return c.tell(told, at, "additionalProperties", rule, value, schema)
        if not c.apply(rule, value[name], (at, name), depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _property_names(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, dict):
        return True
    names = None if told is None else _Told(told.problems, in_names=True)
    fits = True
    for name in value:
        if not c.apply(rule, name, at, depth + 1, names):
            if told is None:
                return False
            fits = False
    return fits


def _required(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if isinstance(value, dict):
        for name in rule:
            c.look_up(name)
            if name not in value:
                return c.tell(told, at, "required", rule, value, schema)
    return True


def _dependent_required(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, dict):
        return True
    for name, needed in rule.items():
        c.look_up(name)
        if not isinstance(needed, list):
            raise _Malformed
        if name not in value:
            continue
        for other in needed:
            c.look_up(other)
            if other not in value:
                return c.tell(told, at, "dependentRequired", rule, value, schema)
    return True


def _dependent_schemas(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, dict):
        return True
    fits = True
    for name, inner in rule.items():
        c.look_up(name)
        if name in value and not c.apply(inner, value, at, depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _prefix_items(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not isinstance(value, list):
        return True
    fits = True
    for index, (inner, item) in enumerate(zip(rule, value, strict=False)):
        if not c.apply(inner, item, _below(at, index, inner), depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _items(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if rule is True or not isinstance(value, list):
        return True
    start = len(_beside(schema, "prefixItems", ()))
    if rule is False:
        return len(value) <= start or c.tell(told, at, "items", rule, value, schema)
    fits = True
    for index in range(start, len(value)):
        if not c.apply(rule, value[index], (at, index), depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _contains(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    least, most = _beside(schema, "minContains", 1), _beside(schema, "maxContains", None)
    if not isinstance(value, list):
        return True
    count = 0
    for item in value:
        if most is None and count >= least:
            return True
        count += c.apply(rule, item, at, depth + 1, None)
        if most is not None and count > most:
            return c.tell(told, at, "maxContains", most, value, schema)
    if count >= least:
        return True
    if count:
        return c.tell(told, at, "minContains", least, value, schema)
    return c.tell(told, at, "contains", rule, value, schema)


def _unique_items(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    if not rule or not isinstance(value, list):
        return True
    seen: set[Any] = set()
    for item in value:
        key = c.key(item)
        if key in seen:
            return c.tell(told, at, "uniqueItems", rule, value, schema)
        seen.add(key)
    return True


def _all_of(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    fits = True
    for branch in rule:
        if not c.apply(branch, value, at, depth + 1, told):
            if told is None:
                return False
            fits = False
    return fits


def _choice(keyword: str, only_one: bool) -> _Rule:
    """`anyOf`, and `oneOf` with `only_one`."""

    def check(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
        before, matched = c.kept, 0
        failed: list[tuple[Problem, ...]] | None = [] if c.branches and told is not None else None
        for branch in rule:
            into = None if failed is None else _Told([], told.in_names)
            if c.apply(branch, value, at, depth + 1, into):
                if not only_one:
                    c.kept = before
                    return True
                matched += 1
                failed, c.kept = None, before  # why the others failed no longer matters
                if matched == 2:
                    break
            elif failed is not None and into is not None:
                failed.append(tuple(into.problems))
        return matched == 1 or c.tell(told, at, keyword, rule, value, schema, matched, tuple(failed or ()))

    return check


def _not(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    return not c.apply(rule, value, at, depth + 1, None) or c.tell(told, at, "not", rule, value, schema)


def _if(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    then, otherwise = _beside(schema, "then", True), _beside(schema, "else", True)
    if then is True and otherwise is True:
        return True
    chosen = then if c.apply(rule, value, at, depth + 1, None) else otherwise
    return c.apply(chosen, value, at, depth + 1, told)


def _ref(c: _Check, rule: Any, value: Any, schema: Any, at: Any, depth: int, told: Any) -> bool:
    c.spend(len(rule) // 64)
    name = rule.removeprefix(PREFIX)
    if name == rule or name not in c.defs or not DEF_NAME.fullmatch(name):
        raise _Malformed
    return c.apply(c.defs[name], value, at, depth + 1, told)


# `then`, `else`, `minContains`, `maxContains` and `$defs` aren't here: another keyword reads them.
_RULES: Final[Mapping[str, _Rule]] = {
    "type": _type,
    "enum": _enum,
    "const": _const,
    "properties": _properties,
    "required": _required,
    "additionalProperties": _additional_properties,
    "propertyNames": _property_names,
    "items": _items,
    "minItems": _size("minItems", list, operator.lt),
    "maxItems": _size("maxItems", list, operator.gt),
    "uniqueItems": _unique_items,
    "minLength": _size("minLength", str, operator.lt),
    "maxLength": _size("maxLength", str, operator.gt),
    "pattern": _pattern,
    "minimum": _bound("minimum", operator.lt),
    "maximum": _bound("maximum", operator.gt),
    "minProperties": _size("minProperties", dict, operator.lt),
    "maxProperties": _size("maxProperties", dict, operator.gt),
    "allOf": _all_of,
    "anyOf": _choice("anyOf", only_one=False),
    "oneOf": _choice("oneOf", only_one=True),
    "not": _not,
    "$ref": _ref,
    "prefixItems": _prefix_items,
    "contains": _contains,
    "exclusiveMinimum": _bound("exclusiveMinimum", operator.le),
    "exclusiveMaximum": _bound("exclusiveMaximum", operator.ge),
    "multipleOf": _multiple_of,
    "if": _if,
    "dependentRequired": _dependent_required,
    "dependentSchemas": _dependent_schemas,
}


def _run(check: _Check, schema: Any, value: Any, told: _Told | None) -> bool:
    try:
        return check.apply(schema, value, None, 1, told)
    except _Malformed:
        raise NotRead("The check reads only an object or a boolean as a schema.") from None
    except RecursionError:  # the caller's own stack was nearly full
        raise TooCostly from None


def errors(
    schema: Mapping[str, Any] | bool,
    value: Any,
    budget: Budget,
    *,
    limit: int = MAX_ERRORS,
    branches: bool = False,
) -> Iterator[Problem]:
    """The problems of `value` against `schema`, at most `limit` (1 or more). Those of one place are in the order its
    schema is written; its properties are in the schema's order or in the value's, whichever has fewer. `branches`: a
    failed `anyOf` or `oneOf` holds each branch's problems, at most MAX_KEPT in one check.

    Raises TooCostly when it can't finish, after the problems it found: one of them is enough to say the value doesn't
    fit, and none says nothing. The check is done when the first problem is asked for.

    `schema` is one `unread` finds nothing in, whose references `ref_problems` finds nothing in. Raises NotRead,
    naming the keyword, on coming to anything else."""
    if limit < 1:
        raise ValueError("A check tells at least one problem.")
    check = _Check(schema, budget, limit, branches)
    stopped = False
    try:
        _run(check, schema, value, _Told(check.found))
    except _Enough:
        pass
    except TooCostly:
        stopped = True
    yield from check.found
    if stopped:
        raise TooCostly


def fits(schema: Mapping[str, Any] | bool, value: Any, budget: Budget) -> bool:
    """Whether `value` has no problem against `schema`. Raises as `errors` does; TooCostly means it isn't known."""
    return _run(_Check(schema, budget, 1, branches=False), schema, value, None)
