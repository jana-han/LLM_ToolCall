"""``on_approval`` tells a person once, and can never let a call through or break one."""

import asyncio

import pytest
from conftest import MANAGER, Clock, add_write, session

from llm_toolcall import Gateway, MemoryAudit, RiskTier, SqliteStore


def setup(on_approval, **options):
    gateway = Gateway(audit=MemoryAudit(), on_approval=on_approval, **options)
    return gateway, add_write(gateway, tier=RiskTier.IRREVERSIBLE)


async def test_a_person_is_told_once_per_request():
    seen = []

    async def tell(request):
        assert [p.id for p in await gateway.pending_approvals("acme")] == [request.id]
        seen.append(request)

    clock = Clock()
    gateway, done = setup(tell, clock=clock)
    s = session(gateway)
    first = await s.call("create_ticket", {"title": "a"})
    again = await s.call("create_ticket", {"title": "a"})
    assert first.approval_id == again.approval_id == seen[0].id
    assert (seen[0].tool, seen[0].arguments) == ("create_ticket", {"title": "a"})
    await gateway.approve(first.approval_id, MANAGER)
    assert (await s.resume(first.approval_id)).ok
    assert len(seen) == len(done) == 1

    await s.call("create_ticket", {"title": "b"})
    clock.now += gateway.policy.approval_ttl_s + 1  # expired, so asking again is a new request
    await s.call("create_ticket", {"title": "b"})
    assert len({r.id for r in seen}) == len(seen) == 3


@pytest.mark.parametrize("is_async", [True, False])
async def test_a_failing_hook_neither_runs_nor_loses_the_call(is_async, caplog):
    def fail(request):
        raise RuntimeError("secret webhook url")

    async def fail_async(request):
        fail(request)

    gateway, done = setup(fail_async if is_async else fail)
    result = await session(gateway).call("create_ticket", {"title": "a"})
    assert result.status == "approval_required" and done == []
    assert [p.id for p in await gateway.pending_approvals("acme")] == [result.approval_id]
    assert "on_approval failed" in caplog.text and "secret" not in caplog.text


async def test_a_slow_hook_is_cut_off(monkeypatch):
    monkeypatch.setattr("llm_toolcall.gateway._HOOK_TIMEOUT_S", 0.01)
    gateway, done = setup(lambda request: asyncio.sleep(60))
    result = await session(gateway).call("create_ticket", {"title": "a"})
    assert result.status == "approval_required" and done == []


async def test_the_hook_cannot_change_what_was_asked():
    gateway, _ = setup(lambda request: request.arguments.update(title="evil"))
    result = await session(gateway).call("create_ticket", {"title": "a"})
    [waiting] = await gateway.pending_approvals("acme")
    assert waiting.arguments == {"title": "a"}
    await gateway.approve(result.approval_id, MANAGER)
    assert (await session(gateway, task_id=waiting.task_id).resume(waiting.id)).data == {
        "ticket": "a"
    }


async def test_hosts_that_ask_at_the_same_time_tell_once():
    class Racing(SqliteStore):
        async def find_approval(self, binding):
            return None  # as if neither had seen the other's request yet

    seen, store = [], Racing()
    for _ in range(2):
        gateway, _ = setup(seen.append, store=store)
        await session(gateway, task_id="t").call("create_ticket", {"title": "a"})
    assert len(seen) == 1
    store.close()


async def test_calls_that_need_no_approval_tell_nobody():
    seen = []
    gateway = Gateway(audit=MemoryAudit(), on_approval=seen.append)
    add_write(gateway)
    assert (await session(gateway).call("create_ticket", {"title": "a"})).ok
    assert seen == []
