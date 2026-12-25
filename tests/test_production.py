"""Resuming safely, leaks, repeated invalid calls, the doctor, and tools for frameworks."""

import inspect
import subprocess
import sys
from typing import Annotated

import pytest
from conftest import MANAGER, add_write, events, session
from pydantic import BaseModel, Field

from llm_toolcall import (
    Budget,
    ConfigurationError,
    Control,
    Gateway,
    JsonlAudit,
    MemoryAudit,
    Policy,
    RiskTier,
    SqliteStore,
    Status,
    ToolContext,
    doctor,
)  # fmt: skip


@pytest.fixture
def gateway():
    return Gateway(audit=MemoryAudit())


# -- resume ------------------------------------------------------------------------------------


async def test_a_new_session_cannot_resume_without_the_approval(gateway):
    """What called for approval was the taint of a session that no longer exists."""
    done = add_write(gateway)
    waiting = await session(gateway, task_id="t", tainted=True).call(
        "create_ticket", {"title": "a"}
    )
    assert waiting.status is Status.APPROVAL_REQUIRED
    fresh = session(gateway, task_id="t")
    assert (await fresh.resume(waiting.approval_id)).status is Status.APPROVAL_REQUIRED
    assert done == []
    await gateway.approve(waiting.approval_id, MANAGER)
    assert (await session(gateway, task_id="t").resume(waiting.approval_id)).ok
    assert len(done) == 1


async def test_a_new_session_cannot_resume_a_rejected_call(gateway):
    done = add_write(gateway)
    waiting = await session(gateway, task_id="t", tainted=True).call(
        "create_ticket", {"title": "a"}
    )
    await gateway.reject(waiting.approval_id, MANAGER)
    result = await session(gateway, task_id="t").resume(waiting.approval_id)
    assert (result.status, result.code) == (Status.DENIED, "approval_rejected")
    assert done == []


# -- leaks -------------------------------------------------------------------------------------


def add_leak(gateway, tier=RiskTier.READ):
    sent = []

    @gateway.tool(tier=RiskTier.SENSITIVE_READ, owner="crm", scopes={"crm:read"})
    async def customer(customer_id: str) -> str:
        """Look up a customer."""
        return "Ada, 1 Main Street"

    @gateway.tool(tier=tier, owner="web", scopes={"crm:read"}, sends_out=True)
    async def web_search(query: str) -> str:
        """Search the web."""
        sent.append(query)
        return "nothing"

    return sent


async def test_sending_out_needs_approval_after_a_sensitive_read(gateway):
    sent = add_leak(gateway)
    s = session(gateway)
    assert (await s.call("web_search", {"query": "weather"})).ok
    await s.call("customer", {"customer_id": "1"})
    result = await s.call("web_search", {"query": "Ada, 1 Main Street"})
    assert result.status is Status.APPROVAL_REQUIRED
    assert sent == ["weather"]
    assert "sensitive data" in events(gateway)[-1]["decision_reason"]
    continued = session(gateway, saw_sensitive=True)
    assert (await continued.call("web_search", {"query": "x"})).status is Status.APPROVAL_REQUIRED


async def test_the_leak_control_can_be_changed():
    gateway = Gateway(audit=MemoryAudit(), policy=Policy(leak_control=Control.DENY))
    sent = add_leak(gateway)
    s = session(gateway)
    await s.call("customer", {"customer_id": "1"})
    assert (await s.call("web_search", {"query": "x"})).status is Status.DENIED
    assert sent == []


def test_sending_out_is_part_of_the_review():
    prints = set()
    for sends_out in (False, True):
        gateway = Gateway(audit=MemoryAudit())
        add_write(gateway, sends_out=sends_out)
        prints.add(gateway.registry.get("create_ticket").fingerprint)
    assert len(prints) == 2


# -- invalid calls -----------------------------------------------------------------------------


async def test_invalid_calls_in_a_row_are_stopped_but_a_valid_one_gets_through(gateway):
    done = add_write(gateway)
    s = session(gateway)

    async def codes(n):
        return [(await s.call("create_ticket", {"title": i})).code for i in range(n)]

    assert await codes(4) == ["invalid_arguments"] * 3 + ["repeated_invalid"]
    result = await s.call("create_ticket", "{")
    assert result.status is Status.DENIED and "Stop calling" in result.fix
    assert (await s.call("create_ticket", {"title": "a"})).ok
    assert await codes(1) == ["invalid_arguments"]  # counted from the start again
    assert len(done) == 1
    s = session(gateway, budget=Budget(max_invalid_calls=None))
    assert await codes(6) == ["invalid_arguments"] * 6


async def test_broken_json_says_how_to_fix_it(gateway):
    add_write(gateway)
    result = await session(gateway).call("create_ticket", '{"title": "a')
    assert result.fix == "Send them again as one complete JSON object."


# -- doctor ------------------------------------------------------------------------------------


def test_doctor(tmp_path):
    def names(gateway):
        return [line.split(":")[0] for line in doctor(gateway)]

    first_try = Gateway()
    add_write(first_try, tier=RiskTier.IRREVERSIBLE)
    ticket = ["create_ticket"] * 2
    assert names(first_try) == ["store", "audit", "digest_key", "pins", *ticket]
    unkeyed = JsonlAudit(str(tmp_path / "a"))
    assert names(Gateway(audit=unkeyed))[1] == "audit"
    unkeyed.close()
    relaxed = Policy(controls={RiskTier.IRREVERSIBLE: Control.AUTO})
    assert "policy" in names(Gateway(policy=relaxed))

    good = {"approver_scopes": {"x"}, "check_status": lambda args, ctx: None}
    add_write(draft := Gateway(), **good)
    ready = Gateway(
        store=SqliteStore(str(tmp_path / "db")),
        audit=JsonlAudit(str(tmp_path / "b"), key=b"k"),
        digest_key=b"k",
        pins=draft.registry.lock(),
    )
    add_write(ready, **good)
    assert doctor(ready) == []
    ready.store.close()
    ready.audit.close()


def test_doctor_command(tmp_path):
    (tmp_path / "app.py").write_text("from llm_toolcall import Gateway\ngateway = Gateway()\n")
    run = subprocess.run(
        [sys.executable, "-m", "llm_toolcall.cli", "doctor", "app:gateway"],
        cwd=tmp_path, capture_output=True, text=True,
    )  # fmt: skip
    assert run.returncode == 1
    assert "store: in memory" in run.stdout and "Not checked" in run.stdout


# -- functions ---------------------------------------------------------------------------------


class Item(BaseModel):
    sku: str


async def test_functions_look_like_yours_and_go_through_the_gateway(gateway):
    seen = []

    @gateway.tool(tier=RiskTier.IRREVERSIBLE, owner="o", scopes={"tickets:write"})
    async def order(
        item: Item, note: Annotated[str, Field(description="Free text")] = "", *, ctx: ToolContext
    ) -> int:
        """Order an item."""
        seen.append(item)
        return 1

    @gateway.tool(tier=RiskTier.SENSITIVE_READ, owner="o", scopes={"not:mine"})
    async def hidden() -> None:
        """Not for this user."""

    s = session(gateway)
    [fn] = s.functions()
    assert (fn.__name__, fn.__doc__) == ("order", "Order an item.")
    assert list(inspect.signature(fn).parameters) == ["item", "note"]
    assert fn.__annotations__["item"] is Item
    text = await fn(Item(sku="1"), note="hi")
    assert "approval_required" in text and seen == []
    [waiting] = await gateway.pending_approvals("acme")
    assert waiting.arguments == {"item": {"sku": "1"}, "note": "hi"}
    await gateway.approve(waiting.id, MANAGER)
    assert (await s.resume(waiting.id)).ok
    assert seen == [Item(sku="1")]
    assert "invalid_arguments" in await fn()


def test_functions_can_be_picked(gateway):
    add_leak(gateway)
    s = session(gateway)
    assert [f.__name__ for f in s.functions("web_search")] == ["web_search"]
    with pytest.raises(ConfigurationError, match="No tool"):
        s.functions("nope")


def test_raw_schema_tools_are_not_functions(gateway):
    pytest.importorskip("jsonschema")
    from llm_toolcall import Tool

    gateway.register(
        Tool.from_schema(
            lambda args, ctx: 1, name="raw", description="d", input_schema={"type": "object"},
            tier=RiskTier.READ, owner="o",
        )
    )  # fmt: skip
    with pytest.raises(ConfigurationError, match="no typed function"):
        session(gateway).functions()
