"""
The page the callback server answers the browser with (issue #162): a small self-contained HTML page whose one inline
script takes the authorization code and the state out of the address bar, for every answer the server gives.
"""

import base64
import hashlib
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import pytest

from infrahouse_core.aws import aws_sso_login
from infrahouse_core.aws.exceptions import IHAWSException

from .conftest import (
    AUTH_CODE,
    PROFILE_A,
    callback,
    empty_callback,
    error_callback,
    missing_state_callback,
    other_path,
    wrong_state_callback,
)

# Attributes that make a browser load or navigate to something.
URL_ATTRIBUTES = {"src", "href", "srcset", "action", "formaction", "data", "poster", "background", "manifest"}


class PageParser(HTMLParser):
    """Collects what the tests look at in a page: its tags, scripts, styles, text and URL-bearing attributes."""

    def __init__(self, body: str):
        super().__init__(convert_charrefs=True)
        self.tags: List[str] = []
        self.scripts: List[str] = []
        self.styles: List[str] = []
        self.url_attributes: List[Tuple[str, str, Optional[str]]] = []
        self.text: List[str] = []
        self.title = ""
        self._current: Optional[str] = None
        self.feed(body)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self._current = tag
        for name, value in attrs:
            if name in URL_ATTRIBUTES:
                self.url_attributes.append((tag, name, value))
        if tag == "script":
            self.scripts.append("")
        elif tag == "style":
            self.styles.append("")

    def handle_endtag(self, tag):
        self._current = None

    def handle_data(self, data):
        if self._current == "script":
            self.scripts[-1] += data
        elif self._current == "style":
            self.styles[-1] += data
        elif self._current == "title":
            self.title += data
        elif data.strip():
            self.text.append(data.strip())


def csp_directives(header: str) -> Dict[str, str]:
    """``{directive: sources}`` of a Content-Security-Policy header."""
    directives = {}
    for directive in header.split(";"):
        name, _, sources = directive.strip().partition(" ")
        directives[name] = sources.strip()
    return directives


def serve(aws_config, oidc, local_browser, stray) -> Tuple[int, object, str]:
    """
    Send ``stray`` to the callback server, then the approved redirect, and return the stray request's answer:
    ``(status, headers, body)``. The login still completes.
    """
    browser = local_browser([stray, callback()])
    oidc.expect_pkce_login()
    aws_sso_login(aws_config, PROFILE_A)
    browser.join()
    assert len(browser.responses) == 2
    status, body = browser.responses[0]
    return status, browser.headers[0], body


@pytest.fixture
def success_page(aws_config, oidc, browser) -> Tuple[int, object, str]:
    """``(status, headers, body)`` of the page the browser gets after the user approves."""
    oidc.expect_pkce_login()
    aws_sso_login(aws_config, PROFILE_A)
    browser.join()
    [(status, body)] = browser.responses
    return status, browser.headers[0], body


def assert_self_contained_html(headers, body: str) -> PageParser:
    """The answer is HTML with the issue's headers, and the page loads nothing and keeps nothing."""
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"
    assert int(headers["Content-Length"]) == len(body.encode("utf-8"))
    assert csp_directives(headers["Content-Security-Policy"]).keys() == {"default-src", "style-src", "script-src"}
    page = PageParser(body)
    assert body.startswith("<!DOCTYPE html>")
    # Nothing that loads or links anything: no URL attributes, no embedded resources, no CSS imports or url().
    assert not page.url_attributes
    assert not {"link", "img", "iframe", "object", "embed", "source", "audio", "video", "form", "base"} & set(page.tags)
    assert len(page.styles) == 1
    assert "url(" not in page.styles[0] and "@import" not in page.styles[0]
    assert "http:" not in body and "https:" not in body and "//" not in "".join(page.scripts)
    return page


def test_success_page(success_page):
    status, headers, body = success_page

    assert status == 200
    page = assert_self_contained_html(headers, body)
    assert page.title == "Signed in to AWS"
    assert page.text == ["✓", "Signed in to AWS", "You can close this tab and go back to the terminal."]


def test_csp_is_exactly_the_issues_policy(success_page):
    _, headers, body = success_page
    [script] = PageParser(body).scripts
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")

    assert headers["Content-Security-Policy"] == (
        f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'"
    )


def test_csp_hash_is_the_pages_one_script(success_page):
    """The hash in the header is recomputed from the script the page serves, so the two can't drift apart."""
    _, headers, body = success_page
    page = PageParser(body)

    assert len(page.scripts) == 1
    assert page.tags.count("script") == 1
    served_digest = base64.b64encode(hashlib.sha256(page.scripts[0].encode("utf-8")).digest()).decode("ascii")
    assert csp_directives(headers["Content-Security-Policy"])["script-src"] == f"'sha256-{served_digest}'"


def test_csp_hash_does_not_match_another_script(success_page):
    """The unhappy path of the check above: a script that differs by one character has another hash."""
    _, headers, body = success_page
    [script] = PageParser(body).scripts
    changed = script.replace("/oauth/callback", "/oauth/callbacK")
    changed_digest = base64.b64encode(hashlib.sha256(changed.encode("utf-8")).digest()).decode("ascii")

    assert changed != script
    assert csp_directives(headers["Content-Security-Policy"])["script-src"] != f"'sha256-{changed_digest}'"


def test_script_takes_the_code_out_of_the_address_bar(success_page):
    _, _, body = success_page

    assert PageParser(body).scripts == ['history.replaceState(null, "", "/oauth/callback");']


def test_page_does_not_echo_the_request(success_page, browser):
    """The code and the state were in the request; the page holds neither."""
    _, _, body = success_page
    state = parse_qs(urlsplit(browser.authorize_url).query)["state"][0]

    assert AUTH_CODE not in body
    assert state not in body


def test_failure_page(aws_config, oidc, local_browser, success_page):
    browser = local_browser([error_callback("access_denied", "The user denied the request")])
    oidc.expect_pkce_registration()

    with pytest.raises(IHAWSException, match="access_denied"):
        aws_sso_login(aws_config, PROFILE_A)

    browser.join()
    [(status, body)] = browser.responses
    assert status == 200
    page = assert_self_contained_html(browser.headers[0], body)
    assert page.title == "AWS sign-in failed"
    assert "Go back to the terminal" in " ".join(page.text)
    # The error the server sent back is for the terminal, not the page.
    assert "access_denied" not in body and "denied" not in body
    assert_same_style_and_script(success_page, browser.headers[0], body)


def assert_same_style_and_script(success_page, headers, body: str) -> None:
    """A page has the success page's style, its one script, and its CSP."""
    _, success_headers, success_body = success_page
    success, page = PageParser(success_body), PageParser(body)
    assert page.styles == success.styles
    assert page.scripts == success.scripts
    assert headers["Content-Security-Policy"] == success_headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    "stray, status, title",
    [
        (wrong_state_callback(), 400, "Not the sign-in in progress"),
        (missing_state_callback(), 400, "Not the sign-in in progress"),
        (wrong_state_callback(error="access_denied"), 400, "Not the sign-in in progress"),
        (empty_callback(), 400, "Incomplete sign-in response"),
        (other_path("/favicon.ico"), 404, "Not found"),
        (other_path("/oauth/callback/extra?code=x"), 404, "Not found"),
    ],
    ids=["wrong-state", "missing-state", "wrong-state-with-error", "right-state-no-code", "favicon", "longer-path"],
)
def test_rejected_requests_get_the_same_page_style(
    aws_config, oidc, local_browser, success_page, stray, status, title
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Every rejected request gets its status, as before, on a page in the same style; the wait goes on."""
    served_status, headers, body = serve(aws_config, oidc, local_browser, stray)

    assert served_status == status
    page = assert_self_contained_html(headers, body)
    assert page.title == title
    assert "Go back to the terminal" in " ".join(page.text)
    assert AUTH_CODE not in body
    assert_same_style_and_script(success_page, headers, body)
