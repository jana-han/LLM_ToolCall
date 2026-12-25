"""One approval screen can serve both languages when they share a PostgreSQL database."""

import json
import os
import shutil
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from llm_toolcall import Agent, Gateway, MemoryAudit, Principal, RateLimit, RiskTier

TYPESCRIPT = Path(__file__).parent.parent / "typescript"
POSTGRES = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not (POSTGRES and shutil.which("node") and (TYPESCRIPT / "node_modules").exists()),
    reason="needs TEST_POSTGRES_URL, Node.js and an npm install in typescript/",
)

SCRIPT = """
import pg from "pg";
import { PostgresStore } from "./src/postgres.ts";
const [step, key] = process.argv.slice(1);
const pool = new pg.Pool({ connectionString: process.env.TEST_POSTGRES_URL });
const store = await PostgresStore.create(pool);
const now = Date.now();
if (step === "ask") {
  await store.requestApproval({
    id: key, binding: key, tool: "refund", arguments: { n: 1 }, principal: "u", tenant: key,
    agent: "a", taskId: "t", callId: "c", reason: "r", preview: "Refund 1",
    createdAt: now, expiresAt: now + 60_000, status: "pending", approver: "", note: "",
  });
  const claim = await store.claim(key, 60_000);
  await store.complete(key, claim.token, { data: 1 });
  await store.reserve(key, 1_500_000_000_000n, 2_000_000_000_000n, 60_000);
} else {
  console.log(JSON.stringify([
    await store.getApproval(key),
    await store.reserve(key, 1n, 2_000_000_000_000n, 60_000) ?? null,
  ]));
}
await pool.end();
"""


LIMITED = """
import pg from "pg";
import { z } from "zod";
import { Gateway } from "./src/index.ts";
import { PostgresStore } from "./src/postgres.ts";
const [, key] = process.argv.slice(1);
const pool = new pg.Pool({ connectionString: process.env.TEST_POSTGRES_URL });
const gateway = new Gateway({ store: await PostgresStore.create(pool), audit: { write() {} } });
const codes = [];
for (const per of ["user", "agent", "tenant", "everyone"]) {
  gateway.tool({
    name: per, description: "Look up.", tier: 0, owner: "o", input: z.object({}), run: () => 1,
    rateLimit: { calls: 1, windowMs: 60_000, per, group: key + per },
  });
  const session = gateway.session({
    principal: { id: "u", scopes: [], tenant: "t" }, agent: { id: "a", scopes: [] },
  });
  codes.push((await session.call(per, {})).code);
}
console.log(JSON.stringify(codes));
await pool.end();
"""


def typescript(step: str, key: str, script: str = SCRIPT) -> str:
    command = ["node", "--input-type=module-typescript", "-e", script, step, key]
    return subprocess.run(
        command, cwd=TYPESCRIPT, check=True, capture_output=True, text=True, timeout=30
    ).stdout


async def test_python_can_decide_what_typescript_asked():
    from llm_toolcall.postgres import PostgresStore

    key = uuid.uuid4().hex
    typescript("ask", key)
    store = PostgresStore(POSTGRES)
    [asked] = await store.pending_approvals(key)
    assert (asked.tool, asked.arguments, asked.task_id) == ("refund", {"n": 1}, "t")
    assert await store.decide_approval(asked.id, True, "alex", "ok")
    assert (await store.claim(key, 1)).result == {"data": 1}
    assert await store.reserve(key, Decimal("0.5"), Decimal(2), 60)
    store.close()

    approval, reservation = json.loads(typescript("read", key))
    assert (approval["status"], approval["approver"], approval["taskId"]) == (
        "approved",
        "alex",
        "t",
    )
    assert reservation is None  # 1.5 from one side and 0.5 from the other fill the limit of 2


async def test_both_languages_draw_on_the_same_shared_limits():
    from llm_toolcall.postgres import PostgresStore

    key = uuid.uuid4().hex
    assert json.loads(typescript("", key, LIMITED)) == [""] * 4
    gateway = Gateway(store=PostgresStore(POSTGRES), audit=MemoryAudit())
    session = gateway.session(Principal("u", tenant="t"), Agent("a"))
    for per in ("user", "agent", "tenant", "everyone"):

        @gateway.tool(
            name=per, tier=RiskTier.READ, owner="o",
            rate_limit=RateLimit(1, 60, per=per, group=key + per),
        )  # fmt: skip
        async def look() -> int:
            """Look up."""
            return 1

        assert (await session.call(per)).code == "rate_limit", per
    gateway.store.close()
