"""Read-only HTTPS for source connectors, with the server's certificate pinned when it is self-signed.

Only GET requests reach a linked system, on its own host and under the address it was linked at. The one
exception is a fixed sign-in some APIs require before reading (``vcenter``: POST /api/session with the user's
read-only account), which a recipe cannot change. Redirects are not followed. The credential is sent only in the
way the link's ``auth`` says, and never appears in an error.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import socket
import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus, unquote, urlencode, urljoin, urlsplit

TIMEOUT_SECONDS = 20
MAX_RESPONSE_BYTES = 30 * 1024 * 1024
_LOCAL = {"127.0.0.1", "localhost", "::1"}
AUTH_TYPES = ("none", "header", "bearer", "basic", "query", "vcenter")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,60}$")
_FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "upgrade"}


class SourceError(RuntimeError):
    """A source could not be read; the message is safe to show (it never holds a credential)."""


def _parts(url: str) -> tuple[str, str, int, str]:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise SourceError("Give the source's address as https://host or https://host:port.")
    if parts.scheme == "http" and parts.hostname not in _LOCAL:
        raise SourceError("Only https addresses are read, so the credential never crosses the network in clear text.")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname, port, parts.path.rstrip("/")


def auth_spec(value: Any) -> dict[str, Any]:
    """How a link signs in, checked: none, header {name, prefix}, bearer, basic, query {name}, or vcenter."""

    if value is None:
        return {"type": "none"}
    if isinstance(value, str):
        value = {"type": value}
    if not isinstance(value, dict) or value.get("type") not in AUTH_TYPES:
        raise SourceError(f"auth must be one of {', '.join(AUTH_TYPES)}, such as {{\"type\": \"header\", "
                          "\"name\": \"X-Auth-Token\"}.")
    kind = value["type"]
    if set(value) - {"type", "name", "prefix"}:
        raise SourceError("auth takes only type, name and prefix.")
    found: dict[str, Any] = {"type": kind}
    if kind in ("header", "query"):
        name = value.get("name")
        if not isinstance(name, str) or not _HEADER_NAME.match(name) or name.casefold() in _FORBIDDEN_HEADERS:
            raise SourceError(f"auth {kind} needs a name, such as X-Auth-Token or key.")
        found["name"] = name
    if kind == "header":
        prefix = value.get("prefix", "")
        if not isinstance(prefix, str) or len(prefix) > 20 or "\n" in prefix or "\r" in prefix:
            raise SourceError("auth prefix must be short text, such as \"Token \".")
        found["prefix"] = prefix
    return found


def certificate_fingerprint(url: str) -> tuple[str, bool]:
    """The SHA-256 fingerprint of the certificate ``url`` presents, and whether this computer already trusts it."""

    scheme, host, port, _ = _parts(url)
    if scheme != "https":
        return "", True
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_SECONDS) as raw:
            with ssl.create_default_context().wrap_socket(raw, server_hostname=host):
                trusted = True
    except ssl.SSLCertVerificationError:
        trusted = False
    except OSError as exc:
        raise SourceError(f"Could not reach {host}:{port}: {exc.__class__.__name__}.") from None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_SECONDS) as raw:
            with context.wrap_socket(raw, server_hostname=host) as wrapped:
                der = wrapped.getpeercert(binary_form=True) or b""
    except OSError as exc:
        raise SourceError(f"Could not read the certificate of {host}:{port}: {exc.__class__.__name__}.") from None
    return hashlib.sha256(der).hexdigest(), trusted


@dataclass
class Response:
    status: int
    content_type: str
    body: bytes
    link_next: str = ""


def _link_next(header: str) -> str:
    for part in header.split(","):
        if re.search(r'rel\s*=\s*"?next"?', part):
            found = re.search(r"<([^>]+)>", part)
            if found:
                return found.group(1)
    return ""


def secret_parts(secret: str, auth_type: str) -> list[str]:
    """What must never appear in an answer: the credential, and for user:password sign-in the password alone
    (when it is long enough not to match by chance)."""

    if not secret:
        return []
    parts = [secret]
    if auth_type in ("basic", "vcenter") and ":" in secret:
        after_colon = secret.split(":", 1)[1]
        if len(after_colon) >= 6:
            parts.append(after_colon)
    return parts


def echoed(text: str, secrets: list[str]) -> bool:
    """Whether text carries any of the secrets, plainly or JSON-escaped, URL-quoted, base64-encoded or as an HTML
    entity (decoded JSON is searched too, so a \\u escape cannot hide one)."""

    import html

    decoded = [text, html.unescape(text), unquote(text)]
    try:
        value = json.loads(text)
        decoded.append(json.dumps(value, ensure_ascii=False))
        decoded.extend(_strings(value))
    except ValueError:
        pass
    for secret in secrets:
        if not secret:
            continue
        forms = {secret, json.dumps(secret)[1:-1], quote(secret, safe=""), quote_plus(secret),
                 base64.b64encode(secret.encode("utf-8")).decode("ascii")}
        if any(form and form in body_text for form in forms for body_text in decoded):
            return True
    return False


def _strings(value: Any) -> list[str]:
    """Every string in a decoded JSON value, keys included."""

    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, entry in value.items() for text in [str(key), *_strings(entry)]]
    if isinstance(value, list):
        return [text for entry in value for text in _strings(entry)]
    return []


class HttpClient:
    """Requests to one server. With ``fingerprint`` the certificate must be exactly that one (a self-signed
    certificate the user accepted); without it, it must be trusted by this computer."""

    def __init__(self, url: str, *, auth: dict[str, Any] | None = None, secret: str = "", fingerprint: str = "",
                 headers: dict[str, str] | None = None, timeout: float = TIMEOUT_SECONDS):
        self.scheme, self.host, self.port, self.base = _parts(url)
        self.auth = auth_spec(auth)
        self.secret = secret
        self.headers = {"User-Agent": "KnowItAll2-source", **(headers or {})}
        self.fingerprint = fingerprint.lower().replace(":", "")
        self.timeout = timeout
        self.query: dict[str, str] = {}
        self.signed_in = False
        self.session_secrets: list[str] = []
        kind = self.auth["type"]
        if kind != "none" and not secret:
            raise SourceError("This link signs in, and no credential is set.")
        if kind == "header":
            self.headers[self.auth["name"]] = self.auth.get("prefix", "") + secret
        elif kind == "bearer":
            self.headers["Authorization"] = "Bearer " + secret
        elif kind == "basic":
            self.headers["Authorization"] = "Basic " + base64.b64encode(secret.encode("utf-8")).decode("ascii")
        elif kind == "query":
            self.query[self.auth["name"]] = secret

    def _connection(self) -> http.client.HTTPConnection:
        if self.scheme == "http":
            return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        context = ssl.create_default_context()
        if self.fingerprint:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=context)

    def _full(self, path: str) -> str:
        return path if path.startswith(self.base + "/") or (self.base and path == self.base) else self.base + path

    def _scoped(self, path: str) -> str:
        """``path`` if, decoded, it stays on the linked address; anything that climbs out is refused."""

        part = path.split("?", 1)[0]
        segments = unquote(part).replace("\\", "/").split("/")
        if any(segment in (".", "..") for segment in segments):
            raise SourceError("A request would climb out of the linked address; it is not sent.")
        if self.base and part != self.base and not part.startswith(self.base + "/"):
            raise SourceError("A request would leave the linked address; it is not sent.")
        return path

    def check_target(self, target: str, *, current: str = "") -> str:
        """A next-page link as a path on this server under the linked address, resolved against the request it
        came from (``?page=2`` keeps that request's path); anything else is refused."""

        if target.startswith(("http://", "https://")):
            parts = urlsplit(target)
            if (parts.scheme, (parts.hostname or "").casefold(), parts.port or (443 if parts.scheme == "https" else 80)) \
                    != (self.scheme, self.host.casefold(), self.port):
                raise SourceError("A next-page link points to another server; it is not followed.")
            path = parts.path + ("?" + parts.query if parts.query else "")
        elif target.startswith("/"):
            path = target
        else:
            path = urljoin(self._full(current or "/"), target)
        try:
            return self._scoped(path)
        except SourceError:
            raise SourceError("A next-page link leaves the linked address; it is not followed.") from None

    def _send(self, method: str, target: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        connection = self._connection()
        try:
            connection.connect()
            if self.fingerprint and self.scheme == "https":
                der = connection.sock.getpeercert(binary_form=True) or b""
                if hashlib.sha256(der).hexdigest() != self.fingerprint:
                    raise SourceError(f"{self.host} presented a different certificate than the one accepted when it "
                                      "was linked. Check the server, then link it again to accept the new one.")
            connection.request(method, target, headers=headers)
            response = connection.getresponse()
            body = response.read(MAX_RESPONSE_BYTES + 1)
            found = {key.casefold(): value for key, value in response.getheaders()}
        except ssl.SSLCertVerificationError:
            raise SourceError(f"{self.host}'s certificate is not trusted by this computer.") from None
        except (OSError, http.client.HTTPException) as exc:
            raise SourceError(f"Could not read {self.host}: {exc.__class__.__name__}.") from None
        finally:
            connection.close()
        if len(body) > MAX_RESPONSE_BYTES:
            raise SourceError(f"{self.host} sent more than {MAX_RESPONSE_BYTES // (1024 * 1024)} MB.")
        return response.status, found, body

    def _sign_in(self) -> None:
        """vCenter's fixed sign-in: POST /api/session (or the older /rest/com/vmware/cis/session) with the
        read-only account; the session id it returns is sent with each read."""

        login = {"Authorization": "Basic " + base64.b64encode(self.secret.encode("utf-8")).decode("ascii"),
                 **{key: value for key, value in self.headers.items() if key != "Authorization"}}
        for path, read in (("/api/session", lambda data: data),
                           ("/rest/com/vmware/cis/session", lambda data: (data or {}).get("value"))):
            status, _, body = self._send("POST", self.base + path, login)
            if status in (401, 403):
                raise SourceError(f"{self.host} refused the account; check the credential "
                                  "(typed as user:password).")
            if 200 <= status < 300:
                try:
                    session = read(json.loads(body.decode("utf-8")))
                except (UnicodeDecodeError, ValueError, AttributeError):
                    session = None
                if isinstance(session, str) and session:
                    self.headers["vmware-api-session-id"] = session
                    self.session_secrets.append(session)
                    self.signed_in = True
                    self.session_path = path   # closed where it was opened (``close``)
                    return
        raise SourceError(f"{self.host} did not open a session; is it a vCenter Server?")

    def close(self) -> None:
        """Ask vCenter to close the session the sign-in opened (DELETE where it was opened, the one change it
        makes besides opening it). Briefly and only once, and not certain: a worker stopped at its deadline cannot
        ask, and a session not closed ends when vCenter's idle timeout does."""

        if not self.signed_in:
            return
        self.signed_in = False
        self.timeout = min(self.timeout, 5)
        try:
            self._send("DELETE", self.base + getattr(self, "session_path", "/api/session"), self.headers)
        except SourceError:
            pass

    def _refuse_echo(self, body: bytes) -> None:
        """An answer that repeats the credential (or a session it opened), in any of the forms text carries it, is
        not read at all."""

        secrets = [*secret_parts(self.secret, self.auth["type"]), *self.session_secrets]
        if secrets and echoed(body.decode("utf-8", errors="replace"), secrets):
            raise SourceError(f"{self.host}'s answer repeated the credential, so it was not read. Check what "
                              "the request asks for.")

    def fetch(self, path: str, params: dict[str, Any] | None = None) -> Response:
        """One GET of a path on this server (a next-page link's path keeps its own query)."""

        if self.auth["type"] == "vcenter" and not self.signed_in:
            self._sign_in()
        if "?" in path or path.startswith(("http://", "https://")):
            path = self.check_target(path)
            target = path + ("&" + urlencode(self.query) if self.query else "")
        else:
            path = self._scoped(self._full(path))
            query = {**(params or {}), **self.query}
            target = path + ("?" + urlencode(query) if query else "")
        status, headers, body = self._send("GET", target, self.headers)
        self._refuse_echo(body)
        self._refuse_echo("\n".join(headers.values()).encode("utf-8", errors="replace"))
        if 300 <= status < 400:
            raise SourceError(f"{self.host} redirected the request for {path.split('?')[0]}; redirects are not "
                              "followed. Use the address it redirects to.")
        if status in (401, 403):
            raise SourceError(f"{self.host} refused the credential ({status}) for {path.split('?')[0]}. Check that "
                              "the account can read it.")
        return Response(status, headers.get("content-type", ""), body, _link_next(headers.get("link", "")))


class JsonClient(HttpClient):
    """JSON GETs, for connectors written in code (LibreNMS)."""

    def __init__(self, url: str, *, headers: dict[str, str], fingerprint: str = "", timeout: float = TIMEOUT_SECONDS,
                 secret: str = ""):
        super().__init__(url, fingerprint=fingerprint, headers={"Accept": "application/json", **headers},
                         timeout=timeout)
        self.secret = secret   # sent in a header the connector set; kept to refuse an answer that repeats it

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        """The status and decoded JSON of one GET; an error status is returned, not raised."""

        target = self.base + path + ("?" + urlencode(params) if params else "")
        status, _, body = self._send("GET", target, self.headers)
        self._refuse_echo(body)
        try:
            data = json.loads(body.decode("utf-8")) if body else None
        except (UnicodeDecodeError, ValueError):
            data = None
        return status, data
