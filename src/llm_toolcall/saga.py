"""Multi-step writes that undo themselves when a later step fails.

State lives in the gateway's store, keyed by the session's ``task_id``. After a crash or an
approval, run the same code again with the same ``task_id``: finished steps are replayed from
their records and the workflow carries on. After a compensated failure, use a new ``task_id``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import TracebackType
from typing import Any

from .gateway import Session
from .types import Status, ToolResult


class SagaPaused(Exception):
    """A step needs approval. Nothing was undone; approve it, then run the workflow again."""

    def __init__(self, result: ToolResult) -> None:
        super().__init__(f"{result.tool} needs approval {result.approval_id}")
        self.result = result


class SagaFailed(Exception):
    """A step failed. ``unresolved`` lists what a person still has to look at."""

    def __init__(self, failed: ToolResult) -> None:
        super().__init__(f"{failed.tool} failed: {failed.code}")
        self.failed = failed
        self.compensated: list[str] = []
        self.unresolved: list[str] = []


class Saga:
    """Run steps with :meth:`call`; leaving the block with an error undoes finished writes.

    Compensations are tool calls like any other, so they need their own scopes and may need
    approval. Those that do not succeed are reported in ``unresolved``.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.compensated: list[str] = []
        self.unresolved: list[str] = []
        self._done: list[tuple[str, dict[str, Any], Any]] = []

    async def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        """Run one step and return its data. Raises SagaPaused or SagaFailed otherwise."""
        result = await self.session.call(name, arguments)
        tool = self.session.gateway.registry.get(name)
        if result.ok:
            if tool and tool.tier.is_write:
                values = tool.validate(dict(arguments or {})).values
                self._done.append((name, values, result.data))
            return result.data
        if result.status is Status.APPROVAL_REQUIRED:
            raise SagaPaused(result)
        if result.status is Status.UNKNOWN:
            self.unresolved.append(f"{name}: outcome unknown ({result.idempotency_key})")
        raise SagaFailed(result)

    async def __aenter__(self) -> Saga:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        # Cancellation is a pause as well: the same task_id can still finish the work.
        if error is None or isinstance(error, SagaPaused) or not isinstance(error, Exception):
            return
        while self._done:
            name, values, data = self._done.pop()
            tool = self.session.gateway.registry.get(name)
            if tool is None or tool.compensate is None:
                self.unresolved.append(f"{name}: has no compensation")
                continue
            try:
                undo, arguments = tool.compensate(values, data)
                result = await self.session.call(undo, arguments)
            except Exception as exc:
                self.unresolved.append(f"{name}: compensation failed ({type(exc).__name__})")
                continue
            if result.ok:
                self.compensated.append(name)
            else:
                detail = result.approval_id or result.code
                self.unresolved.append(f"{name}: {undo} returned {result.status.value} ({detail})")
        if isinstance(error, SagaFailed):
            error.compensated, error.unresolved = self.compensated, self.unresolved
