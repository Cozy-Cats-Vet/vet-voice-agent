"""Sign-in and tool listing for NectarVet's MCP server.

This is the first half of the MCP connection: it signs in with the agent's own NectarVet account and lists the tools the
server offers. It has no way to call a tool, so it can't read or change records. The PimsClient that would use the
tools is written once the real list has been seen.

How sign-in works:
- The server has no unattended sign-in. A person signs in once in a browser (OAuth authorization code with PKCE),
  and the refresh token from that sign-in then gets new access tokens without anyone present.
- We identify ourselves with a client ID metadata document: client_id is the public https address of
  docs/mcp-client.json. It holds no secret.
- The browser is sent to a 127.0.0.1 address where nothing listens; the person pastes that address back. That works
  the same in Docker, over SSH and with the browser on another computer.
- Tokens are kept in one file, readable only by its owner. A refresh token may be replaced each time it is used, so
  renewal takes a file lock: the agent and the portal must never both spend the same one.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
RENEW_EARLY_S = 60
MAX_TOOL_PAGES = 50


class McpError(RuntimeError):
    """The MCP server or its sign-in service failed or answered unexpectedly."""


class SignInRequired(McpError):
    """There is no usable sign-in: someone has to run nectarvet-mcp-login."""


def _https(url: object, what: str) -> str:
    if not isinstance(url, str) or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
        raise McpError(f"{what} is not an https address: {url!r}")
    return url


def _json_object(resp: httpx.Response, what: str) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise McpError(f"{what} did not return a JSON object (HTTP {resp.status_code})")
    return body


# ---- token file --------------------------------------------------------------


class TokenFile:
    def __init__(self, path: Path):
        self.path = path

    def read(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        except ValueError as exc:
            raise SignInRequired(f"{self.path} is damaged; run nectarvet-mcp-login") from exc
        return data if isinstance(data, dict) else None

    def write(self, data: dict) -> None:
        """Replace the file in one step, so a crash can't leave half a token."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")  # created 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @contextmanager
    def lock(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # also releases the lock


# ---- sign-in -----------------------------------------------------------------


@dataclass
class PendingSignIn:
    """One sign-in attempt: what the answer from the browser is checked against."""

    authorize_url: str
    issuer: str
    iss_required: bool
    token_endpoint: str
    state: str = field(repr=False)
    verifier: str = field(repr=False)


class NectarMcpAuth:
    def __init__(self, url: str, client_id: str, redirect_uri: str, token_file: Path, timeout_s: float = 10.0,
                 transport: httpx.BaseTransport | None = None):
        self.url = _https(url, "pims.nectarvet_mcp.url")
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.tokens = TokenFile(token_file)
        self._http = httpx.Client(timeout=timeout_s, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _get(self, url: str, what: str) -> dict:
        resp = self._http.get(url)
        if resp.status_code != 200:
            raise McpError(f"{what} returned HTTP {resp.status_code}")
        return _json_object(resp, what)

    def start(self) -> PendingSignIn:
        parts = urlsplit(self.url)
        resource = self._get(f"https://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}",
                             "the MCP server's sign-in description")
        if resource.get("resource") != self.url:
            raise McpError(f"the MCP server describes a different address: {resource.get('resource')!r}")
        servers = resource.get("authorization_servers") or [None]
        issuer = _https(servers[0], "the sign-in service")
        ip = urlsplit(issuer)
        meta = self._get(f"https://{ip.netloc}/.well-known/oauth-authorization-server{ip.path.rstrip('/')}",
                         "the sign-in service's description")
        if meta.get("issuer") != issuer:
            raise McpError(f"the sign-in service names a different issuer: {meta.get('issuer')!r}")
        if "S256" not in (meta.get("code_challenge_methods_supported") or []):
            raise McpError("the sign-in service doesn't support PKCE")
        if self.client_id.startswith("https://") and not meta.get("client_id_metadata_document_supported"):
            raise McpError("the sign-in service doesn't accept a client ID address; ask NectarVet for a client ID")

        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": self.url,
            "prompt": "login",  # don't silently reuse a staff member's open session
        }
        if resource.get("scopes_supported"):
            query["scope"] = " ".join(resource["scopes_supported"])
        endpoint = _https(meta.get("authorization_endpoint"), "the sign-in page")
        return PendingSignIn(
            authorize_url=endpoint + ("&" if "?" in endpoint else "?") + urlencode(query),
            issuer=issuer,
            iss_required=bool(meta.get("authorization_response_iss_parameter_supported")),
            token_endpoint=_https(meta.get("token_endpoint"), "the token address"),
            state=state,
            verifier=verifier,
        )

    def finish(self, pending: PendingSignIn, pasted: str) -> dict:
        """Check the address the browser landed on, trade its code for tokens and save them."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(pasted.strip()).query).items()}
        if not secrets.compare_digest(q.get("state", "").encode(), pending.state.encode()):
            raise McpError("that address isn't from this sign-in; copy the whole address, or start again")
        if ("iss" in q or pending.iss_required) and q.get("iss") != pending.issuer:
            raise McpError(f"the answer came from {q.get('iss')!r}, not {pending.issuer!r}")
        if "error" in q:
            raise McpError(f"sign-in was refused: {q['error']}: {q.get('error_description', '')}")
        if not q.get("code"):
            raise McpError("that address has no sign-in code in it")
        resp = self._http.post(pending.token_endpoint, data={
            "grant_type": "authorization_code",
            "code": q["code"],
            "redirect_uri": self.redirect_uri,
            "client_id": self.client_id,
            "code_verifier": pending.verifier,
            "resource": self.url,
        })
        body = _json_object(resp, "the sign-in service")
        if resp.status_code != 200:
            raise McpError(f"sign-in failed: {body.get('error')}: {body.get('error_description', '')}")
        saved = self._record(body, {"url": self.url, "client_id": self.client_id,
                                    "token_endpoint": pending.token_endpoint})
        with self.tokens.lock():
            self.tokens.write(saved)
        return saved

    @staticmethod
    def _record(body: dict, keep: dict) -> dict:
        if not body.get("access_token"):
            raise McpError("the sign-in service sent no access token")
        account = _account_name(body.get("id_token")) or keep.get("account", "")
        return {**keep, "account": account, "access_token": body["access_token"],
                "refresh_token": body.get("refresh_token") or keep.get("refresh_token", ""),
                "expires_at": time.time() + float(body.get("expires_in") or 300)}

    def access_token(self, rejected: str | None = None) -> str:
        """A usable access token, renewed when it is about to expire or is the one the server just rejected."""
        with self.tokens.lock():
            saved = self.tokens.read()
            if not saved or not saved.get("access_token"):
                raise SignInRequired("not signed in to the NectarVet MCP; run nectarvet-mcp-login")
            if saved.get("url") != self.url or saved.get("client_id") != self.client_id:
                raise SignInRequired("the saved sign-in is for other settings; run nectarvet-mcp-login")
            token = saved["access_token"]
            if token != rejected and time.time() < saved.get("expires_at", 0) - RENEW_EARLY_S:
                return token
            if not saved.get("refresh_token"):
                raise SignInRequired("the NectarVet MCP sign-in expired and can't renew itself; run nectarvet-mcp-login")
            resp = self._http.post(saved["token_endpoint"], data={
                "grant_type": "refresh_token",
                "refresh_token": saved["refresh_token"],
                "client_id": self.client_id,
                "resource": self.url,
            })
            body = _json_object(resp, "the sign-in service")
            if resp.status_code != 200:
                if body.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    raise SignInRequired(f"the NectarVet MCP sign-in is no longer valid ({body['error']}); "
                                         "run nectarvet-mcp-login")
                raise McpError(f"could not renew the NectarVet MCP sign-in (HTTP {resp.status_code})")
            saved = self._record(body, {k: v for k, v in saved.items() if k not in ("access_token", "expires_at")})
            self.tokens.write(saved)
            return saved["access_token"]


def _account_name(id_token: object) -> str:
    """Who signed in, for display only. It came straight from the token address, so its signature isn't checked."""
    try:
        payload = str(id_token).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return str(claims.get("email") or claims.get("name") or "")
    except (IndexError, ValueError, AttributeError):
        return ""


# ---- MCP over HTTP -----------------------------------------------------------


class NectarMcpClient:
    """Just enough of MCP to connect and list tools. Deliberately has no tools/call."""

    def __init__(self, auth: NectarMcpAuth, timeout_s: float = 10.0, transport: httpx.AsyncBaseTransport | None = None):
        self.auth = auth
        self._http = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._session_id: str | None = None
        self._version: str | None = None
        self._next_id = 0

    async def aclose(self) -> None:
        try:
            if self._session_id:
                token = await asyncio.to_thread(self.auth.access_token)
                await self._http.delete(self.auth.url, headers=self._headers(token))
        except (httpx.HTTPError, McpError) as exc:
            log.debug("could not end the MCP session: %s", exc)
        finally:
            await self._http.aclose()

    def _headers(self, token: str) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        return headers

    async def _post(self, message: dict) -> httpx.Response:
        rejected = None
        for _ in range(2):
            token = await asyncio.to_thread(self.auth.access_token, rejected)
            resp = await self._http.post(self.auth.url, json=message, headers=self._headers(token))
            if resp.status_code != 401:
                break
            rejected = token
        if resp.status_code == 401:
            raise SignInRequired("the MCP server refused a freshly renewed sign-in; run nectarvet-mcp-login")
        if resp.status_code not in (200, 202):
            raise McpError(f"the MCP server returned HTTP {resp.status_code}: {resp.text[:200]}")
        return resp

    async def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        resp = await self._post({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}})
        answer = _find_answer(resp, self._next_id)
        if "error" in answer:
            raise McpError(f"{method} failed: {(answer['error'] or {}).get('message', answer['error'])}")
        if method == "initialize":
            self._session_id = resp.headers.get("mcp-session-id")
        result = answer.get("result")
        if not isinstance(result, dict):
            raise McpError(f"{method} returned no result")
        return result

    async def connect(self) -> dict:
        info = await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "vet-voice-agent", "version": "0.1.0"}})
        if info.get("protocolVersion") not in SUPPORTED_VERSIONS:
            raise McpError(f"the MCP server speaks an unknown protocol version: {info.get('protocolVersion')!r}")
        self._version = info["protocolVersion"]
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return info

    async def list_tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(MAX_TOOL_PAGES):
            page = await self._request("tools/list", {"cursor": cursor} if cursor else {})
            tools += page.get("tools") or []
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
        raise McpError("the MCP server's tool list never ends")


def _find_answer(resp: httpx.Response, request_id: int) -> dict:
    """The reply to our request, from plain JSON or from an event stream that may hold other messages too."""
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for event in resp.text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].removeprefix(" ") for line in event.split("\n") if line.startswith("data:"))
            if not data.strip():
                continue
            try:
                message = json.loads(data)
            except ValueError as exc:
                raise McpError("the MCP server sent an unreadable event") from exc
            if isinstance(message, dict) and message.get("id") == request_id and "method" not in message:
                return message
        raise McpError("the MCP server's event stream ended without an answer")
    return _json_object(resp, "the MCP server")


def describe_tools(tools: list[dict]) -> str:
    lines = []
    for t in tools:
        hint = (t.get("annotations") or {}).get("readOnlyHint")
        kind = "read-only" if hint is True else "can change records" if hint is False else "not stated"
        schema = t.get("inputSchema") or {}
        required = set(schema.get("required") or [])
        args = ", ".join(f"{n}{'*' if n in required else ''}" for n in schema.get("properties") or {})
        summary = (t.get("description") or "").strip().split("\n")[0]
        lines.append(f"{t.get('name')}  [{kind}]\n  {summary}\n  arguments (* = required): {args or 'none'}")
    return "\n".join(lines)
