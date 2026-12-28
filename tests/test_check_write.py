"""``check_write`` accepts a safe write, and names each mistake that makes one unsafe."""

import pytest
from conftest import MANAGER

from llm_toolcall import (
    Applied,
    ConfigurationError,
    Gateway,
    MemoryAudit,
    NotApplied,
    Requires,
    RiskTier,
    ToolContext,
    ToolError,
)  # fmt: skip
from llm_toolcall.testing import check_write


class Bank:
    def __init__(self):
        self.payments = []  # (key, account)

    def find(self, key):
        return next((p for p in self.payments if p[0] == key), None)


def setup(*, keyed=True, status="by key", **options):
    bank, gateway = Bank(), Gateway(audit=MemoryAudit())

    def check(args, ctx):
        if status == "by key":
            found = bank.find(ctx.idempotency_key)
        elif status == "by account":
            found = next((p for p in bank.payments if p[1] == args["account"]), None)
        elif status == "raises":
            raise RuntimeError
        else:
            found = None
        return Applied("paid") if found else NotApplied

    async def pay(account: str, ctx: ToolContext) -> str:
        """Pay an account."""
        if not (keyed and bank.find(ctx.idempotency_key)):
            bank.payments.append((ctx.idempotency_key if keyed else None, account))
        return "paid"

    defaults = {"tier": RiskTier.IRREVERSIBLE, "owner": "o", "scopes": {"pay"}}
    if status:
        defaults["check_status"] = check
    gateway.tool(**{**defaults, **options})(pay)
    return bank, gateway


async def problems(bank, gateway, **options):
    count = options.pop("count", lambda: len(bank.payments))
    return await check_write(gateway, "pay", {"account": "a"}, count, **options)


async def test_a_safe_write_passes_and_leaves_the_gateway_alone():
    bank, gateway = setup(requires=[Requires("login")], approver_scopes={"x"})
    assert await problems(bank, gateway) == []
    assert len(bank.payments) == 3
    assert gateway.audit.events == [] and gateway.middleware is None
    assert await gateway.pending_approvals("") == []


@pytest.mark.parametrize(
    "options, expected",
    [
        ({"keyed": False, "status": "never"}, ["Same key sent twice: applied 2", "did not find"]),
        ({"status": "never"}, ["Lost reply: check_status did not find"]),
        ({"status": "by account"}, ["Lost request: check_status reported a change"]),
        ({"status": "raises"}, ["Lost reply: check_status gave no", "Lost request: check_status"]),
        ({"status": None}, ["Add check_status"]),
        ({"keyed": False, "status": None}, ["Same key sent twice", "Add check_status"]),
    ],
)
async def test_each_mistake_is_named(options, expected):
    found = await problems(*setup(**options))
    assert len(found) == len(expected), found
    for line, text in zip(found, expected):
        assert text in line


async def test_a_system_without_keys_can_rely_on_check_status():
    bank, gateway = setup(keyed=False, status="by account")
    found = await problems(bank, gateway, deduplicates=False, reset=bank.payments.clear)
    assert found == []


async def test_async_count_and_reset():
    bank, gateway = setup()

    async def count():
        return len(bank.payments)

    async def reset():
        bank.payments.clear()

    assert await problems(bank, gateway, count=count, reset=reset) == []
    assert len(bank.payments) == 1


async def test_it_does_not_pass_a_check_that_shows_nothing():
    bank, gateway = setup()
    assert "count went up by 0" in (await problems(bank, gateway, count=lambda: 0))[0]

    @gateway.tool(tier=RiskTier.REVERSIBLE_WRITE, owner="o", scopes={"x"})
    async def broken() -> None:
        """Always fails."""
        raise ToolError("No such account.")

    assert "No such account" in (await check_write(gateway, "broken", {}, lambda: 0))[0]


async def test_only_writes_and_the_given_user():
    bank, gateway = setup()

    @gateway.tool(tier=RiskTier.READ, owner="o")
    async def read() -> None:
        """Read."""

    for name in ("read", "nope"):
        with pytest.raises(ConfigurationError, match="not a registered write"):
            await check_write(gateway, name, {}, lambda: 0)
    assert "insufficient_scope" in (await problems(bank, gateway, principal=MANAGER))[0]
