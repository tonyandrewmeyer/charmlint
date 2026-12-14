"""A small JSON Schema (draft 2020-12) validator for the vendored Charmcraft schemas.

charmlint's only runtime dependency is PyYAML, so rather than depend on a
JSON Schema library this implements the keywords Charmcraft's schemas use,
and refuses a schema that uses any other. A keyword it doesn't know would
otherwise be silently skipped, and a future Charmcraft schema would be
checked less thoroughly than it says, with nothing to show for it.

It validates a :class:`~charmlint._models.Yaml` tree rather than plain data,
so every violation carries the file and line of the value it is about.

The schemas come from pydantic models, and Charmcraft validates with them in
pydantic's lax mode, under craft-application's model configuration. A
validator that applied JSON Schema's types strictly would call ``default: 1``
invalid for a ``string`` option that Charmcraft packs without complaint, so
:class:`Validator` can apply those coercions instead (``lax=True``). A
schema that charmlint extends itself can turn them off again for one value
with ``x-charmlint-strict``, as pydantic's ``strict=True`` does, and can ask
for an ``http-url`` format, as pydantic's ``HttpUrl`` does. It also
reads the ``discriminator`` that pydantic writes next to a tagged ``oneOf``,
and chooses the branch from it the way pydantic does, so a violation comes
from the one branch the value was meant to match rather than from all of
them.
"""

import dataclasses
import functools
import importlib.resources
import json
import re
import urllib.parse
from collections.abc import Iterator
from typing import Any

from . import _models as models

# charmlint's own keyword, for a schema that charmlint adds to: a value of
# this schema gets none of lax mode's coercions, as a pydantic field with
# ``strict=True`` gets none. It never appears in a schema pydantic generates.
STRICT = "x-charmlint-strict"

# Keywords that only describe a schema, and never make a value invalid.
_ANNOTATIONS = frozenset({"title", "description", "default", "examples", "deprecated", "$comment"})

# Keywords whose value is a schema, a list of schemas, or a mapping of names
# to schemas. The rest of the implemented keywords take plain data.
_SCHEMA_KEYWORDS = frozenset({"additionalProperties", "items", "not", "propertyNames"})
_SCHEMA_LIST_KEYWORDS = frozenset({"anyOf", "oneOf", "allOf"})
_SCHEMA_MAP_KEYWORDS = frozenset({"properties", "patternProperties", "$defs"})
_DATA_KEYWORDS = frozenset({
    STRICT,
    "type",
    "required",
    "enum",
    "const",
    "$ref",
    "pattern",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "format",
    "discriminator",
})
IMPLEMENTED = _SCHEMA_KEYWORDS | _SCHEMA_LIST_KEYWORDS | _SCHEMA_MAP_KEYWORDS | _DATA_KEYWORDS

# The values of ``format`` that are checked. Draft 2020-12 makes ``format`` an
# annotation by default, but pydantic writes ``uri`` for a URL type that it
# does check, so this checks it too, and refuses a format it can't check.
# ``http-url`` is charmlint's own, for a URL that must be ``http`` or
# ``https``, as pydantic's ``HttpUrl`` and ``AnyHttpUrl`` must.
_FORMATS = frozenset({"uri", "http-url"})

_TYPE_NAMES = {
    "string": "a string",
    "integer": "an integer",
    "number": "a number",
    "boolean": "a boolean",
    "null": "null",
    "object": "a mapping",
    "array": "a list",
}

# The strings pydantic's lax mode reads as a boolean.
_TRUE_STRINGS = frozenset({"1", "on", "t", "true", "y", "yes"})
_FALSE_STRINGS = frozenset({"0", "off", "f", "false", "n", "no"})

# A URL scheme, as RFC 3986 defines it.
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
# Schemes the WHATWG URL standard (which pydantic's URL parser follows)
# treats as special: a URL with one of these needs a host.
_SPECIAL_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})


class UnsupportedSchemaError(ValueError):
    """Raised for a schema that uses something this validator doesn't implement."""


@dataclasses.dataclass(frozen=True)
class Violation:
    """One way a value fails its schema.

    ``path`` is the chain of mapping keys and list indices from the root to
    the value, and ``node`` the value itself, which gives the file and line.
    For a key that ``additionalProperties: false`` forbids, ``node`` is that
    key's value (so the line is the key's), ``key`` is the key, and ``known``
    holds the keys the mapping does accept.
    """

    keyword: str
    message: str
    path: tuple[Any, ...]
    node: models.Yaml
    key: Any = None
    known: tuple[str, ...] = ()

    @property
    def location(self) -> str:
        """The path written the way a reader would: ``links.source[0]``."""
        return format_path(self.path)


class Validator:
    """Validate :class:`~charmlint._models.Yaml` trees against one JSON schema.

    The whole schema is checked when the validator is made, so a schema with
    an unimplemented keyword, a ``$ref`` that doesn't resolve, or a
    ``format`` that isn't checked is refused before anything is validated.
    """

    def __init__(self, schema: dict[str, Any], *, lax: bool = False):
        self.schema = schema
        self.lax = lax
        _check_schema(schema, schema, "#")

    def validate(self, node: models.Yaml, pointer: str = "#") -> list[Violation]:
        """Return every violation of the (sub)schema at *pointer* by *node*."""
        return list(self._validate(node, _resolve(self.schema, pointer), ()))

    def _validate(
        self, node: models.Yaml, schema: dict[str, Any] | bool, path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        if schema is True:
            return
        if schema is False:
            yield Violation("false", "is not allowed here", path, node)
            return
        if "$ref" in schema:
            yield from self._validate(node, _resolve(self.schema, schema["$ref"]), path)
        lax = self.lax and not schema.get(STRICT, False)
        if "type" in schema and not self._is_type(node.value, schema["type"], lax=lax):
            yield Violation("type", f"should be {_describe_types(schema['type'])}", path, node)
            # Every other keyword is about a value of the right type, and
            # would only repeat the same problem.
            return
        if "const" in schema and not _json_equal(node.value, schema["const"]):
            yield Violation("const", f"should be {_quote(schema['const'])}", path, node)
        if "enum" in schema and not any(_json_equal(node.value, v) for v in schema["enum"]):
            choices = ", ".join(_quote(v) for v in schema["enum"])
            yield Violation("enum", f"should be one of {choices}", path, node)
        if "not" in schema and not any(self._validate(node, schema["not"], path)):
            yield Violation("not", "is not allowed", path, node)
        yield from self._validate_combinators(node, schema, path)
        text = self._as_string(node.value, lax=lax)
        if text is not None:
            yield from self._validate_string(node, text, schema, path)
        if isinstance(node.value, list):
            yield from self._validate_array(node, schema, path)
        if isinstance(node.value, dict):
            yield from self._validate_object(node, schema, path)

    def _validate_combinators(
        self, node: models.Yaml, schema: dict[str, Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        for branch in schema.get("allOf", ()):
            yield from self._validate(node, branch, path)
        if "anyOf" in schema:
            yield from self._validate_any_of(node, schema["anyOf"], path)
        if "oneOf" in schema:
            discriminator = schema.get("discriminator")
            if discriminator is not None:
                yield from self._validate_discriminated(node, discriminator, path)
            else:
                yield from self._validate_one_of(node, schema["oneOf"], path)

    def _validate_any_of(
        self, node: models.Yaml, branches: list[Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        results = [list(self._validate(node, branch, path)) for branch in branches]
        if any(not violations for violations in results):
            return
        yield from self._closest_branch(node, branches, results, path)

    def _validate_one_of(
        self, node: models.Yaml, branches: list[Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        results = [list(self._validate(node, branch, path)) for branch in branches]
        matches = sum(not violations for violations in results)
        if matches == 1:
            return
        if matches > 1:
            yield Violation("oneOf", "matches more than one of the allowed forms", path, node)
            return
        yield from self._closest_branch(node, branches, results, path)

    def _closest_branch(
        self,
        node: models.Yaml,
        branches: list[Any],
        results: list[list[Violation]],
        path: tuple[Any, ...],
    ) -> Iterator[Violation]:
        """Report why no branch matched.

        Most unions are a value or ``null``, or a string or a list of
        strings, and only one branch is of the value's type. That branch's
        violations say what's wrong (a typo inside ``links``, say) far better
        than "matches none of", so they are reported when there's exactly
        one such branch.
        """
        candidates = [
            violations
            for branch, violations in zip(branches, results, strict=True)
            if self._type_matches(node.value, branch)
        ]
        if len(candidates) == 1:
            yield from candidates[0]
            return
        # Several branches of the value's type, such as a mapping that could
        # be either of two models: the one it comes closest to matching is
        # the one it was meant to be, if there is a clear one.
        if candidates:
            fewest = min(len(violations) for violations in candidates)
            closest = [v for v in candidates if len(v) == fewest]
            if len(closest) == 1:
                yield from closest[0]
                return
            yield Violation("anyOf", "doesn't match any of the allowed forms", path, node)
            return
        types = [t for branch in branches for t in self._branch_types(branch)]
        if types and all(isinstance(t, str) for t in types):
            message = f"should be {_describe_types(list(dict.fromkeys(types)))}"
            yield Violation("type", message, path, node)
            return
        yield Violation("anyOf", "doesn't match any of the allowed forms", path, node)

    def _validate_discriminated(
        self, node: models.Yaml, discriminator: dict[str, Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        """Validate against the branch pydantic's tagged union would choose."""
        if not isinstance(node.value, dict):
            yield Violation("type", "should be a mapping", path, node)
            return
        name = discriminator["propertyName"]
        mapping = discriminator["mapping"]
        tag = node.get(name)
        if not tag.present:
            yield Violation("required", f"is missing '{name}'", path, node)
            return
        if not isinstance(tag.value, str) or tag.value not in mapping:
            choices = ", ".join(_quote(v) for v in mapping)
            yield Violation("discriminator", f"should be one of {choices}", (*path, name), tag)
            return
        yield from self._validate(node, _resolve(self.schema, mapping[tag.value]), path)

    def _validate_string(
        self, node: models.Yaml, text: str, schema: dict[str, Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        # JSON Schema counts code points, as Python's len() does.
        if "minLength" in schema and len(text) < schema["minLength"]:
            n = schema["minLength"]
            message = "should not be empty" if n == 1 else f"should be at least {n} characters"
            yield Violation("minLength", message, path, node)
        if "maxLength" in schema and len(text) > schema["maxLength"]:
            n = schema["maxLength"]
            message = f"should be at most {n} characters (it has {len(text)})"
            yield Violation("maxLength", message, path, node)
        if "pattern" in schema and not _pattern(schema["pattern"]).search(text):
            yield Violation(
                "pattern", f"should match the pattern '{schema['pattern']}'", path, node
            )
        if schema.get("format") == "uri" and not _is_uri(text):
            yield Violation(
                "format", "should be a URL with a scheme, such as https://", path, node
            )
        if schema.get("format") == "http-url" and not _is_uri(text, http_only=True):
            yield Violation("format", "should be an http:// or https:// URL", path, node)

    def _validate_array(
        self, node: models.Yaml, schema: dict[str, Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        elements = node.elements or []
        if "minItems" in schema and len(elements) < schema["minItems"]:
            n = schema["minItems"]
            message = "should not be empty" if n == 1 else f"should have at least {n} items"
            yield Violation("minItems", message, path, node)
        if "maxItems" in schema and len(elements) > schema["maxItems"]:
            n = schema["maxItems"]
            message = f"should have at most {n} item{'s' if n != 1 else ''}"
            yield Violation("maxItems", message, path, node)
        if schema.get("uniqueItems"):
            seen: set[str] = set()
            for index, element in enumerate(elements):
                key = _canonical(element.value)
                if key in seen:
                    yield Violation("uniqueItems", "is a duplicate", (*path, index), element)
                seen.add(key)
        if "items" in schema:
            for index, element in enumerate(elements):
                yield from self._validate(element, schema["items"], (*path, index))

    def _validate_object(
        self, node: models.Yaml, schema: dict[str, Any], path: tuple[Any, ...]
    ) -> Iterator[Violation]:
        children = node.children or {}
        for name in schema.get("required", ()):
            if name not in children:
                yield Violation("required", f"is missing '{name}'", path, node)
        if "minProperties" in schema and len(children) < schema["minProperties"]:
            n = schema["minProperties"]
            message = "should not be empty" if n == 1 else f"should have at least {n} entries"
            yield Violation("minProperties", message, path, node)
        if "maxProperties" in schema and len(children) > schema["maxProperties"]:
            n = schema["maxProperties"]
            yield Violation("maxProperties", f"should have at most {n} entries", path, node)
        properties = schema.get("properties", {})
        patterns = schema.get("patternProperties", {})
        additional = schema.get("additionalProperties", True)
        for key, child in children.items():
            child_path = (*path, key)
            if "propertyNames" in schema:
                key_node = models.Yaml(value=key, source=child.source, line=child.line)
                name_violations = list(
                    self._validate(key_node, schema["propertyNames"], child_path)
                )
                for violation in name_violations:
                    reason = "" if violation.keyword == "not" else f": it {violation.message}"
                    yield dataclasses.replace(
                        violation,
                        keyword="propertyNames",
                        message=f"is not an allowed name{reason}",
                        node=child,
                    )
                # What a key that isn't allowed holds doesn't matter.
                if name_violations:
                    continue
            matched = False
            if key in properties:
                matched = True
                yield from self._validate(child, properties[key], child_path)
            text = self._as_string(key, lax=self.lax)
            for pattern, subschema in patterns.items():
                if text is not None and _pattern(pattern).search(text):
                    matched = True
                    yield from self._validate(child, subschema, child_path)
            if matched:
                continue
            if additional is False:
                yield Violation(
                    "additionalProperties",
                    "is not a field Charmcraft accepts here",
                    child_path,
                    child,
                    key=key,
                    known=tuple(properties),
                )
            elif additional is not True:
                yield from self._validate(child, additional, child_path)

    def _is_type(self, value: Any, expected: str | list[str], *, lax: bool) -> bool:
        names = [expected] if isinstance(expected, str) else expected
        return any(_is_one_type(value, name, lax=lax) for name in names)

    def _as_string(self, value: Any, *, lax: bool) -> str | None:
        """The text string keywords check, or ``None`` if they don't apply.

        With ``coerce_numbers_to_str``, pydantic turns a number into a string
        before checking its pattern or length, so lax validation does too.
        """
        if isinstance(value, str):
            return value
        if lax and isinstance(value, int | float) and not isinstance(value, bool):
            return str(value)
        return None

    def _type_matches(self, value: Any, branch: Any) -> bool:
        types = self._branch_types(branch)
        lax = self.lax and not (isinstance(branch, dict) and branch.get(STRICT, False))
        return not types or any(self._is_type(value, t, lax=lax) for t in types)

    def _branch_types(self, branch: Any) -> list[Any]:
        if not isinstance(branch, dict):
            return []
        if "$ref" in branch and "type" not in branch:
            return self._branch_types(_resolve(self.schema, branch["$ref"]))
        return [branch["type"]] if "type" in branch else []


def _is_one_type(value: Any, name: str, *, lax: bool) -> bool:
    """Whether *value* is of JSON Schema type *name*, with lax coercions if *lax*."""
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    if name == "null":
        return value is None
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str) or (lax and is_number)
    if name == "boolean":
        return isinstance(value, bool) or (lax and _lax_bool(value))
    if name == "integer":
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        if isinstance(value, float):
            return value.is_integer()
        return lax and (isinstance(value, bool) or _parses(value, int))
    if name == "number":
        return is_number or (lax and (isinstance(value, bool) or _parses(value, float)))
    raise UnsupportedSchemaError(f"unknown type {name!r}")


def format_path(path: tuple[Any, ...]) -> str:
    """Write a violation's path the way a reader would: ``links.source[0]``."""
    text = ""
    for part in path:
        if isinstance(part, int) and not isinstance(part, bool):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text


@functools.cache
def vendored(name: str) -> dict[str, Any]:
    """Load a schema vendored in ``charmlint/_schemas``, such as ``charmcraft.json``."""
    resource = importlib.resources.files("charmlint") / "_schemas" / name
    return json.loads(resource.read_text())


def _check_schema(root: dict[str, Any], schema: Any, where: str) -> None:
    """Refuse *schema* if it uses anything this validator doesn't implement."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, dict):
        raise UnsupportedSchemaError(f"{where}: a schema must be an object or a boolean")
    for keyword, value in schema.items():
        here = f"{where}/{keyword}"
        if keyword in _ANNOTATIONS:
            continue
        if keyword not in IMPLEMENTED:
            raise UnsupportedSchemaError(f"{here}: the '{keyword}' keyword is not implemented")
        if keyword in _SCHEMA_KEYWORDS:
            _check_schema(root, value, here)
        elif keyword in _SCHEMA_LIST_KEYWORDS:
            for index, branch in enumerate(value):
                _check_schema(root, branch, f"{here}/{index}")
        elif keyword in _SCHEMA_MAP_KEYWORDS:
            for name, subschema in value.items():
                if keyword == "patternProperties":
                    _pattern(name)
                _check_schema(root, subschema, f"{here}/{name}")
        elif keyword == "$ref":
            _resolve(root, value)
        elif keyword == "pattern":
            _pattern(value)
        elif keyword == "format" and value not in _FORMATS:
            raise UnsupportedSchemaError(f"{here}: the '{value}' format is not implemented")
        elif keyword == "discriminator":
            if "oneOf" not in schema or set(value) != {"propertyName", "mapping"}:
                raise UnsupportedSchemaError(f"{here}: only a oneOf discriminator is implemented")
            for target in value["mapping"].values():
                _resolve(root, target)


def _resolve(root: dict[str, Any], pointer: str) -> Any:
    """Follow a same-document reference such as ``#/$defs/Links``."""
    if pointer != "#" and not pointer.startswith("#/"):
        raise UnsupportedSchemaError(f"only same-document references are implemented: {pointer}")
    target: Any = root
    for part in pointer[2:].split("/") if pointer != "#" else ():
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or part not in target:
            raise UnsupportedSchemaError(f"the reference {pointer} does not resolve")
        target = target[part]
    return target


@functools.cache
def _pattern(pattern: str) -> re.Pattern[str]:
    """Compile a JSON Schema pattern, which matches anywhere in the string.

    Patterns are ECMA-262 regular expressions. The ones Charmcraft's schemas
    use are in the subset that Python's ``re`` reads the same way.
    """
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise UnsupportedSchemaError(f"pattern {pattern!r} does not compile: {exc}") from exc


def _describe_types(expected: str | list[str]) -> str:
    names = [expected] if isinstance(expected, str) else expected
    described = [_TYPE_NAMES.get(name, name) for name in names]
    if len(described) == 1:
        return described[0]
    return ", ".join(described[:-1]) + f" or {described[-1]}"


def _json_equal(a: Any, b: Any) -> bool:
    """Equality as JSON sees it, where ``true`` is not ``1``."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return _canonical(a) == _canonical(b)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=repr)


def _quote(value: Any) -> str:
    return f"'{value}'" if isinstance(value, str) else json.dumps(value, default=repr)


def _lax_bool(value: Any) -> bool:
    """Whether pydantic's lax mode reads *value* as a boolean."""
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS | _FALSE_STRINGS
    if isinstance(value, int | float):
        return value in {0, 1}
    return False


def _parses(value: Any, kind: type) -> bool:
    """Whether *value* is a string that pydantic's lax mode reads as *kind*."""
    if not isinstance(value, str):
        return False
    try:
        kind(value.strip())
    except ValueError:
        return False
    return True


def _is_uri(text: str, *, http_only: bool = False) -> bool:
    """Whether *text* is a URL that pydantic's ``AnyUrl`` (or ``HttpUrl``) would accept.

    An approximation: it needs a scheme (``http`` or ``https``, if
    *http_only*), and a URL with a scheme such as ``https`` needs a host
    without spaces in it. Surrounding whitespace is ignored, as the URL
    parser ignores it.
    """
    text = text.strip()
    if not _SCHEME.match(text):
        return False
    parts = urllib.parse.urlsplit(text)
    if http_only and parts.scheme.lower() not in {"http", "https"}:
        return False
    if parts.scheme.lower() in _SPECIAL_SCHEMES:
        host = parts.netloc.rpartition("@")[2]
        return bool(host) and not any(c.isspace() for c in host)
    return True
