"""Tests for the built-in JSON Schema validator."""

import json

import pytest

from charmlint import _schema, _yaml


def _node(text: str):
    node = _yaml.loads(f"value: {text}\n", "test.yaml")
    assert node is not None
    return node["value"]


def _messages(schema: dict, text: str, *, lax: bool = False) -> list[str]:
    validator = _schema.Validator({"$defs": {}, **schema}, lax=lax)
    return [
        f"{_schema.format_path(('value', *v.path))}: {v.message}"
        for v in validator.validate(_node(text))
    ]


class TestRefusesWhatItDoesNotImplement:
    """A schema keyword this validator doesn't know must never be silently skipped."""

    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "object", "dependentRequired": {"a": ["b"]}},
            {"properties": {"a": {"if": {"type": "string"}}}},
            {"anyOf": [{"type": "string"}, {"contains": {"type": "string"}}]},
            {"$defs": {"x": {"unevaluatedProperties": False}}},
            {"items": {"prefixItems": []}},
        ],
    )
    def test_unknown_keyword_is_refused(self, schema: dict):
        with pytest.raises(_schema.UnsupportedSchemaError, match="is not implemented"):
            _schema.Validator(schema)

    def test_unknown_format_is_refused(self):
        with pytest.raises(_schema.UnsupportedSchemaError, match="'email' format"):
            _schema.Validator({"format": "email"})

    def test_reference_outside_the_document_is_refused(self):
        with pytest.raises(_schema.UnsupportedSchemaError, match="same-document"):
            _schema.Validator({"$ref": "https://example.com/schema.json"})

    def test_reference_that_does_not_resolve_is_refused(self):
        with pytest.raises(_schema.UnsupportedSchemaError, match="does not resolve"):
            _schema.Validator({"$ref": "#/$defs/Missing"})

    def test_annotations_are_accepted(self):
        _schema.Validator({
            "title": "t",
            "description": "d",
            "default": 1,
            "examples": [1],
            "deprecated": True,
        })

    @pytest.mark.parametrize("name", ["charmcraft.json", "juju-config.json", "juju-actions.json"])
    def test_vendored_schemas_are_fully_implemented(self, name: str):
        _schema.Validator(_schema.vendored(name), lax=True)

    def test_vendored_schemas_record_their_release(self):
        source = _schema.vendored("source.json")
        assert source["charmcraft"]
        assert set(source) >= {"charmcraft.json", "juju-config.json", "juju-actions.json"}


class TestKeywords:
    def test_type_and_union(self):
        assert _messages({"type": "string"}, "1") == ["value: should be a string"]
        assert _messages({"type": ["string", "null"]}, "~") == []

    def test_properties_required_additional(self):
        schema = {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "required": ["a", "b"],
            "additionalProperties": False,
        }
        assert _messages(schema, "{a: x, c: 1}") == [
            "value: is missing 'b'",
            "value.a: should be an integer",
            "value.c: is not a field Charmcraft accepts here",
        ]

    def test_additional_properties_schema_and_pattern_properties(self):
        schema = {
            "patternProperties": {"^x-": {"type": "integer"}},
            "additionalProperties": {"type": "string"},
        }
        assert _messages(schema, "{x-a: s, b: 1}") == [
            "value.x-a: should be an integer",
            "value.b: should be a string",
        ]

    def test_pattern_is_unanchored(self):
        assert _messages({"pattern": "b"}, "abc") == []
        assert _messages({"pattern": "^b"}, "abc") == ["value: should match the pattern '^b'"]

    def test_property_names_and_not(self):
        schema = {"propertyNames": {"not": {"enum": ["any"]}}, "additionalProperties": False}
        assert _messages(schema, "{any: 1}") == ["value.any: is not an allowed name"]

    def test_enum_and_const_tell_booleans_from_numbers(self):
        assert _messages({"enum": [1]}, "true") == ["value: should be one of 1"]
        assert _messages({"const": True}, "1") == ["value: should be true"]
        assert _messages({"const": "a"}, "a") == []

    def test_lengths_and_counts(self):
        assert _messages({"minLength": 2, "maxLength": 3}, "a") == [
            "value: should be at least 2 characters"
        ]
        assert _messages({"maxLength": 3}, "abcd") == [
            "value: should be at most 3 characters (it has 4)"
        ]
        assert _messages({"minItems": 1, "maxItems": 1}, "[]") == ["value: should not be empty"]
        assert _messages({"maxItems": 1}, "[1, 2]") == ["value: should have at most 1 item"]
        assert _messages({"minProperties": 1}, "{}") == ["value: should not be empty"]
        assert _messages({"uniqueItems": True}, "[a, b, a]") == ["value[2]: is a duplicate"]

    def test_items_and_refs(self):
        schema = {"$defs": {"S": {"type": "string"}}, "items": {"$ref": "#/$defs/S"}}
        assert _messages(schema, "[a, 1]") == ["value[1]: should be a string"]

    def test_any_of_reports_the_branch_of_the_values_type(self):
        schema = {
            "anyOf": [
                {"type": "object", "properties": {"a": {}}, "additionalProperties": False},
                {"type": "null"},
            ]
        }
        assert _messages(schema, "{b: 1}") == ["value.b: is not a field Charmcraft accepts here"]
        assert _messages(schema, "1") == ["value: should be a mapping or null"]

    def test_any_of_with_two_branches_of_a_type_reports_the_closest(self):
        schema = {
            "anyOf": [
                {"type": "object", "required": ["a", "b"]},
                {"type": "object", "required": ["c", "d"]},
            ]
        }
        assert _messages(schema, "{a: 1}") == ["value: is missing 'b'"]

    def test_one_of_needs_exactly_one(self):
        schema = {"oneOf": [{"type": "integer"}, {"type": "number"}]}
        assert _messages(schema, "1") == ["value: matches more than one of the allowed forms"]
        assert _messages(schema, "1.5") == []

    def test_discriminator_chooses_the_branch(self):
        schema = {
            "$defs": {
                "A": {"properties": {"kind": {"const": "a"}, "x": {"type": "integer"}}},
                "B": {"properties": {"kind": {"const": "b"}, "x": {"type": "string"}}},
            },
            "oneOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}],
            "discriminator": {
                "propertyName": "kind",
                "mapping": {"a": "#/$defs/A", "b": "#/$defs/B"},
            },
        }
        assert _messages(schema, "{kind: b, x: 1}") == ["value.x: should be a string"]
        assert _messages(schema, "{x: 1}") == ["value: is missing 'kind'"]
        assert _messages(schema, "{kind: c}") == ["value.kind: should be one of 'a', 'b'"]

    @pytest.mark.parametrize(
        ("text", "ok"),
        [
            ("https://example.com", True),
            (" https://example.com/x ", True),
            ("mailto:me@example.com", True),
            ("example.com", False),
            ("http://", False),
            ("https://exa mple.com", False),
        ],
    )
    def test_uri_format(self, text: str, ok: bool):
        assert (_messages({"format": "uri"}, json.dumps(text)) == []) is ok

    def test_http_url_format(self):
        assert _messages({"format": "http-url"}, "mailto:me@example.com") == [
            "value: should be an http:// or https:// URL"
        ]

    def test_line_comes_from_the_value(self):
        node = _yaml.loads("a:\n  b: 1\n  c: 2\n", "x.yaml")
        assert node is not None
        schema = {"properties": {"a": {"additionalProperties": {"type": "string"}}}}
        violations = _schema.Validator(schema).validate(node)
        assert [(v.location, v.node.line, v.node.source) for v in violations] == [
            ("a.b", 2, "x.yaml"),
            ("a.c", 3, "x.yaml"),
        ]


class TestLaxMode:
    """Pydantic's lax mode, which Charmcraft's models validate in."""

    @pytest.mark.parametrize(
        ("schema_type", "text"),
        [
            ("string", "1"),
            ("string", "1.5"),
            ("integer", "'3'"),
            ("integer", "3.0"),
            ("integer", "true"),
            ("number", "'1.5'"),
            ("boolean", "'yes'"),
            ("boolean", "1"),
        ],
    )
    def test_coerced(self, schema_type: str, text: str):
        assert _messages({"type": schema_type}, text, lax=True) == []
        assert _messages({"type": schema_type}, text) != [] or schema_type == "integer"

    @pytest.mark.parametrize(
        ("schema_type", "text"),
        [("string", "true"), ("integer", "1.5"), ("boolean", "2"), ("string", "2020-01-01")],
    )
    def test_not_coerced(self, schema_type: str, text: str):
        assert _messages({"type": schema_type}, text, lax=True) != []

    def test_strict_turns_it_off(self):
        schema = {"type": "string", _schema.STRICT: True}
        assert _messages(schema, "1", lax=True) == ["value: should be a string"]

    def test_string_keywords_see_the_coerced_number(self):
        assert _messages({"type": "string", "maxLength": 2}, "123", lax=True) == [
            "value: should be at most 2 characters (it has 3)"
        ]


def test_format_path():
    assert _schema.format_path(("links", "source", 0)) == "links.source[0]"
    assert _schema.format_path((0, "a")) == "[0].a"
    assert _schema.format_path(()) == ""
