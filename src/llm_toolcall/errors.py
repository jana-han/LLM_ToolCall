"""Exceptions that tool authors raise, and the internal refusal signal."""

from __future__ import annotations


class ToolError(Exception):
    """The tool failed and **nothing was applied**.

    The message and ``fix`` are shown to the model, so say how to correct the call and leave out
    secrets. If a write may have taken effect, raise :class:`OutcomeUnknown` instead.
    """

    def __init__(self, message: str, *, fix: str = "", code: str = "tool_error") -> None:
        super().__init__(message)
        self.message = message
        self.fix = fix
        self.code = code


class TransientError(ToolError):
    """A temporary failure where nothing was applied. The gateway retries it with backoff."""

    def __init__(
        self,
        message: str,
        *,
        fix: str = "",
        code: str = "transient",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, fix=fix, code=code)
        self.retry_after = retry_after


class OutcomeUnknown(Exception):
    """A write may or may not have been applied. It will not be repeated until resolved."""


class ConfigurationError(Exception):
    """A tool or gateway is set up in a way that cannot be made safe."""


class PinMismatch(ConfigurationError):
    """A tool no longer matches its pinned fingerprint."""
