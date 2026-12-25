"""Optional OpenTelemetry spans, following the GenAI ``execute_tool`` convention.

That convention is still in Development status, so attribute names may change. Arguments and
results are never put on spans.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

try:
    from opentelemetry import trace
    from opentelemetry.trace import StatusCode
except ImportError:  # pragma: no cover
    trace = None  # type: ignore[assignment]


@contextmanager
def tool_span(name: str, attributes: dict[str, Any]) -> Iterator[Any]:
    """Yield a span, or None when OpenTelemetry is not installed."""
    if trace is None:
        yield None
        return
    tracer = trace.get_tracer("llm_toolcall")
    # Exception text can hold arguments, so do not let the SDK record it.
    with tracer.start_as_current_span(
        f"execute_tool {name}",
        attributes={
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            **attributes,
        },
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield span


def finish_span(span: Any, attributes: dict[str, Any], error: str) -> None:
    if span is None:
        return
    span.set_attributes({k: v for k, v in attributes.items() if v is not None})
    if error:
        span.set_attribute("error.type", error)
        span.set_status(StatusCode.ERROR)
