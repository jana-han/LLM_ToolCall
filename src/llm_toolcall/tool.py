"""Tool definitions: schema generation, strict validation and risk metadata."""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, get_args, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model
from pydantic.fields import FieldInfo
from pydantic_core import to_json

from .errors import ConfigurationError, ToolError
from .types import RiskTier, ToolContext, canonical_json, digest

Args = dict[str, Any]
MaybeAwaitable = Any  # a value, or an awaitable of one
_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class Sensitive:
    """Mark a parameter so audit records redact it: ``Annotated[str, Sensitive()]``."""


@dataclass(frozen=True)
class Applied:
    """Returned by ``check_status`` when the write did take effect."""

    result: Any = None


class NotApplied:
    """Returned by ``check_status`` when the write definitely did not take effect."""


Per = Literal["user", "agent", "tenant", "everyone"]
"""Who shares a limit. A user or agent is counted within its tenant; ``everyone`` spans tenants."""


@dataclass(frozen=True)
class RateLimit:
    """At most ``calls`` within ``per_seconds``, for each user of a tool unless ``per`` says who.

    Tools whose limits name the same ``group`` share one count, such as all tools that call the
    same provider. Give each of them the same limit.
    """

    calls: int
    per_seconds: float = 60
    per: Per = "user"
    group: str | None = None


@dataclass(frozen=True)
class SpendLimit:
    """At most ``amount`` within ``per_seconds``. ``per`` and ``group`` work as in RateLimit."""

    amount: Decimal | int | str
    per_seconds: float = 86_400
    per: Per = "user"
    group: str | None = None


@dataclass(frozen=True)
class Requires:
    """A tool that must have succeeded earlier in the session.

    ``same`` names arguments that must have had the same value in both calls:
    ``Requires("get_order", same={"order_id"})``.
    """

    tool: str
    same: Collection[str] = ()


@dataclass(frozen=True)
class Validated:
    canonical: Args  # exact JSON form: hashed, approved and audited
    values: Args  # typed Python values: passed to the tool


@dataclass
class Tool:
    """A registered capability. Usually built with ``@gateway.tool``."""

    name: str
    description: str
    tier: RiskTier
    owner: str
    input_schema: dict[str, Any]
    validate: Callable[[Args], Validated]
    invoke: Callable[[Args, ToolContext], MaybeAwaitable]
    is_async: bool = True
    version: str = "1"
    scopes: frozenset[str] = frozenset()
    # Business rules on arguments: return a message to reject, or None to accept.
    checks: Sequence[Callable[[Args], str | None]] = ()
    # Tools that must have succeeded earlier in the session, by name or as Requires(...).
    requires: Sequence[str | Requires] = ()
    # The type of the result, checked strictly in its JSON form: a model, TypedDict, list[str]...
    output: Any = None
    timeout_s: float = 30
    retries: int = 2
    untrusted_output: bool = False
    # A write with identical arguments runs once per task unless this is True.
    repeatable: bool = False
    # Hooks. Each may be sync or async, and gets typed arguments and the context.
    preview: Callable[[Args, ToolContext], MaybeAwaitable] | None = None
    check_status: Callable[[Args, ToolContext], MaybeAwaitable] | None = None
    # (arguments, result) -> (tool name, arguments) that undoes the call.
    compensate: Callable[[Args, Any], tuple[str, Args]] | None = None
    cost: Callable[[Args], Decimal | int | str] | None = None
    max_cost_per_call: Decimal | int | str | None = None
    # One limit, or several that must all have room.
    rate_limit: RateLimit | Sequence[RateLimit] | None = None
    spend_limit: SpendLimit | Sequence[SpendLimit] | None = None
    approver_scopes: frozenset[str] = frozenset()
    audience: str | None = None
    egress: frozenset[str] = frozenset()
    # What it is given leaves your systems: email, web search, fetching a URL, a webhook.
    sends_out: bool = False
    sensitive: frozenset[str] = frozenset()
    # The typed function's own parameters and docstring. None for a raw JSON Schema.
    signature: inspect.Signature | None = field(default=None, repr=False)
    doc: str = field(default="", repr=False)
    fingerprint: str = field(init=False)
    _output: TypeAdapter[Any] | None = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.tier = RiskTier(self.tier)
        for name in ("scopes", "approver_scopes", "egress", "sensitive"):
            value = getattr(self, name)
            if isinstance(value, str):
                raise ConfigurationError(f"{self.name}: {name} must be a collection, not a string")
            setattr(self, name, frozenset(value))
        if not _NAME.match(self.name):
            raise ConfigurationError(
                f"Tool name {self.name!r} must be 1-64 letters, digits, '_' or '-'"
            )
        if not self.description.strip():
            raise ConfigurationError(f"{self.name}: a description is required")
        if not self.owner.strip():
            raise ConfigurationError(f"{self.name}: a named owner is required")
        if self.tier > RiskTier.READ and not self.scopes:
            raise ConfigurationError(f"{self.name}: tier {self.tier.name} tools need scopes")
        if (self.max_cost_per_call is not None or self.spend_limit) and self.cost is None:
            raise ConfigurationError(f"{self.name}: spend controls need a cost function")
        if self.timeout_s <= 0 or self.retries < 0:
            raise ConfigurationError(f"{self.name}: timeout must be positive, retries >= 0")
        for limits in (self.rate_limits, self.spend_limits):
            if any(limit.per not in get_args(Per) for limit in limits):
                raise ConfigurationError(f"{self.name}: per must be one of {get_args(Per)}")
            if len({(x.per, x.group, x.per_seconds) for x in limits}) < len(limits):
                raise ConfigurationError(f"{self.name}: two limits would share one count")
        if isinstance(self.requires, (str, Requires)):
            raise ConfigurationError(f"{self.name}: requires must be a list")
        for step in self.steps:
            if step.tool == self.name:
                raise ConfigurationError(f"{self.name}: a tool cannot require itself")
            if isinstance(step.same, str):
                raise ConfigurationError(f"{self.name}: same must be a collection, not a string")
            if unknown := set(step.same) - set(self.input_schema.get("properties", {})):
                raise ConfigurationError(f"{self.name}: has no parameter {sorted(unknown)}")
        self._output = None if self.output is None else TypeAdapter(self.output)
        # Everything a reviewer approved about this tool. A change needs a new review.
        reviewed = {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "schema": self.input_schema,
            "tier": int(self.tier),
            "scopes": sorted(self.scopes),
            "audience": self.audience,
            "egress": sorted(self.egress),
        }
        if self.requires:  # left out when empty, so that existing pins stay valid
            reviewed["requires"] = sorted([r.tool, sorted(r.same)] for r in self.steps)
        if self.sends_out:
            reviewed["sends_out"] = True
        self.fingerprint = digest(reviewed)

    @property
    def steps(self) -> list[Requires]:
        """``requires`` in one form."""
        return [Requires(r) if isinstance(r, str) else r for r in self.requires]

    def output_problem(self, value: Any) -> str | None:
        """How a result differs from ``output``, for a developer, or None if it is as expected."""
        if self._output is None:
            return None
        try:
            self._output.validate_json(to_json(value), strict=True)
        except ValidationError as exc:
            return "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'result'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)[:10]
            )
        except Exception as exc:
            return f"could not be checked ({type(exc).__name__})"
        return None

    @property
    def rate_limits(self) -> tuple[RateLimit, ...]:
        limit = self.rate_limit
        return (limit,) if isinstance(limit, RateLimit) else tuple(limit or ())

    @property
    def spend_limits(self) -> tuple[SpendLimit, ...]:
        limit = self.spend_limit
        return (limit,) if isinstance(limit, SpendLimit) else tuple(limit or ())

    def definition(self) -> dict[str, Any]:
        """Provider-neutral definition: name, description and JSON Schema."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": json.loads(json.dumps(self.input_schema)),
        }

    @classmethod
    def from_function(
        cls,
        fn: Callable[..., Any],
        *,
        tier: RiskTier,
        owner: str,
        name: str | None = None,
        description: str | None = None,
        **options: Any,
    ) -> Tool:
        """Build a tool from a typed function and its docstring."""
        tool_name = name or fn.__name__
        doc, param_docs = _parse_docstring(inspect.getdoc(fn) or "")
        model, names, ctx_param, sensitive = _build_model(fn, tool_name, param_docs)

        hints = get_type_hints(fn, include_extras=True)
        signature = inspect.Signature(
            [
                p.replace(annotation=hints[p.name])
                for p in inspect.signature(fn).parameters.values()
                if p.name != ctx_param
            ],
            return_annotation=str,
        )

        def invoke(values: Args, ctx: ToolContext) -> MaybeAwaitable:
            extra = {ctx_param: ctx} if ctx_param else {}
            return fn(**values, **extra)

        schema = _strip_titles(model.model_json_schema(by_alias=True))
        schema.setdefault("properties", {})
        return cls(
            name=tool_name,
            description=description or doc,
            tier=tier,
            owner=owner,
            input_schema=schema,
            validate=_model_validator(tool_name, model, names),
            invoke=invoke,
            is_async=inspect.iscoroutinefunction(fn),
            sensitive=frozenset(options.pop("sensitive", ())) | sensitive,
            signature=signature,
            doc=description or inspect.getdoc(fn) or "",
            **options,
        )

    @classmethod
    def from_schema(
        cls,
        handler: Callable[[Args, ToolContext], MaybeAwaitable],
        *,
        name: str,
        description: str,
        input_schema: Mapping[str, Any],
        tier: RiskTier,
        owner: str,
        **options: Any,
    ) -> Tool:
        """Build a tool from a raw JSON Schema. Needs the ``schema`` extra."""
        schema = json.loads(json.dumps(input_schema))
        return cls(
            name=name,
            description=description,
            tier=tier,
            owner=owner,
            input_schema=schema,
            validate=_schema_validator(name, schema),
            invoke=handler,
            is_async=inspect.iscoroutinefunction(handler),
            **options,
        )


def _invalid(problems: Iterable[str]) -> ToolError:
    return ToolError(
        "Invalid arguments: " + "; ".join(problems),
        fix="Correct the listed fields and call again.",
        code="invalid_arguments",
    )


def _build_model(
    fn: Callable[..., Any], tool_name: str, docs: dict[str, str]
) -> tuple[type[BaseModel], dict[str, str], str | None, frozenset[str]]:
    hints = get_type_hints(fn, include_extras=True)
    fields: dict[str, Any] = {}
    names: dict[str, str] = {}
    sensitive: set[str] = set()
    ctx_param: str | None = None
    for i, param in enumerate(inspect.signature(fn).parameters.values()):
        where = f"{tool_name}.{param.name}"
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD, param.POSITIONAL_ONLY):
            raise ConfigurationError(f"{where}: only named parameters are supported")
        hint = hints.get(param.name)
        if hint is ToolContext:
            ctx_param = param.name
            continue
        if hint is None:
            raise ConfigurationError(f"{where}: add a type annotation")
        if isinstance(param.default, FieldInfo):
            raise ConfigurationError(f"{where}: put Field(...) inside Annotated[...]")
        meta = getattr(hint, "__metadata__", ())
        if _marked_sensitive(hint):
            sensitive.add(param.name)
        extra: dict[str, Any] = {"alias": param.name}
        described = any(isinstance(m, FieldInfo) and m.description for m in meta)
        if not described and param.name in docs:
            extra["description"] = docs[param.name]
        if param.default is not param.empty:
            try:
                TypeAdapter(hint).validate_python(param.default, strict=True)
            except ValidationError as exc:
                raise ConfigurationError(f"{where}: default does not match its type") from exc
            extra["default"] = param.default
        # Neutral attribute names, so a parameter called "schema" or "copy" cannot clash.
        attr = f"arg{i}"
        names[attr] = param.name
        fields[attr] = (hint, Field(**extra))
    config = ConfigDict(extra="forbid", strict=True)
    return (
        create_model(tool_name, __config__=config, **fields),
        names,
        ctx_param,
        frozenset(sensitive),
    )


def _marked_sensitive(hint: Any) -> bool:
    """Look inside unions and containers too: ``Annotated[str, Sensitive()] | None``."""
    parts = (*getattr(hint, "__metadata__", ()), *get_args(hint))
    return any(isinstance(p, Sensitive) or p is Sensitive or _marked_sensitive(p) for p in parts)


def _model_validator(
    tool_name: str, model: type[BaseModel], names: dict[str, str]
) -> Callable[[Args], Validated]:
    def validate(raw: Args) -> Validated:
        try:
            parsed = model.model_validate_json(canonical_json(raw))
        except ValidationError as exc:
            raise _invalid(
                f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise _invalid(["not valid JSON"]) from None
        # Approvals bind to the JSON form, so it must describe exactly what will run.
        canonical = parsed.model_dump(mode="json", by_alias=True)
        try:
            faithful = model.model_validate_json(canonical_json(canonical)) == parsed
        except (ValidationError, ValueError):
            faithful = False
        if not faithful:
            raise ConfigurationError(
                f"{tool_name}: an argument type does not survive a JSON round trip. "
                "For secrets use Annotated[str, Sensitive()] instead of SecretStr."
            )
        return Validated(canonical, {n: getattr(parsed, a) for a, n in names.items()})

    return validate


def _schema_validator(name: str, schema: dict[str, Any]) -> Callable[[Args], Validated]:
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
        from referencing import Registry
    except ImportError as exc:  # pragma: no cover
        raise ImportError('Raw JSON Schema tools need: pip install "llm-toolcall[schema]"') from exc
    if schema.get("type") != "object":
        raise ConfigurationError(f"{name}: the input schema must be an object")
    if any(not ref.startswith("#") for ref in _refs(schema)):
        raise ConfigurationError(f"{name}: external $ref is not allowed")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ConfigurationError(f"{name}: invalid schema: {exc.message}") from None
    # An empty registry means a reference can never trigger a network fetch.
    validator = Draft202012Validator(schema, registry=Registry())

    def validate(raw: Args) -> Validated:
        try:
            clean: Args = json.loads(canonical_json(raw))
            errors = sorted(validator.iter_errors(clean), key=lambda e: str(e.path))
        except Exception:
            raise _invalid(["could not be validated"]) from None
        if errors:
            # Name the rule, not the value: jsonschema messages echo the input.
            raise _invalid(
                f"{'.'.join(map(str, e.path)) or 'arguments'}: must satisfy "
                f"{e.validator}={json.dumps(e.validator_value)[:200]}"
                for e in errors[:10]
            )
        return Validated(clean, json.loads(json.dumps(clean)))

    return validate


def _refs(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("$ref", "$dynamicRef") and isinstance(value, str):
                yield value
            yield from _refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _refs(item)


def _strip_titles(schema: Any) -> Any:
    """Drop pydantic's generated titles, which cost context and add nothing."""
    if isinstance(schema, list):
        return [_strip_titles(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key == "title" and isinstance(value, str):
            continue
        if key in ("properties", "$defs") and isinstance(value, dict):
            out[key] = {k: _strip_titles(v) for k, v in value.items()}
        elif key in ("default", "enum", "const", "examples"):
            out[key] = value
        else:
            out[key] = _strip_titles(value)
    return out


def _parse_docstring(doc: str) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into its description and parameter descriptions."""
    match = re.search(r"^(Args|Arguments|Parameters):\s*$", doc, re.M)
    if not match:
        return re.split(r"^(?:Returns|Raises|Yields|Examples?):\s*$", doc, flags=re.M)[
            0
        ].strip(), {}
    params: dict[str, str] = {}
    current = ""
    base: int | None = None
    for line in doc[match.end() :].splitlines():
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            break
        base = indent if base is None else base
        item = re.match(r"\s+\*{0,2}(\w+)\s*(?:\([^)]*\))?:\s*(.*)", line)
        if item and indent == base:
            current = item[1]
            params[current] = item[2].strip()
        elif current:
            params[current] = f"{params[current]} {line.strip()}".strip()
    return doc[: match.start()].strip(), params


__all__ = ["Applied", "NotApplied", "RateLimit", "Sensitive", "SpendLimit", "Tool", "Validated"]
