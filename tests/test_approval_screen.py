"""Drives examples/approval_screen.py over HTTP, as a browser and as an attacker would."""

import re
import subprocess
import sys
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

EXAMPLE = Path(__file__).parent.parent / "examples" / "approval_screen.py"


class Browser:
    def __init__(self, link):
        url = urlsplit(link)
        self.address, self.login = url.netloc, f"{url.path}?{url.query}"
        self.cookie = ""

    def send(self, path="/", form=None, **headers):
        connection = HTTPConnection(self.address, timeout=10)
        headers = {"Cookie": self.cookie, **headers}
        body = None
        if form is not None:
            body = urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        connection.request("POST" if form is not None else "GET", path, body, headers)
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        return response, text

    def sign_in(self):
        response, _ = self.send(self.login)
        assert response.status == 303
        self.cookie = response.headers["Set-Cookie"].split(";")[0]


@pytest.fixture
def screen():
    process = subprocess.Popen(
        [sys.executable, str(EXAMPLE), "0"], stdout=subprocess.PIPE, encoding="utf-8"
    )
    try:
        yield process, Browser(process.stdout.readline().split()[1])
    finally:
        process.kill()
        process.communicate()


def fields(page):
    """One (form token, request ID) for each waiting call."""
    return re.findall(
        r'name="form_token" value="([^"]+)">\s*<input[^>]*name="id" value="(\w+)"', page
    )


def test_decisions_reach_the_agents(screen):
    process, browser = screen
    browser.sign_in()
    _, page = browser.send()
    assert "2 waiting for approval" in page
    waiting = fields(page)
    assert len(waiting) == 2
    amounts = re.findall(r"Refund £([\d.]+) on order A-100</h2>", page)

    for (token, request), choice in zip(waiting, ("approve", "reject")):
        form = {"form_token": token, "id": request, "choice": choice, "note": "<b>too much</b>"}
        response, page = browser.send("/decide", form)
        assert response.status == 200
    assert f"Approved: Refund £{amounts[0]}" in page
    assert f"Rejected: Refund £{amounts[1]}" in page

    out, _ = process.communicate(timeout=20)
    assert out.count('"refunded_pence"') == 1
    assert "A person rejected this action. Note: <b>too much</b>" in out
    assert "Both agents are done." in out


def test_only_the_signed_in_person_can_decide(screen):
    _, browser = screen
    assert browser.send()[0].status == 403  # no cookie
    assert browser.send("/login?token=guess")[0].status == 403
    browser.sign_in()
    assert browser.send(browser.login)[0].status == 403  # the link works once
    token, request = fields(browser.send()[1])[0]
    form = {"form_token": token, "id": request, "choice": "approve"}

    # Another website, another host name, no cookie, nonsense: nothing may be decided.
    assert browser.send("/decide", {**form, "form_token": "guess"})[0].status == 403
    assert browser.send("/decide", form, Host="evil.example")[0].status == 403
    assert browser.send("/decide", form, Cookie="approver=guess")[0].status == 403
    assert browser.send("/decide", {**form, "note": "x" * 20_000})[0].status == 400
    assert "Nothing was changed" in browser.send("/decide", {**form, "id": "apr_other"})[1]
    assert "Choose approve or reject" in browser.send("/decide", {**form, "choice": "maybe"})[1]
    assert "2 waiting for approval" in browser.send()[1]

    # A second click cannot undo or repeat a decision.
    browser.send("/decide", {**form, "choice": "reject"})
    assert "Nothing was changed" in browser.send("/decide", form)[1]


def test_text_from_the_model_cannot_deceive(monkeypatch):
    monkeypatch.syspath_prepend(str(EXAMPLE.parent))
    import approval_screen as example

    from llm_toolcall import Approval, Principal

    request = Approval(
        id="apr_1", binding="b", tool="send", principal="sam", tenant="", agent="bot",
        arguments={"to": "</pre><script>alert(1)</script>", "name": "a\u202eb\u200b"},
        task_id="t", call_id="c", reason="r", preview=None, created_at=0, expires_at=0,
    )  # fmt: skip
    page = example.render(
        example.Screen(gateway=None, user=None, loop=None), Principal("alex"), [request], ""
    )
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "\u202e" not in page and "\\u202e" in page and "\\u200b" in page
