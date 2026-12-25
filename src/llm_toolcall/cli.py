"""Command line: inspect, lint, check, lock and serve a gateway, and verify audit files."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

from .audit import AuditTampered, verify_audit
from .doctor import doctor
from .gateway import Gateway, Session
from .lint import estimate_tokens, lint


def _load(target: str, kind: type) -> Any:
    module, _, attribute = target.partition(":")
    if not attribute:
        raise SystemExit("Give the target as module:attribute, for example app.tools:gateway")
    sys.path.insert(0, os.getcwd())
    found = getattr(importlib.import_module(module), attribute, None)
    if not isinstance(found, kind):
        raise SystemExit(f"{target} is not a {kind.__name__}")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="llm-toolcall", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in {
        "inspect": "list tools with tier, owner, version and scopes",
        "lint": "advise on tool design; exits 1 if there is any advice",
        "doctor": "check the setup before production; exits 1 if something is missing",
        "lock": "write tool fingerprints to a lock file",
        "check": "compare tools with the lock file; exits 1 on any difference",
    }.items():
        sub = commands.add_parser(name, help=text)
        sub.add_argument("target", help="gateway as module:attribute")
        if name in ("lock", "check"):
            sub.add_argument("--file", default="tools.lock.json")
    serve = commands.add_parser("serve", help="serve a session's tools over MCP stdio")
    serve.add_argument("target", help="session as module:attribute")
    audit = commands.add_parser("verify-audit", help="check a JsonlAudit file")
    audit.add_argument("path")
    audit.add_argument("--key-env", help="environment variable that holds the HMAC key")
    args = parser.parse_args(argv)

    if args.command == "verify-audit":
        key = os.environ[args.key_env].encode() if args.key_env else None
        try:
            print(f"OK: {verify_audit(args.path, key=key)} events")
        except AuditTampered as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "serve":
        import asyncio

        from .mcp import serve_stdio

        asyncio.run(serve_stdio(_load(args.target, Session)))
        return 0

    registry = _load(args.target, Gateway).registry
    if args.command == "inspect":
        for t in registry:
            scopes = ",".join(sorted(t.scopes)) or "-"
            print(f"{t.name:32} {t.tier.name:17} v{t.version:6} {t.owner:16} {scopes}")
        print(f"{len(registry)} tools, about {estimate_tokens(registry)} tokens of definitions")
        return 0
    if args.command == "doctor":
        problems = doctor(_load(args.target, Gateway))
        print("\n".join(problems) or "Ready, as far as this can check.")
        print("Not checked: network limits, and who your login system lets approve.")
        return int(bool(problems))
    if args.command == "lint":
        advice = lint(registry)
        print("\n".join(advice) or "No advice.")
        return int(bool(advice))
    if args.command == "lock":
        with open(args.file, "w", encoding="utf-8") as out:
            json.dump(registry.lock(), out, indent=2)
            out.write("\n")
        print(f"Locked {len(registry)} tools in {args.file}")
        return 0
    with open(args.file, encoding="utf-8") as saved:
        expected = json.load(saved)
    actual = registry.lock()
    changed = sorted(n for n in expected.keys() | actual.keys() if expected.get(n) != actual.get(n))
    for name in changed:
        state = "added" if name not in expected else "removed" if name not in actual else "changed"
        print(f"{name}: {state}")
    print("Tools differ from the lock file." if changed else "Tools match the lock file.")
    return int(bool(changed))


if __name__ == "__main__":
    raise SystemExit(main())
