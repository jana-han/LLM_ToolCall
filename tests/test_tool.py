from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

import pytest
from pydantic import BaseModel, Field, SecretStr

from llm_toolcall import ConfigurationError, RiskTier, Sensitive, Tool, ToolContext, ToolError


class Address(BaseModel):
    city: str


def make(fn, **options):
    return Tool.from_function(fn, **{"tier": RiskTier.READ, "owner": "team", **options})


def book(
    city: str,
    day: date,
    price: Decimal,
    address: Address,
    ctx: ToolContext,
    seats: Annotated[int, Field(ge=1, description="How many seats")] = 1,
    kind: Literal["bus", "train"] = "bus",
    schema: str | None = None,
) -> None:
    """Book a trip.

    Args:
        city: Where to go,
            in full.
        day (date): Travel day.

    Returns:
        Nothing.
    """


ARGS = {"city": "Oslo", "day": "2026-01-02", "price": "9.50", "address": {"city": "Oslo"}}


def test_schema_is_generated_without_context_or_titles():
    schema = make(book).definition()["input_schema"]
    assert make(book).description == "Book a trip."
    assert set(schema["properties"]) == {
        "city", "day", "price", "address", "seats", "kind", "schema",
    }  # fmt: skip
    assert schema["required"] == ["city", "day", "price", "address"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["city"]["description"] == "Where to go, in full."
    assert schema["properties"]["day"]["description"] == "Travel day."
    assert schema["properties"]["seats"]["description"] == "How many seats"
    assert '"title"' not in str(schema).replace("'", '"')


def test_values_are_typed_and_canonical_form_includes_defaults():
    got = make(book).validate(ARGS)
    assert got.values["day"] == date(2026, 1, 2)
    assert got.values["price"] == Decimal("9.50")
    assert got.values["address"] == Address(city="Oslo")
    assert got.canonical == {**ARGS, "seats": 1, "kind": "bus", "schema": None}


@pytest.mark.parametrize(
    "bad",
    [
        {"seats": "2"},  # no coercion
        {"seats": 0},
        {"kind": "plane"},
        {"extra": 1},
        {"day": "tomorrow"},
        {"city": None},
    ],
)
def test_bad_arguments_are_rejected(bad):
    with pytest.raises(ToolError) as err:
        make(book).validate({**ARGS, **bad})
    assert next(iter(bad)) in err.value.message


def test_error_does_not_echo_the_value():
    with pytest.raises(ToolError) as err:
        make(book).validate({**ARGS, "seats": "hunter2"})
    assert "hunter2" not in err.value.message


def test_non_finite_numbers_are_rejected():
    def f(x: float) -> None:
        """Do it."""

    with pytest.raises(ToolError):
        make(f).validate({"x": float("nan")})


def test_lossy_types_are_refused_because_approvals_bind_to_json():
    def f(password: SecretStr) -> None:
        """Do it."""

    with pytest.raises(ConfigurationError, match="round trip"):
        make(f).validate({"password": "x"})


def test_sensitive_parameters_are_collected():
    def f(
        a: Annotated[str, Sensitive()],
        b: Annotated[str, Sensitive] | None = None,
        c: list[Annotated[str, Sensitive()]] | None = None,
        d: str = "",
    ) -> None:
        """Do it."""

    assert make(f).sensitive == {"a", "b", "c"}


def _bad_signatures():
    def untyped(x):
        """D."""

    def var(*xs: int):
        """D."""

    def default(x: int = "a"):
        """D."""

    def field_default(x: int = Field(1)):
        """D."""

    def undocumented(x: int):
        pass

    return [untyped, var, default, field_default, undocumented]


@pytest.mark.parametrize("fn", _bad_signatures(), ids=lambda f: f.__name__)
def test_bad_signatures_fail_at_registration(fn):
    with pytest.raises(ConfigurationError):
        make(fn)


@pytest.mark.parametrize(
    "options",
    [
        {"owner": " "},
        {"name": "has space"},
        {"tier": RiskTier.SENSITIVE_READ},  # no scopes
        {"max_cost_per_call": 5},  # no cost function
        {"scopes": "crm:read"},  # a string, not a collection
        {"timeout_s": 0},
    ],
)
def test_unsafe_definitions_are_refused(options):
    with pytest.raises(ConfigurationError):
        make(book, **options)


def test_fingerprint_tracks_what_a_reviewer_approved():
    base = make(book).fingerprint
    assert make(book).fingerprint == base
    assert make(book, description="Something else").fingerprint != base
    assert make(book, tier=RiskTier.REVERSIBLE_WRITE, scopes={"a"}).fingerprint != base


def raw(schema):
    pytest.importorskip("jsonschema")
    return Tool.from_schema(
        lambda a, c: a, name="t", description="d", input_schema=schema, tier=0, owner="o"
    )


def test_raw_schema_tools_validate():
    tool = raw({"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]})
    assert tool.validate({"n": 1}).values == {"n": 1}
    with pytest.raises(ToolError) as err:
        tool.validate({"n": "hunter2"})
    assert "hunter2" not in err.value.message


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string"},
        {"type": "object", "properties": {"a": {"$ref": "https://evil.example/x"}}},
        {"type": "object", "properties": {"a": {"type": "nonsense"}}},
    ],
)
def test_unsafe_raw_schemas_are_refused(schema):
    with pytest.raises(ConfigurationError):
        raw(schema)
