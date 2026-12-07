"""Tests for parsing the identity provider's sign-in pages."""

import pytest
from euda_api.client import is_universal_login
from euda_api.exception import EudaActionRequiredError, EudaAuthError, EudaError
from euda_api.login import (
    extract_template_model,
    login_error,
    parse_login_form,
    parse_universal_login_problem,
)

EMAIL_PAGE = """
<html><body>
<form id="emailPasswordForm" action="/signin-service/v1/abc@apps/login/identifier"
      method="POST">
  <input type="hidden" name="_csrf" value="csrf-from-input"/>
  <input type="hidden" name="relayState" value="relay-1"/>
  <input type="hidden" name="hmac" value="hmac-1"/>
  <input type="email" name="email"/>
</form>
<form action="/other"><input name="ignored" value="x"/></form>
</body></html>
"""

PASSWORD_PAGE = """
<html><head><script>
window._IDK = {
  templateModel: {"hmac":"hmac-2","relayState":"relay-2",
                  "emailPasswordForm":{"email":"owner@example.com"},
                  "postAction":"login/authenticate","note":"a } in a string"},
  csrf_token: 'csrf-from-js'
};
</script></head><body><div id="root"></div></body></html>
"""

ERROR_PAGE = """
<script>window._IDK = { templateModel: {"error": "login.errors.password_invalid"} };
</script>
"""

USERNAME_INPUT = '<input id="username" type="text" name="username" value=""/>'
PASSWORD_INPUT = '<input id="password" type="password" name="password"/>'

#: The Auth0 sign-in page, as SEAT's and CUPRA's client gets it, cut down. Its
#: scripts mention CAPTCHAs and errors even when neither is shown.
AUTH0_PAGE = f"""
<html><head><script>
var g = c("div[data-captcha-sitekey]"); var e = '<b data-error-code="wrong">';
</script></head>
<body><form class="c1" data-form-primary="true" method="POST">
  <input type="hidden" name="state" value="state-1"/>
  {USERNAME_INPUT}
  {PASSWORD_INPUT}
  <button type="submit" value="default" name="action">Continue</button>
</form></body></html>
"""

#: The same page after a rejected password.
AUTH0_WRONG_PASSWORD_PAGE = AUTH0_PAGE.replace(
    "</form>",
    """
  <span id="error-element-password" data-error-code="wrong-credentials">
    <span class="ulp-input-error-icon" role="img" aria-label="Error"></span>
    Wrong email or password
  </span>
</form>""",
)

#: The two steps of an Auth0 sign-in that asks for the password separately.
AUTH0_EMAIL_PAGE = AUTH0_PAGE.replace(PASSWORD_INPUT, "")
AUTH0_PASSWORD_PAGE = AUTH0_PAGE.replace(
    USERNAME_INPUT, '<input type="hidden" name="username" value="owner@example.com"/>'
)

AUTH0_CAPTCHA_PAGE = AUTH0_PAGE.replace(
    "</form>",
    '<div data-captcha-sitekey="key"><input name="captcha"/></div></form>',
)


def test_email_step_uses_html_inputs_of_first_form_only():
    form = parse_login_form(EMAIL_PAGE)

    assert form.action == "/signin-service/v1/abc@apps/login/identifier"
    assert form.fields == {
        "_csrf": "csrf-from-input",
        "relayState": "relay-1",
        "hmac": "hmac-1",
        "email": "",
    }
    assert form.is_complete


def test_password_step_reads_javascript_state():
    form = parse_login_form(PASSWORD_PAGE)

    assert form.action is None
    assert form.fields == {
        "hmac": "hmac-2",
        "relayState": "relay-2",
        "email": "owner@example.com",
        "_csrf": "csrf-from-js",
    }
    assert form.is_complete


def test_template_model_survives_braces_in_strings():
    assert extract_template_model(PASSWORD_PAGE)["note"] == "a } in a string"


def test_page_without_form_is_incomplete():
    form = parse_login_form("<html>Service unavailable</html>")
    assert not form.is_complete
    assert extract_template_model("templateModel: {broken") == {}


def test_login_error():
    assert login_error(ERROR_PAGE) == "login.errors.password_invalid"
    assert login_error(PASSWORD_PAGE) is None


def test_auth0_page():
    form = parse_login_form(AUTH0_PAGE)
    assert form.action is None
    assert form.fields == {"state": "state-1", "username": "", "password": ""}
    assert parse_universal_login_problem(AUTH0_PAGE) is None


def test_auth0_problems():
    problem = parse_universal_login_problem(AUTH0_WRONG_PASSWORD_PAGE)
    assert isinstance(problem, EudaAuthError)
    assert str(problem) == (
        "Sign-in rejected: Wrong email or password (wrong-credentials)"
    )

    blocked = '<div data-error-code="too-many-failures"><p>Blocked</p></div>'
    for page in (blocked, AUTH0_CAPTCHA_PAGE):
        assert isinstance(parse_universal_login_problem(page), EudaActionRequiredError)

    # An unknown code is not about the credentials.
    unknown = parse_universal_login_problem('<p data-error-code="new">?</p>')
    assert type(unknown) is EudaError


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://identity.vwgroup.io/u/login?state=x", True),
        ("https://identity.vwgroup.io/u/login/password?state=x", True),
        ("https://identity.vwgroup.io/u/consent?state=x", False),
        ("http://identity.vwgroup.io/u/login", False),
        ("https://example.com/u/login", False),
        ("https://identity.vwgroup.io/signin-service/v1/abc@apps/login", False),
    ],
)
def test_auth0_urls(url, expected):
    assert is_universal_login(url) is expected
