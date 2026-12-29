"""Tests for the portal client, against a scripted fake HTTP session."""

import io
import json
import zipfile
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from urllib.parse import urlencode

import aiohttp
import pytest
from euda_api.brands import BRANDS
from euda_api.client import BASE_URL, EudaClient, find_vins, unzip_json
from euda_api.dataset import DatasetFile
from euda_api.exception import (
    EudaActionRequiredError,
    EudaAuthError,
    EudaError,
    EudaNoDataError,
)

from tests.test_login import (
    AUTH0_CAPTCHA_PAGE,
    AUTH0_EMAIL_PAGE,
    AUTH0_PAGE,
    AUTH0_PASSWORD_PAGE,
    AUTH0_WRONG_PASSWORD_PAGE,
    EMAIL_PAGE,
    PASSWORD_PAGE,
)

VIN = "WVWZZZE1ZTEST0001"
SIGNIN_URL = "https://identity.vwgroup.io/signin-service/v1/abc@apps/login"


@dataclass
class FakeResponse:
    status: int = 200
    body: bytes | str = b""
    url: str = BASE_URL
    headers: dict = field(default_factory=dict)
    cookies: SimpleCookie = field(default_factory=SimpleCookie)

    async def __aenter__(self):  # noqa: D105
        return self

    async def __aexit__(self, *exc):  # noqa: D105
        return False

    async def text(self):
        return self.body.decode() if isinstance(self.body, bytes) else self.body

    async def read(self):
        return self.body.encode() if isinstance(self.body, str) else self.body


def json_response(payload, status=200):
    return FakeResponse(status=status, body=json.dumps(payload))


@dataclass
class FakeSession:
    """Answers requests from per-path queues; the last answer repeats."""

    routes: dict[str, list] = field(default_factory=dict)
    calls: list[tuple[str, str, dict]] = field(default_factory=list)

    def __post_init__(self):
        """Default to a direct redirect to the original identity provider."""
        self.add(
            "/services/redirect/authentication",
            FakeResponse(
                status=302,
                headers={"Location": "https://identity.vwgroup.io/oidc/v1/authorize"},
            ),
        )

    def add(self, key, *responses):
        self.routes.setdefault(key, []).extend(responses)

    def _answer(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        for key, queue in self.routes.items():
            if key in url:
                answer = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(answer, Exception):
                    raise answer
                return answer
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, **kwargs):
        return self._answer("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, **kwargs)


def logged_in_session(landing=f"{BASE_URL}/de/en/home.html"):
    session = FakeSession()
    session.add("oidc/v1/authorize", FakeResponse(body=EMAIL_PAGE, url=SIGNIN_URL))
    session.add(
        "login/identifier",
        FakeResponse(body=PASSWORD_PAGE, url=f"{SIGNIN_URL}/authenticate?relayState=r"),
    )
    session.add(
        "login/authenticate",
        FakeResponse(url=landing, cookies=SimpleCookie("access_token=example")),
    )
    return session


def make_client(session):
    return EudaClient(session, BRANDS["skoda"], "owner@example.com", "secret")


def zipped(document, name="dataset.json"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, json.dumps(document))
    return buffer.getvalue()


async def test_login_posts_credentials_and_lands_on_portal():
    session = logged_in_session()
    session.add(f"{BASE_URL}/", FakeResponse())
    client = make_client(session)

    await client.login()

    posts = [call for call in session.calls if call[0] == "POST"]
    assert posts[0][2]["data"]["email"] == "owner@example.com"
    # The password step posts to the clean URL, without the relayState query.
    assert posts[1][1] == f"{SIGNIN_URL}/authenticate"
    assert posts[1][2]["data"]["password"] == "secret"
    assert posts[1][2]["data"]["hmac"] == "hmac-2"


START = "/services/redirect/authentication"
GROUP = "https://group.identity.vwgroup.io"
CALLBACK = f"{BASE_URL}/services/callbacklogin"


@pytest.mark.parametrize("brand", BRANDS.values())
async def test_portal_starts_login_for_brand(brand):
    session = _auth0_session(url=f"{GROUP}/u/login?state=test")
    authorize = f"{GROUP}/authorize?nonce=example&state=a%2Bb"
    wrapper = "/content/euda/de/en/redirect.html?" + urlencode({"redirect": authorize})
    session.routes[START] = [FakeResponse(302, headers={"Location": wrapper})]
    session.add(
        "/authorize?",
        FakeResponse(302, url=authorize, headers={"Location": "/u/login?state=test"}),
    )
    session.routes["/u/login"] = [
        FakeResponse(body=AUTH0_PAGE, url=f"{GROUP}/u/login?state=test"),
        FakeResponse(302, url=f"{GROUP}/u/login", headers={"Location": CALLBACK}),
    ]
    session.routes[f"{BASE_URL}/"] = [
        FakeResponse(),
        FakeResponse(302, url=CALLBACK, cookies=SimpleCookie("access_token=example")),
    ]
    client = EudaClient(session, brand, "owner@example.com", "secret")
    await client.login()
    _, url, options = session.calls[1]
    assert url == f"{BASE_URL}{START}?brand={brand.state}&method=login"
    assert options["headers"]["Referer"] == f"{BASE_URL}/de/en/login.html"
    assert session.calls[2][1] == authorize
    assert all(not call[2]["allow_redirects"] for call in session.calls[1:])
    assert _posts(session)[0][1].startswith(GROUP)
    assert session.calls[-1][0:2] == ("GET", CALLBACK)
    assert session.calls[-1][2]["data"] is None


@pytest.mark.parametrize(
    "location",
    [
        "",
        "http://identity.vwgroup.io/authorize",
        "https://group.identity.vwgroup.io.evil.example",
        "https://evil.example/?redirect=https://identity.vwgroup.io",
        "/redirect?redirect=https://evil.example/?state=private",
        "/redirect?redirect=https://identity.vwgroup.io&redirect=https://evil.example",
        "https://user@identity.vwgroup.io",
        "https://identity.vwgroup.io:8443",
    ],
)
async def test_untrusted_login_start(location):
    session = logged_in_session()
    session.add(f"{BASE_URL}/", FakeResponse())
    session.routes[START] = [FakeResponse(302, headers={"Location": location})]
    with pytest.raises(EudaError) as err:
        await make_client(session).login()
    assert "private" not in str(err.value)
    assert len(session.calls) == 2


@pytest.mark.parametrize("url,status", [(CALLBACK, 302), (f"{BASE_URL}/home", 200)])
async def test_missing_session_is_retryable(url, status):
    session = _session_landing_on(url, status=status)
    with pytest.raises(EudaError) as err:
        await make_client(session).login()
    assert err.value.is_transient
    assert not isinstance(err.value, EudaAuthError)


async def test_login_start_rate_limit():
    session = logged_in_session()
    session.add(f"{BASE_URL}/", FakeResponse())
    session.routes[START] = [FakeResponse(429)]
    with pytest.raises(EudaError) as err:
        await make_client(session).login()
    assert err.value.status == 429 and err.value.is_transient
    assert not _posts(session)


async def test_password_redirect_cannot_forward_credentials():
    session = _auth0_session(
        FakeResponse(
            307,
            url=AUTH0_URL,
            headers={"Location": "https://evil.example/?state=private"},
        )
    )
    with pytest.raises(EudaError, match="Unexpected") as err:
        await _seat_client(session).login()
    assert "private" not in str(err.value)
    assert len(_posts(session)) == 1
    assert all("evil.example" not in call[1] for call in session.calls)


async def test_wrong_password_raises_auth_error():
    session = logged_in_session(landing=f"{SIGNIN_URL}/authenticate?error=x")
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaAuthError):
        await make_client(session).login()


async def test_identity_outage_is_transient_not_auth():
    session = FakeSession()
    session.add(f"{BASE_URL}/", FakeResponse())
    session.add("oidc/v1/authorize", FakeResponse(status=503, url=SIGNIN_URL))
    with pytest.raises(EudaError) as info:
        await make_client(session).login()
    assert not isinstance(info.value, EudaAuthError)
    assert info.value.is_transient


async def test_network_error_during_login():
    session = FakeSession()
    session.add(f"{BASE_URL}/", FakeResponse())
    session.add("oidc/v1/authorize", aiohttp.ClientConnectionError("boom"))
    with pytest.raises(EudaError):
        await make_client(session).login()


async def test_list_vehicles_with_nicknames():
    session = logged_in_session()
    session.add("consent/me/vehicles", json_response({"vehicles": [{"vin": VIN}]}))
    session.add("relations/", json_response({"relation": {"vehicleNickname": "Enyaq"}}))
    session.add(f"{BASE_URL}/", FakeResponse())

    assert await make_client(session).list_vehicles() == {VIN: "Enyaq"}
    relation_call = next(c for c in session.calls if "relations/" in c[1])
    assert relation_call[2]["headers"]["traceid"].startswith("vehicle-relation-fetch-")


async def test_expired_session_signs_in_again():
    session = logged_in_session()
    session.add(
        "metadata/partial",
        FakeResponse(status=401),
        json_response({"Identifier": "req-1"}),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    client = make_client(session)

    assert await client.get_request_identifier(VIN) == "req-1"
    authorizations = [c for c in session.calls if "oidc/v1/authorize" in c[1]]
    assert len(authorizations) == 2


async def test_missing_data_request():
    session = logged_in_session()
    session.add("metadata/partial", FakeResponse(status=404))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaNoDataError):
        await make_client(session).get_request_identifier(VIN)


async def test_list_and_download_dataset():
    session = logged_in_session()
    session.add(
        "/list",
        json_response([{"name": "a.zip", "createdOn": "2026-09-20T10:00:00Z"}]),
    )
    session.add(
        "/download",
        FakeResponse(body=zipped({"vin": VIN, "Data": [{"key": "k", "value": "1"}]})),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    client = make_client(session)

    files = await client.list_datasets(VIN, "req-1")
    dataset = await client.download_dataset(VIN, "req-1", files[0])

    assert dataset.vin == VIN
    download = next(c for c in session.calls if "/download" in c[1])
    assert download[2]["headers"]["filename"] == "a.zip"
    assert download[2]["headers"]["type"] == "partial"


async def test_listing_before_first_delivery_is_empty():
    session = logged_in_session()
    session.add("/list", FakeResponse(status=404))
    session.add(f"{BASE_URL}/", FakeResponse())
    assert await make_client(session).list_datasets(VIN, "req-1") == []


@pytest.mark.parametrize("step", [START, "oidc/v1/authorize", "login/authenticate"])
@pytest.mark.parametrize("call", ["list_datasets", "get_request_identifier"])
async def test_sign_in_404_is_not_mistaken_for_no_data(step, call):
    session = logged_in_session()
    session.routes[step] = [FakeResponse(status=404, url=SIGNIN_URL)]
    session.add("/list", json_response([]))
    session.add("metadata/partial", json_response({"Identifier": "req-1"}))
    session.add(f"{BASE_URL}/", FakeResponse())
    client = make_client(session)
    args = (VIN, "req-1") if call == "list_datasets" else (VIN,)
    with pytest.raises(EudaError, match="HTTP 404") as info:
        await getattr(client, call)(*args)
    assert not isinstance(info.value, EudaNoDataError)
    assert info.value.status is None
    assert info.value.is_transient


async def test_listing_server_error_is_raised():
    session = logged_in_session()
    session.add("/list", FakeResponse(status=500))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).list_datasets(VIN, "req-1")
    assert info.value.status == 500


async def test_placeholder_file_is_not_downloaded():
    client = make_client(FakeSession())
    with pytest.raises(EudaNoDataError):
        await client.download_dataset(
            VIN, "req-1", DatasetFile("x_no_content_found.zip", None)
        )


def test_unzip_json_errors():
    for raw in (b"not a zip", zipped({}, name="readme.txt"), zipped([1, 2])):
        with pytest.raises(EudaError) as info:
            unzip_json(raw)
        # A file the portal cannot serve properly is not fixed by retrying it.
        assert not info.value.is_transient


def test_find_vins_walks_any_shape():
    payload = {"data": [{"vehicle": {"vin": VIN.lower()}}, {"vin": "short"}]}
    assert find_vins(payload) == [VIN]


def _session_landing_on(landing, *, status=200, body=""):
    session = logged_in_session()
    session.routes["login/authenticate"] = [
        FakeResponse(status=status, body=body, url=landing)
    ]
    session.add(f"{BASE_URL}/", FakeResponse())
    return session


async def test_changed_signin_page_is_not_an_auth_error():
    session = FakeSession()
    session.add(f"{BASE_URL}/", FakeResponse())
    session.add(
        "oidc/v1/authorize",
        FakeResponse(body="<html>Maintenance</html>", url=SIGNIN_URL),
    )
    with pytest.raises(EudaError) as info:
        await make_client(session).login()
    assert not isinstance(info.value, EudaAuthError)


async def test_missing_password_form():
    session = logged_in_session()
    session.routes["login/identifier"] = [
        FakeResponse(body="<html></html>", url=SIGNIN_URL)
    ]
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).login()
    assert not isinstance(info.value, EudaAuthError)

    session = logged_in_session()
    session.routes["login/identifier"] = [
        FakeResponse(
            url=SIGNIN_URL,
            body='<script>templateModel: {"error": "account.unknown"}</script>',
        )
    ]
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaAuthError, match="account.unknown"):
        await make_client(session).login()


async def test_terms_to_accept_need_a_browser():
    session = _session_landing_on(
        "https://identity.vwgroup.io/signin-service/v1/abc@apps/terms-and-conditions"
        "?relayState=secret-token"
    )
    with pytest.raises(EudaActionRequiredError) as info:
        await make_client(session).login()
    # The query can carry one-time tokens and is never repeated.
    assert "secret-token" not in str(info.value)


async def test_identity_error_page_is_not_an_auth_error():
    session = _session_landing_on("https://identity.vwgroup.io/error?code=x")
    with pytest.raises(EudaError) as info:
        await make_client(session).login()
    assert not isinstance(info.value, EudaAuthError)


async def test_error_on_landing_page_is_an_auth_error():
    session = _session_landing_on(
        f"{SIGNIN_URL}/authenticate",
        body='<script>templateModel: {"error": "login.errors.password_invalid"}'
        "</script>",
    )
    with pytest.raises(EudaAuthError, match="password_invalid"):
        await make_client(session).login()


async def test_rejected_password_status_is_an_auth_error():
    session = _session_landing_on(f"{SIGNIN_URL}/authenticate", status=401)
    with pytest.raises(EudaAuthError):
        await make_client(session).login()


async def test_identity_outage_at_password_step_is_transient():
    session = _session_landing_on(f"{SIGNIN_URL}/authenticate", status=502)
    with pytest.raises(EudaError) as info:
        await make_client(session).login()
    assert info.value.is_transient
    assert not isinstance(info.value, EudaAuthError)


async def test_credentials_only_go_to_the_identity_provider():
    session = logged_in_session()
    session.routes["oidc/v1/authorize"] = [
        FakeResponse(
            body=EMAIL_PAGE.replace(
                "/signin-service/v1/abc@apps/login/identifier",
                "https://attacker.example/collect",
            ),
            url=SIGNIN_URL,
        )
    ]
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError, match="attacker.example"):
        await make_client(session).login()
    assert not any(call[0] == "POST" for call in session.calls)


async def test_priming_timeout_does_not_stop_the_login():
    session = logged_in_session()
    session.add(f"{BASE_URL}/", TimeoutError())
    await make_client(session).login()


async def test_forbidden_after_fresh_login_is_not_an_auth_error():
    session = logged_in_session()
    session.add("metadata/partial", FakeResponse(status=403))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).get_request_identifier(VIN)
    assert not isinstance(info.value, EudaAuthError)
    assert info.value.status == 403


@pytest.mark.parametrize("status", [500, 400])
async def test_errors_do_not_reveal_the_vin_or_request(status):
    session = logged_in_session()
    session.add("/list", FakeResponse(status=status))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).list_datasets(VIN, "req-secret")
    assert VIN not in str(info.value)
    assert "req-secret" not in str(info.value)
    assert str(info.value).startswith("Delivery list failed")


async def test_download_errors_do_not_reveal_the_vin():
    session = logged_in_session()
    session.add("/download", FakeResponse(status=500))
    session.add(f"{BASE_URL}/", FakeResponse())
    file = DatasetFile(f"20260920100000_{VIN}.zip", None)
    with pytest.raises(EudaError) as info:
        await make_client(session).download_dataset(VIN, "req-1", file)
    assert VIN not in str(info.value)


async def test_which_errors_are_transient():
    session = logged_in_session()
    session.add("metadata/partial", FakeResponse(body="<html>Maintenance</html>"))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).get_request_identifier(VIN)
    assert info.value.is_transient

    session = logged_in_session()
    session.add("metadata/partial", aiohttp.ClientConnectionError("reset"))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError) as info:
        await make_client(session).get_request_identifier(VIN)
    assert info.value.is_transient

    assert EudaError("x", status=429).is_transient
    assert not EudaError("x", status=404).is_transient


# -- expired sessions --------------------------------------------------------


def _sign_ins(session):
    return sum("oidc/v1/authorize" in call[1] for call in session.calls)


async def test_session_redirected_to_the_sign_in_page_signs_in_again():
    session = logged_in_session()
    session.add(
        "metadata/partial",
        json_response({"Identifier": "req-1"}),
        FakeResponse(body="<html>Sign in</html>", url=SIGNIN_URL),
        json_response({"Identifier": "req-1"}),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    client = make_client(session)
    await client.get_request_identifier(VIN)
    assert _sign_ins(session) == 1
    assert await client.get_request_identifier(VIN) == "req-1"
    assert _sign_ins(session) == 2


async def test_listing_that_is_not_json_signs_in_again():
    session = logged_in_session()
    session.add(
        "/list",
        FakeResponse(body="<!DOCTYPE html><html></html>"),
        json_response([{"name": "a.zip"}]),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    files = await make_client(session).list_datasets(VIN, "req-1")
    assert [file.name for file in files] == ["a.zip"]
    assert _sign_ins(session) == 2


async def test_download_that_is_not_a_zip_signs_in_again():
    session = logged_in_session()
    session.add(
        "/download",
        FakeResponse(body="<html></html>", url=SIGNIN_URL),
        FakeResponse(body=zipped({"vin": VIN, "Data": []})),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    dataset = await make_client(session).download_dataset(
        VIN, "req-1", DatasetFile("a.zip", None)
    )
    assert dataset.vin == VIN
    assert _sign_ins(session) == 2


async def test_still_on_the_sign_in_page_after_signing_in_is_transient():
    session = logged_in_session()
    session.add("metadata/partial", FakeResponse(body="<html/>", url=SIGNIN_URL))
    session.add(f"{BASE_URL}/", FakeResponse())
    with pytest.raises(EudaError, match="sign-in page") as info:
        await make_client(session).get_request_identifier(VIN)
    assert info.value.is_transient
    assert _sign_ins(session) == 2


# -- Auth0 sign-in (SEAT and CUPRA) ------------------------------------------

AUTH0_URL = "https://identity.vwgroup.io/u/login?state=state-1"
HOME_URL = f"{BASE_URL}/de/en/home.html"


def _auth0_session(*answers, page=AUTH0_PAGE, url=AUTH0_URL):
    session = FakeSession()
    session.add("oidc/v1/authorize", FakeResponse(body=page, url=url))
    session.add(
        "/u/login",
        *(
            answers
            or [
                FakeResponse(url=HOME_URL, cookies=SimpleCookie("access_token=example"))
            ]
        ),
    )
    session.add(f"{BASE_URL}/", FakeResponse())
    return session


def _seat_client(session):
    return EudaClient(session, BRANDS["seat"], " owner@example.com ", "secret")


def _posts(session):
    return [call for call in session.calls if call[0] == "POST"]


async def test_auth0_posts_both_fields_to_the_page():
    session = _auth0_session()
    await _seat_client(session).login()
    ((_method, url, kwargs),) = _posts(session)
    assert url == AUTH0_URL
    assert kwargs["data"] == {
        "state": "state-1",
        "username": "owner@example.com",
        "password": "secret",
        "action": "default",
    }


async def test_auth0_with_a_separate_password_step():
    session = _auth0_session(
        FakeResponse(
            body=AUTH0_PASSWORD_PAGE,
            url="https://identity.vwgroup.io/u/login/password?state=state-1",
        ),
        FakeResponse(url=HOME_URL, cookies=SimpleCookie("access_token=example")),
        page=AUTH0_EMAIL_PAGE,
        url="https://identity.vwgroup.io/u/login/identifier?state=state-1",
    )
    await _seat_client(session).login()
    first, second = (call[2]["data"] for call in _posts(session))
    assert first["username"] == "owner@example.com"
    assert "password" not in first
    assert second["password"] == "secret"


@pytest.mark.parametrize(
    "answer",
    [
        FakeResponse(status=400, body=AUTH0_WRONG_PASSWORD_PAGE, url=AUTH0_URL),
        # The form again, without a reason.
        FakeResponse(body=AUTH0_PAGE, url=AUTH0_URL),
    ],
)
async def test_auth0_wrong_password_is_tried_once(answer):
    session = _auth0_session(answer)
    with pytest.raises(EudaAuthError):
        await _seat_client(session).login()
    assert len(_posts(session)) == 1


async def test_auth0_captcha_needs_a_browser_and_sends_nothing():
    session = _auth0_session(page=AUTH0_CAPTCHA_PAGE)
    with pytest.raises(EudaActionRequiredError):
        await _seat_client(session).login()
    assert not _posts(session)


async def test_auth0_consent_needs_a_browser():
    session = _auth0_session(
        FakeResponse(url="https://identity.vwgroup.io/u/consent?state=secret-token")
    )
    with pytest.raises(EudaActionRequiredError) as info:
        await _seat_client(session).login()
    assert "secret-token" not in str(info.value)


@pytest.mark.parametrize(
    "target", ["https://attacker.example/collect", "http://identity.vwgroup.io/u/login"]
)
async def test_auth0_credentials_only_go_encrypted_to_the_identity_provider(target):
    page = AUTH0_PAGE.replace('method="POST"', f'method="POST" action="{target}"')
    session = _auth0_session(page=page)
    with pytest.raises(EudaError, match="Refusing"):
        await _seat_client(session).login()
    assert not _posts(session)
