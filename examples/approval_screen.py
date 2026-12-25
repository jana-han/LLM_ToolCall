"""A small web page where a person approves or rejects waiting calls.

Run ``python examples/approval_screen.py`` and open the link it prints. It needs no keys. Two agents
ask for a refund, and each carries on once you decide.

To use it in your own project, copy this file and change two things:

- ``gateway``: import your own, with a store that your agents share, such as ``PostgresStore``.
  Agents in Python and TypeScript can use the same screen.
- ``Screen.approver``: return the person from your login system. The single-use link below only
  suits one person on their own computer. Serve the page over HTTPS, never on an open port.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import sys
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from html import escape
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlsplit

from support_tools import AGENT, MANAGER, USER, gateway

from llm_toolcall import Approval, Gateway, Principal, Session

T = TypeVar("T")
MAX_BODY = 10_000

STYLE = """
:root { color-scheme: light dark; --line: light-dark(#d9dce1, #3a3f47);
  --card: light-dark(#fff, #1d2025); --soft: light-dark(#5b6270, #a3aab6);
  --go: light-dark(#17663a, #7fd6a2); --stop: light-dark(#a3271f, #ff9c93); }
* { box-sizing: border-box; }
body { margin: 0 auto; max-width: 44rem; padding: 2rem 1rem; line-height: 1.5;
  font-family: system-ui, sans-serif; background: light-dark(#f5f6f8, #14161a); }
header { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; }
h1 { font-size: 1.4rem; margin: 0; }
h2 { font-size: 1.15rem; margin: 0 0 .25rem; overflow-wrap: anywhere; }
p { margin: .25rem 0; }
.soft { color: var(--soft); font-size: .9rem; }
article, .message { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: 1rem 1.25rem; margin: 1rem 0; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: .25rem 1rem; margin: .75rem 0; }
dt { color: var(--soft); }
dd { margin: 0; overflow-wrap: anywhere; }
pre { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; font-size: .9rem; }
label { display: block; font-size: .9rem; }
input { width: 100%; margin: .25rem 0 .75rem; padding: .5rem; font: inherit;
  border: 1px solid var(--line); border-radius: 6px; background: transparent; }
button { font: inherit; font-weight: 600; padding: .5rem 1.25rem; margin-right: .5rem;
  border-radius: 6px; border: 1px solid currentColor; background: transparent; cursor: pointer; }
.go { color: var(--go); } .stop { color: var(--stop); }
"""


@dataclass
class Screen:
    """What the page needs. The gateway makes every decision about who may approve what."""

    gateway: Gateway
    user: Principal
    loop: asyncio.AbstractEventLoop
    link_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    cookie: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    form_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    decided: list[str] = field(default_factory=list)

    def approver(self, cookie: str) -> Principal | None:
        """The signed-in person, or None. Replace this with your own login."""
        return self.user if same(cookie, self.cookie) else None

    def log_in(self, token: str) -> bool:
        """Accept the printed link once."""
        if not self.link_token or not same(token, self.link_token):
            return False
        self.link_token = ""
        return True

    def wait_for(self, work: Coroutine[Any, Any, T]) -> T:
        """Run gateway code on the application's event loop, from a web server thread."""
        return asyncio.run_coroutine_threadsafe(work, self.loop).result(timeout=30)

    def decide(self, approver: Principal, approval_id: str, choice: str, note: str) -> str:
        """Approve or reject, and return a message for the page."""
        request = self.wait_for(self.gateway.store.get_approval(approval_id))
        if choice not in ("approve", "reject"):
            return "Choose approve or reject."
        act = self.gateway.approve if choice == "approve" else self.gateway.reject
        try:
            self.wait_for(act(approval_id, approver, note))
        except (PermissionError, ValueError) as exc:  # not theirs to decide, or no longer waiting
            return f"Nothing was changed. {exc}."
        assert request is not None
        done = f"{'Approved' if choice == 'approve' else 'Rejected'}: {title(request)}"
        self.decided.insert(0, done)
        return done


def same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())


def title(request: Approval) -> str:
    preview = request.preview
    if preview is None:
        return request.tool
    return visible(preview if isinstance(preview, str) else json.dumps(preview))


def visible(text: str) -> str:
    """Spell out characters that could hide or reorder text in front of the approver."""
    return "".join(c if c.isprintable() or c == "\n" else f"\\u{ord(c):04x}" for c in text)


def render(screen: Screen, approver: Principal, waiting: list[Approval], message: str) -> str:
    # Everything in a request may come from a model, so every value is escaped.
    cards = []
    for r in sorted(waiting, key=lambda r: r.created_at):
        minutes = max(0, round((r.expires_at - time.time()) / 60))
        arguments = visible(json.dumps(r.arguments, indent=2, ensure_ascii=False))
        cards.append(f"""<article><h2>{escape(title(r))}</h2>
<p class="soft">{escape(r.agent)}, on behalf of {escape(r.principal)}. Expires in {minutes} min.</p>
<dl><dt>Tool</dt><dd>{escape(r.tool)}</dd>
<dt>Exact arguments</dt><dd><pre>{escape(arguments)}</pre></dd>
<dt>Why it waits</dt><dd>{escape(r.reason)}</dd>
<dt>Task</dt><dd>{escape(r.task_id)}</dd></dl>
<form method="post" action="/decide">
<input type="hidden" name="form_token" value="{escape(screen.form_token)}">
<input type="hidden" name="id" value="{escape(r.id)}">
<label>Note, optional. The agent reads it if you reject.
<input name="note" maxlength="500" autocomplete="off"></label>
<button class="go" name="choice" value="approve">Approve</button>
<button class="stop" name="choice" value="reject">Reject</button></form></article>""")
    body = "".join(cards) or '<p class="message">Nothing is waiting for you.</p>'
    if message:
        body = f'<p class="message" role="status">{escape(message)}</p>{body}'
    if screen.decided:
        items = "".join(f"<li>{escape(d)}</li>" for d in screen.decided[:10])
        body += f"<h2>Decided here</h2><ul>{items}</ul>"
    return f"""<header><h1>{len(waiting)} waiting for approval</h1>
<p class="soft">Signed in as {escape(approver.id)} · <a href="/">Refresh</a></p></header>{body}"""


def make_handler(screen: Screen) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if not self.is_local():
                self.page(403, "<h1>Unknown host</h1>")
            elif url.path == "/login":
                if screen.log_in(parse_qs(url.query).get("token", [""])[0]):
                    cookie = f"approver={screen.cookie}; HttpOnly; SameSite=Strict; Path=/"
                    self.redirect({"Set-Cookie": cookie})
                else:
                    self.page(403, "<h1>This link was already used</h1>")
            elif url.path != "/":
                self.page(404, "<h1>Not found</h1>")
            elif approver := self.signed_in():
                self.show(approver)

        def do_POST(self) -> None:
            if not self.is_local():
                return self.page(403, "<h1>Unknown host</h1>")
            if not (approver := self.signed_in()):
                return None
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = -1
            if self.path != "/decide" or not 0 <= size <= MAX_BODY:
                return self.page(400, "<h1>Bad request</h1>")
            sent = parse_qs(self.rfile.read(size).decode("utf-8", "replace"))
            form = {name: values[0] for name, values in sent.items()}
            # Stops another website from submitting this form in the approver's name.
            if not same(form.get("form_token", ""), screen.form_token):
                return self.page(403, "<h1>Reload the page and try again</h1>")
            note = form.get("note", "").strip()[:500]
            message = screen.decide(approver, form.get("id", ""), form.get("choice", ""), note)
            return self.show(approver, message)

        def show(self, approver: Principal, message: str = "") -> None:
            waiting = screen.wait_for(screen.gateway.pending_approvals(approver.tenant))
            self.page(200, render(screen, approver, waiting, message))

        def is_local(self) -> bool:
            """Refuse other host names, so a website cannot point its own name at this server."""
            assert isinstance(self.server, ThreadingHTTPServer)
            port = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def signed_in(self) -> Principal | None:
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get("approver")
            except CookieError:
                cookie = None
            approver = screen.approver(cookie.value if cookie else "")
            if approver is None:
                self.page(403, "<h1>Open the link printed in the terminal</h1>")
            return approver

        def redirect(self, headers: dict[str, str]) -> None:
            self.send_response(303)
            for name, value in {"Location": "/", "Cache-Control": "no-store", **headers}.items():
                self.send_header(name, value)
            self.end_headers()

        def page(self, status: int, body: str) -> None:
            nonce = secrets.token_urlsafe(16)
            html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Approvals</title>
<style nonce="{nonce}">{STYLE}</style></head><body>{body}</body></html>""".encode()
            policy = f"default-src 'none'; style-src 'nonce-{nonce}'; form-action 'self'"
            headers = {
                "Content-Type": "text/html; charset=utf-8",
                "Content-Length": str(len(html)),
                "Content-Security-Policy": f"{policy}; base-uri 'none'; frame-ancestors 'none'",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            }
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format: str, *args: Any) -> None:
            """Stay quiet: the login link would end up in the log."""

    return Handler


# -- The demo: two agents that need a person ----------------------------------------------------


async def ask(amount_pence: int) -> tuple[Session, str]:
    """An agent asks for a refund, which now waits."""
    session = gateway.session(USER, AGENT)
    arguments = {"order_id": "A-100", "amount_pence": amount_pence}
    result = await session.call("refund_order", arguments)
    assert result.approval_id is not None
    return session, result.approval_id


async def carry_on(session: Session, approval_id: str) -> None:
    """The agent waits for the decision, then continues."""
    while True:
        request = await gateway.store.get_approval(approval_id)
        if request is None or request.status != "pending" or request.expires_at <= time.time():
            break
        await asyncio.sleep(0.5)
    outcome = await session.resume(approval_id)
    asked = title(request) if request else approval_id
    print(f"{asked}. The agent got: {outcome.to_model_text()}")


async def main(port: int) -> None:
    waiting = [await ask(2_500), await ask(1_000)]
    screen = Screen(gateway, MANAGER, asyncio.get_running_loop())
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(screen))
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_port}"
    print(f"Open {address}/login?token={screen.link_token}", flush=True)
    await asyncio.gather(*(carry_on(*w) for w in waiting))
    print("Both agents are done.", flush=True)
    server.shutdown()


if __name__ == "__main__":
    try:
        asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 8000))
    except KeyboardInterrupt:
        print("\nStopped.")
