"""Client for the VW Group EU Data Act portal.

The portal has no public API. Its web front end talks to ``/proxy_api/...``
endpoints on the portal host, authenticated by the session cookies set when
the VW Group identity provider redirects back after sign-in. This client
replays that browser flow, so the ``aiohttp`` session it is given must have a
cookie jar of its own -- never share one between accounts.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import aiohttp

from .brands import Brand
from .dataset import Dataset, DatasetFile
from .exception import (
    EudaActionRequiredError,
    EudaAuthError,
    EudaError,
    EudaNoDataError,
)
from .login import (
    LoginForm,
    login_error,
    parse_login_form,
    parse_universal_login_problem,
)

_LOGGER = logging.getLogger(__name__)

#: In December 2026 the portal moved here from
#: eu-data-act.drivesomethinggreater.com. The old host only answers with HTTP
#: 301, and maps ``/proxy_api/...`` paths to pages that do not exist, so it
#: cannot be used even by following its redirects.
BASE_URL = "https://eu-data-act.vwgroup-datahub.com"
IDENTITY_HOSTS = frozenset({"identity.vwgroup.io", "group.identity.vwgroup.io"})
_PORTAL_HOST = urlparse(BASE_URL).netloc
_REDIRECTS = {301, 302, 303, 307, 308}

_VEHICLES_PATH = "/proxy_api/consent/me/vehicles"
_RELATION_PATH = "/proxy_api/vum/v2/users/me/relations/{vin}"
_METADATA_PATH = "/proxy_api/euda-apim/datarequest/vehicles/{vin}/metadata/partial"
_LIST_PATH = "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/list"
_DOWNLOAD_PATH = (
    "/proxy_api/euda-apim/datadelivery/vehicles/{vin}/{identifier}/download"
)

#: The portal's servlets behave differently for clients that do not look like
#: a browser, so the whole flow presents itself as one: Safari on a Mac. In
#: October 2026 the portal's firewall started answering HTTP 406 to the Chrome
#: 148 string used before, which failed every sign-in.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.0 Safari/605.1.15"
)

#: Statuses the identity provider answers with for reasons that have nothing
#: to do with the credentials: a deploy in progress, or rate limiting.
_TRANSIENT_LOGIN_STATUSES = frozenset({404, 429})

#: Path fragments of identity provider pages that interrupt a sign-in with
#: correct credentials, such as updated terms of use to accept.
_ACTION_REQUIRED_MARKERS = ("terms", "consent", "legal", "marketing")

#: The most forms an Auth0 sign-in is followed through: e-mail, password, and
#: one to spare.
_UNIVERSAL_LOGIN_STEPS = 3

_TIMEOUT = aiohttp.ClientTimeout(total=60)


@dataclass(frozen=True, slots=True)
class _Page:
    """A page the sign-in arrived at, after any redirects."""

    url: str
    html: str
    status: int


class EudaClient:
    """An authenticated session with the portal for one account."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        brand: Brand,
        email: str,
        password: str,
    ) -> None:
        """Store the session and credentials; nothing is sent until needed."""
        self._session = session
        self._brand = brand
        # Autofill can add a trailing space, which the sign-in rejects.
        self._email = email.strip()
        self._password = password
        self._logged_in = False

    # -- authentication ----------------------------------------------------

    async def login(self) -> None:
        """Sign in and leave the portal's session cookies in the jar."""
        self._logged_in = False
        try:
            await self._login()
        except aiohttp.ClientError as err:
            raise EudaError(
                f"Network error while signing in: {type(err).__name__}",
                transient=True,
            ) from None
        except TimeoutError as err:
            raise EudaError("Timed out while signing in", transient=True) from err
        self._logged_in = True

    async def _login(self) -> None:
        # Load the portal first, as a browser would: it sets the load balancer
        # and session cookies the login callback later relies on.
        try:
            async with self._get(f"{BASE_URL}/") as resp:
                await resp.read()
        except (aiohttp.ClientError, TimeoutError):
            _LOGGER.debug("Priming request failed; continuing", exc_info=True)

        authorize = await self._start_login()
        async with self._login_response(authorize) as resp:
            signin_url = str(resp.url)
            signin_html = await resp.text()
            signin_status = resp.status
        _raise_for_login_status(signin_status, "sign-in page")

        if is_universal_login(signin_url):
            page = await self._universal_login(
                _Page(signin_url, signin_html, signin_status)
            )
            _check_landing(page.url, page.html, page.status)
            return

        form = parse_login_form(signin_html)
        if not form.is_complete:
            # Nothing has been submitted yet, so this cannot be the
            # credentials: the page has changed or is not the sign-in page.
            raise EudaError(
                "The sign-in page did not contain the expected form "
                f"(fields: {sorted(form.fields)})"
            )
        form.fields["email"] = self._email
        async with self._login_response(
            urljoin(signin_url, form.action or ""), form, referer=signin_url
        ) as resp:
            password_url = str(resp.url)
            password_html = await resp.text()
            _raise_for_login_status(resp.status, "e-mail step")

        form = parse_login_form(password_html)
        if not form.is_complete:
            if error := login_error(password_html):
                raise EudaAuthError(f"The e-mail address was rejected: {error}")
            raise EudaError("The sign-in did not ask for a password")
        form.fields["email"] = self._email
        form.fields["password"] = self._password
        # relayState is already in the body; posting to a URL that repeats it
        # in the query is rejected with HTTP 400.
        target = (
            urljoin(password_url, form.action)
            if form.action
            else password_url.split("?", 1)[0]
        )
        async with self._login_response(target, form, referer=password_url) as resp:
            landing = str(resp.url)
            landing_html = await resp.text()
            status = resp.status
        _raise_for_login_status(status, "password step")
        _check_landing(landing, landing_html, status)

    async def _universal_login(self, page: _Page) -> _Page:
        """Sign in on the identity provider's Auth0 pages (``/u/login``).

        The e-mail and password are asked for on one page or two in a row.
        Each form posts back to its own URL.

        :returns: The page the sign-in ended on.
        """
        password_sent = False
        for _ in range(_UNIVERSAL_LOGIN_STEPS):
            # This also stops at a CAPTCHA, which is for the user to solve in
            # a browser.
            if problem := parse_universal_login_problem(page.html):
                raise problem
            form = parse_login_form(page.html)
            asks_for_email = "username" in form.fields
            asks_for_password = "password" in form.fields
            if "state" not in form.fields or not (asks_for_email or asks_for_password):
                raise EudaError(
                    "The sign-in page did not contain the expected form "
                    f"(fields: {sorted(form.fields)})"
                )
            if asks_for_password and password_sent:
                # The password form rendered again without saying why.
                raise EudaAuthError("Sign-in failed; check the e-mail and password")
            if asks_for_email:
                form.fields["username"] = self._email
            if asks_for_password:
                form.fields["password"] = self._password
                password_sent = True
            # The value of the form's submit button.
            form.fields["action"] = "default"
            target = urljoin(page.url, form.action) if form.action else page.url
            async with self._login_response(target, form, referer=page.url) as resp:
                page = _Page(str(resp.url), await resp.text(), resp.status)
            _raise_for_login_status(
                page.status, "password step" if asks_for_password else "e-mail step"
            )
            if not is_universal_login(page.url):
                return page
        if problem := parse_universal_login_problem(page.html):
            raise problem
        raise EudaError(
            f"Sign-in did not complete after {_UNIVERSAL_LOGIN_STEPS} forms"
        )

    async def _start_login(self) -> str:
        """Let the portal pair its login_nonce cookie with the OIDC request."""
        query = urlencode({"brand": self._brand.state, "method": "login"})
        async with self._session.get(
            f"{BASE_URL}/services/redirect/authentication?{query}",
            headers={
                "User-Agent": USER_AGENT,
                "Referer": f"{BASE_URL}/de/en/login.html",
            },
            allow_redirects=False,
            timeout=_TIMEOUT,
        ) as resp:
            location = resp.headers.get("Location")
            if resp.status not in _REDIRECTS or not location:
                raise _login_failure("Portal did not start sign-in", resp.status)
            # The portal normally wraps the destination in a JavaScript page.
            target = _login_target(BASE_URL, location)
            if urlparse(target).netloc == _PORTAL_HOST:
                urls = parse_qs(urlparse(target).query, keep_blank_values=True)
                redirects = urls.get("redirect", [])
                if len(redirects) != 1:
                    raise EudaError("Missing or ambiguous sign-in redirect")
                target = _login_target(BASE_URL, redirects[0])
            if urlparse(target).netloc not in IDENTITY_HOSTS:
                raise EudaError("Unexpected sign-in destination")
            return target

    # -- portal endpoints --------------------------------------------------

    async def list_vehicles(self) -> dict[str, str | None]:
        """Return the account's vehicles as ``{vin: nickname}``."""
        payload = await self._get_json(
            "Vehicle list", f"{_VEHICLES_PATH}?viewPosition=FRONT_LEFT"
        )
        vehicles: dict[str, str | None] = dict.fromkeys(find_vins(payload))
        for vin in vehicles:
            try:
                relation = await self._get_json(
                    "Vehicle details",
                    _RELATION_PATH.format(vin=vin),
                    # Answered with HTTP 400 unless a trace id is sent.
                    headers={"traceid": f"vehicle-relation-fetch-{uuid.uuid4()}"},
                )
            except EudaError:
                _LOGGER.debug("No nickname for a vehicle", exc_info=True)
                continue
            vehicles[vin] = (relation.get("relation") or {}).get("vehicleNickname")
        return vehicles

    async def get_request_metadata(self, vin: str) -> dict[str, Any]:
        """Return what the portal knows about the vehicle's data request.

        :raises EudaNoDataError: No data request has been set up.
        """
        try:
            metadata = await self._get_json(
                "Data request lookup", _METADATA_PATH.format(vin=vin)
            )
        except EudaError as err:
            if err.status == 404:
                raise EudaNoDataError(
                    "No continuous data request exists for this vehicle", status=404
                ) from err
            raise
        if not isinstance(metadata, dict):
            raise EudaError("The data request details were not understood")
        return metadata

    async def get_request_identifier(self, vin: str) -> str:
        """Return the identifier of the vehicle's continuous data request.

        :raises EudaNoDataError: No data request has been set up.
        """
        metadata = await self.get_request_metadata(vin)
        identifier = metadata.get("Identifier") or metadata.get("identifier")
        if not identifier:
            raise EudaNoDataError("No continuous data request exists for this vehicle")
        return str(identifier)

    async def list_datasets(self, vin: str, identifier: str) -> list[DatasetFile]:
        """Return the rolling list of delivery files for a data request.

        The list is empty until the request has delivered its first file.
        """
        try:
            payload = await self._get_json(
                "Delivery list",
                _LIST_PATH.format(vin=vin, identifier=identifier),
                # Answered with HTTP 500 unless the request type is sent.
                headers={"type": "partial"},
            )
        except EudaError as err:
            # The portal answers 404 until the first delivery exists. An
            # identifier that no longer resolves looks the same, which the
            # caller can rule out by looking the request up again.
            if err.status == 404:
                return []
            raise
        entries = payload if isinstance(payload, list) else payload.get("files") or []
        return [DatasetFile.from_json(e) for e in entries if isinstance(e, dict)]

    async def download_dataset(
        self, vin: str, identifier: str, file: DatasetFile
    ) -> Dataset:
        """Download one delivery file and parse the dataset inside it."""
        if not file.has_content:
            raise EudaNoDataError("The delivery file holds no data")
        raw = await self._request_bytes(
            "Dataset download",
            _DOWNLOAD_PATH.format(vin=vin, identifier=identifier),
            headers={"filename": file.name, "type": "partial"},
            allow_zip=True,
        )
        return Dataset.from_json(unzip_json(raw))

    # -- transport ---------------------------------------------------------

    def _get(self, url: str, headers: dict[str, str] | None = None) -> Any:
        return self._session.get(
            url, headers={"User-Agent": USER_AGENT, **(headers or {})}, timeout=_TIMEOUT
        )

    @asynccontextmanager
    async def _login_response(
        self, url: str, form: LoginForm | None = None, *, referer: str = ""
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """Check each hop and never replay a credential POST on a redirect."""
        headers = {"User-Agent": USER_AGENT}
        if form is not None:
            target = urlparse(url)
            if target.scheme != "https" or target.netloc not in IDENTITY_HOSTS:
                raise EudaError(f"Refusing to send credentials to {target.hostname}")
            headers["Referer"] = referer
        for _ in range(20):
            request = self._session.post if form else self._session.get
            async with request(
                url,
                data=form.fields if form else None,
                headers=headers,
                timeout=_TIMEOUT,
                allow_redirects=False,
            ) as resp:
                reached = urlparse(str(resp.url))
                portal = reached.netloc == _PORTAL_HOST
                callback = portal and reached.path == "/services/callbacklogin"
                if callback or resp.status not in _REDIRECTS:
                    # Stop at the callback, before the localized home page.
                    # A stale cookie in the jar does not prove sign-in succeeded.
                    if portal and resp.status < 400:
                        cookie = resp.cookies.get("access_token")
                        if not cookie or not cookie.value:
                            raise EudaError(
                                "Portal did not establish a session", transient=True
                            )
                    yield resp
                    return
                url = _login_target(str(resp.url), resp.headers.get("Location", ""))
                form = None
                headers = {"User-Agent": USER_AGENT}
        raise EudaError("Too many sign-in redirects", transient=True)

    async def _request_bytes(
        self,
        what: str,
        path: str,
        headers: dict[str, str] | None = None,
        *,
        allow_zip: bool = False,
    ) -> bytes:
        """GET a portal path, signing in first and once more on expiry.

        :param what: Names the endpoint in error messages, as a capitalised
            phrase such as "Delivery list". Messages must not contain the
            path: it holds the VIN and the request identifier.
        :param allow_zip: Whether a ZIP file is a valid answer, besides JSON.
        """
        if not self._logged_in:
            await self.login()
        url = f"{BASE_URL}{path}"
        try:
            for attempt in range(2):
                async with self._get(url, headers) as resp:
                    url_reached, status = str(resp.url), resp.status
                    body = await resp.read()
                sign = _sign_of_expired_session(
                    url_reached, status, body, allow_zip=allow_zip
                )
                if sign is not None and attempt == 0:
                    _LOGGER.debug("%s %s; signing in again", what, sign)
                    self._logged_in = False
                    await self.login()
                    continue
                if urlparse(url_reached).netloc in IDENTITY_HOSTS:
                    raise EudaError(
                        f"{what} was sent to the sign-in page, even after "
                        "signing in again",
                        transient=True,
                    )
                if status >= 400:
                    # A 401/403 right after a successful sign-in is the
                    # portal refusing access, not a bad password.
                    raise EudaError(f"{what} failed with HTTP {status}", status=status)
                return body
        except aiohttp.ClientError as err:
            raise EudaError(
                f"{what} failed with a network error: {type(err).__name__}",
                transient=True,
            ) from err
        except TimeoutError as err:
            raise EudaError(f"{what} timed out", transient=True) from err
        raise AssertionError("unreachable")  # pragma: no cover

    async def _get_json(
        self, what: str, path: str, headers: dict[str, str] | None = None
    ) -> Any:
        raw = await self._request_bytes(what, path, headers)
        try:
            return json.loads(raw)
        except ValueError as err:
            # Typically a maintenance page served in place of the API.
            raise EudaError(f"{what} did not return JSON", transient=True) from err


def _login_target(base: str, location: str) -> str:
    """Resolve a sign-in redirect without exposing its query on failure."""
    try:
        url = urljoin(base, location)
        parsed = urlparse(url)
    except ValueError:
        raise EudaError("Invalid sign-in redirect") from None
    if (
        not location
        or parsed.scheme != "https"
        or parsed.netloc not in IDENTITY_HOSTS | {_PORTAL_HOST}
    ):
        raise EudaError("Unexpected sign-in redirect")
    return url


def is_universal_login(url: str) -> bool:
    """Whether a URL is one of the identity provider's Auth0 sign-in pages."""
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.netloc in IDENTITY_HOSTS
        and parsed.path.startswith("/u/login")
    )


def _sign_of_expired_session(
    url: str, status: int, body: bytes, *, allow_zip: bool
) -> str | None:
    """Return why an answer looks like the session has expired, if it does.

    Besides 401 and 403, an expired session can be redirected to the identity
    provider's sign-in page, which answers 200 with HTML.
    """
    if status in (401, 403):
        return f"answered HTTP {status}"
    if urlparse(url).netloc in IDENTITY_HOSTS:
        return "was redirected to the identity provider"
    if not 200 <= status < 300 or _looks_like_json(body):
        return None
    if allow_zip and body.startswith(b"PK"):
        return None
    return "answered with something unexpected"


def _looks_like_json(body: bytes) -> bool:
    """Whether data starts like a JSON document, rather than an HTML page."""
    first = body[:64].lstrip()[:1]
    return bool(first) and first in b'{["-0123456789tfn'


def _login_failure(message: str, status: int) -> EudaError:
    """Return a retryable error for a sign-in that failed with an HTTP status.

    A 404 is only named in the message. Signing in happens on the way to
    another request, whose caller takes a 404 status to mean that the portal
    has no data yet.
    """
    return EudaError(
        f"{message} (HTTP {status})",
        status=None if status == 404 else status,
        transient=True,
    )


def _raise_for_login_status(status: int, step: str) -> None:
    """Raise a retryable error when the identity provider itself is failing."""
    if status >= 500 or status in _TRANSIENT_LOGIN_STATUSES:
        raise _login_failure(f"Identity provider failed at the {step}", status)


def _check_landing(landing: str, html: str, status: int) -> None:
    """Decide how a sign-in went from where the password step ended up.

    Only an unambiguous rejection raises :class:`EudaAuthError`, since that
    makes Home Assistant ask for the password again. Anything the password
    cannot fix is a plain :class:`EudaError`.
    """
    url = urlparse(landing)
    # Never include the query in a message: it can hold one-time tokens.
    where = f"{url.hostname}{url.path}"

    if url.scheme == "https" and url.netloc == _PORTAL_HOST and status < 400:
        return  # Back on the portal: signed in.

    if error := login_error(html):
        raise EudaAuthError(f"Sign-in rejected: {error}")
    if url.netloc in IDENTITY_HOSTS:
        if any(marker in url.path.lower() for marker in _ACTION_REQUIRED_MARKERS):
            raise EudaActionRequiredError(
                "The identity provider wants something confirmed before "
                f"signing in (at {where}); sign in once in a browser"
            )
        if "/error" in url.path:
            # A generic error page says nothing about the credentials.
            raise EudaError(f"The identity provider showed an error page ({where})")
        if "signin-service" in url.path and status < 400:
            # The sign-in form rendered again: the password was not accepted.
            raise EudaAuthError("Sign-in failed; check the e-mail and password")
        if status in (400, 401, 403):
            raise EudaAuthError(f"Sign-in rejected (HTTP {status})")
    raise EudaError(f"Sign-in did not complete (ended at {where}, HTTP {status})")


def find_vins(payload: Any) -> list[str]:
    """Collect every VIN in the (undocumented) vehicles response.

    The response is walked rather than indexed so a change in the wrapping
    structure does not lose the vehicles.
    """
    found: dict[str, None] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            vin = node.get("vin") or node.get("vehicleIdentificationNumber")
            if isinstance(vin, str) and len(vin) == 17:
                found.setdefault(vin.upper(), None)
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(payload)
    return list(found)


def unzip_json(raw: bytes) -> dict[str, Any]:
    """Return the JSON document inside a delivery ZIP."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = [n for n in archive.namelist() if n.lower().endswith(".json")]
            if not members:
                raise EudaError("The delivery file contains no JSON document")
            document = json.loads(archive.read(members[0]))
    except (zipfile.BadZipFile, ValueError) as err:
        raise EudaError(
            f"The delivery file could not be read: {type(err).__name__}"
        ) from err
    if not isinstance(document, dict):
        raise EudaError("The delivery file does not contain a dataset")
    return document
