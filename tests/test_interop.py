"""One approval screen can serve both languages when they share a PostgreSQL database."""

import json
import os
import shutil
import subprocess
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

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


def typescript(step: str, key: str) -> str:
    command = ["node", "--input-type=module-typescript", "-e", SCRIPT, step, key]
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
