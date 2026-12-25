"""One contract for every store. Set TEST_POSTGRES_URL to include PostgreSQL."""

import asyncio
import os
import sqlite3
import uuid
from dataclasses import replace
from decimal import Decimal

import pytest
from conftest import MANAGER, add_write, session

from llm_toolcall import Approval, Gateway, MemoryAudit, RiskTier, SqliteStore, Status

POSTGRES = os.environ.get("TEST_POSTGRES_URL")
needs_postgres = pytest.mark.skipif(not POSTGRES, reason="TEST_POSTGRES_URL is not set")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=needs_postgres)])
def store(request, clock):
    if request.param == "sqlite":
        made = SqliteStore(clock=clock)
    else:
        from llm_toolcall.postgres import PostgresStore

        made = PostgresStore(POSTGRES, clock=clock)
    yield made
    made.close()


@pytest.fixture
def key():
    return uuid.uuid4().hex  # tests share one database


async def test_claims(store, clock, key):
    first = await store.claim(key, 10)
    assert first.state == "acquired" and (await store.claim(key, 10)).state == "in_progress"
    await store.complete(key, "someone else", 1)
    assert (await store.claim(key, 10)).state == "in_progress"

    clock.now += 11
    second = await store.claim(key, 10)
    assert second.state == "unknown"
    await store.complete(key, first.token, "late")  # lost its lease, so it may not settle
    assert (await store.claim(key, 10)).state == "in_progress"
    await store.complete(key, second.token, {"a": [1, None, "é"]})
    done = await store.claim(key, 10)
    assert done.state == "succeeded" and done.result == {"a": [1, None, "é"]}


async def test_release_and_resolve(store, clock, key):
    await store.release(key, (await store.claim(key, 10)).token)
    claim = await store.claim(key, 10)
    assert claim.state == "acquired" and not await store.resolve(key, True, 1)
    await store.mark_unknown(key, claim.token)
    assert await store.resolve(key, False, None)
    await store.claim(key, 10)
    clock.now += 11  # an expired lease can be settled too
    assert await store.resolve(key, True, "by hand")
    assert (await store.claim(key, 10)).result == "by hand"


async def test_only_one_of_many_claims_wins(store, key):
    claims = await asyncio.gather(*(store.claim(key, 10) for _ in range(20)))
    assert sorted(c.state for c in claims) == ["acquired"] + ["in_progress"] * 19


async def test_reservations_never_exceed_the_limit(store, clock, key):
    asked = (store.reserve(key, Decimal("0.1"), Decimal("0.3"), 60) for _ in range(20))
    held = [r for r in await asyncio.gather(*asked) if r]
    assert len(held) == 3  # exact decimals: 0.1 three times is 0.3
    await store.unreserve(held[0])
    assert await store.reserve(key, Decimal("0.1"), Decimal("0.3"), 60)
    assert not await store.reserve(key, Decimal("0.1"), Decimal("0.3"), 60)
    clock.now += 61
    assert await store.reserve(key, Decimal("0.3"), Decimal("0.3"), 60)


async def test_approvals(store, clock, key):
    asked = Approval(
        id="apr_" + key, binding=key, tool="t", arguments={"n": 1}, principal="u", tenant=key,
        agent="a", task_id="t", call_id="c", reason="r", preview=None,
        created_at=clock.now, expires_at=clock.now + 100,
    )  # fmt: skip
    twins = [replace(asked, id=f"apr_{key}{n}") for n in range(10)]
    got = await asyncio.gather(*(store.request_approval(a) for a in twins))
    assert len({a.id for a in got}) == 1
    one = got[0]
    assert await store.pending_approvals(key) == [one] and await store.pending_approvals("x") == []
    assert await store.get_approval(one.id) == one and await store.get_approval("nope") is None
    assert not await store.consume_approval(one.id, key)

    assert await store.decide_approval(one.id, True, "alex", "fine")
    assert not await store.decide_approval(one.id, False, "alex", "")
    found = await store.find_approval(key)
    assert (found.status, found.approver, found.note) == ("approved", "alex", "fine")
    assert not await store.consume_approval(one.id, "another call")
    used = await asyncio.gather(*(store.consume_approval(one.id, key) for _ in range(10)))
    assert used.count(True) == 1 and await store.find_approval(key) is None

    late = replace(asked, id=f"late{key}")
    await store.request_approval(late)
    clock.now += 101
    assert not await store.decide_approval(late.id, True, "alex", "")


async def test_two_gateways_share_state(store, clock):
    first, second = (Gateway(store=store, audit=MemoryAudit(), clock=clock) for _ in range(2))
    options = {"tier": RiskTier.IRREVERSIBLE, "scopes": {"tickets:write"}}
    ran = [add_write(gw, **options) for gw in (first, second)]
    task = uuid.uuid4().hex
    asked = await session(first, task_id=task).call("create_ticket", {"title": "a"})
    assert asked.status is Status.APPROVAL_REQUIRED
    await second.approve(asked.approval_id, MANAGER)
    results = await asyncio.gather(
        *(session(gw, task_id=task).resume(asked.approval_id) for gw in (first, second) * 3)
    )
    assert sum(map(len, ran)) == 1 and any(r.ok for r in results)


@needs_postgres
def test_postgres_uses_its_own_clock_and_works_across_event_loops(key):
    from llm_toolcall.postgres import PostgresStore

    store = PostgresStore(POSTGRES, create_tables=False)
    assert asyncio.run(store.claim(key, 0.0)).state == "acquired"
    assert asyncio.run(store.claim(key, 60)).state == "unknown"
    assert asyncio.run(store.claim(key, 60)).state == "in_progress"
    store.close()


VERSION_0_1_0 = """
CREATE TABLE writes (key TEXT PRIMARY KEY, state TEXT NOT NULL, token TEXT NOT NULL,
  lease_until REAL NOT NULL, result TEXT);
CREATE TABLE approvals (id TEXT PRIMARY KEY, binding TEXT NOT NULL, tenant TEXT NOT NULL,
  status TEXT NOT NULL, expires_at REAL NOT NULL, approver TEXT NOT NULL, note TEXT NOT NULL,
  body TEXT NOT NULL);
CREATE TABLE usage (id TEXT PRIMARY KEY, key TEXT NOT NULL, amount TEXT NOT NULL,
  expires_at REAL NOT NULL);
INSERT INTO writes VALUES ('w', 'succeeded', 'x', 1, '7');
INSERT INTO usage VALUES ('u', 'k', '2', 9e9);
INSERT INTO approvals VALUES ('a', 'b', 'acme', 'approved', 9e9, 'alex', 'ok',
  '{"tool": "t", "arguments": {}, "principal": "u", "agent": "g", "task_id": "t",
    "call_id": "c", "reason": "r", "preview": null, "created_at": 5}');
"""


async def test_state_from_0_1_0_is_kept(tmp_path):
    path = str(tmp_path / "state.db")
    old = sqlite3.connect(path)
    old.executescript(VERSION_0_1_0)
    old.close()
    for _ in range(2):  # the second time there is nothing left to move
        store = SqliteStore(path)
        assert (await store.claim("w", 1)).result == 7
        assert not await store.reserve("k", Decimal(1), Decimal(2), 60)
        approval = await store.get_approval("a")
        assert approval and (approval.status, approval.created_at) == ("approved", 5)
        store.close()
