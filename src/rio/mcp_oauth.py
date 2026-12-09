"""MCP OAuth Client Credentials extension (``io.modelcontextprotocol/oauth-client-credentials``).

Follows RFC 9728 protected resource metadata and RFC 8414 / OpenID Connect
authorization server metadata discovery, then requests an access token using
``grant_type=client_credentials`` and an RFC 8707 ``resource``. Supports
``client_secret_basic``, ``client_secret_post``, and RFC 7523 ``private_key_jwt``.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

HTTP_TIMEOUT_S = 60.0
MAX_OAUTH_RESPONSE_BYTES = 1024 * 1024  # 1 MiB
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PARAM = re.compile(r'(\w+)=(?:"([^"]*)"|([^\s,]+))')


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url, code, f"Redirects are not allowed ({code})", headers, fp
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)

_CURVES: dict[str, tuple[str, hashes.HashAlgorithm]] = {
    "secp256r1": ("ES256", hashes.SHA256()),
    "secp384r1": ("ES384", hashes.SHA384()),
    "secp521r1": ("ES512", hashes.SHA512()),
}


@dataclass
class McpOAuth:
    """Client credentials for one HTTP MCP server: a private key or a client secret."""

    client_id: str
    client_secret: str | None = None
    private_key_file: str | None = None
    key_id: str | None = None
    scope: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.client_id, str) or not self.client_id:
            raise ValueError("oauth requires a nonempty client_id")
        if self.client_secret is not None and not isinstance(self.client_secret, str):
            raise ValueError("oauth.client_secret must be a string")
        if self.private_key_file is not None and not isinstance(self.private_key_file, str):
            raise ValueError("oauth.private_key_file must be a string")
        if self.key_id is not None and not isinstance(self.key_id, str):
            raise ValueError("oauth.key_id must be a string")
        if self.scope is not None and not isinstance(self.scope, str):
            raise ValueError("oauth.scope must be a string")
        if (self.client_secret is None) == (self.private_key_file is None):
            raise ValueError("oauth needs exactly one of clientSecret or privateKeyFile")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> McpOAuth:
        client_id = data.get("clientId") if "clientId" in data else data.get("client_id")
        client_secret = (
            data.get("clientSecret") if "clientSecret" in data else data.get("client_secret")
        )
        private_key_file = (
            data.get("privateKeyFile") if "privateKeyFile" in data else data.get("private_key_file")
        )
        key_id = data.get("keyId") if "keyId" in data else data.get("key_id")
        scope = data.get("scope")
        if not isinstance(client_id, str):
            raise ValueError("oauth requires a string clientId")
        return cls(
            client_id=client_id,
            client_secret=client_secret,
            private_key_file=private_key_file,
            key_id=key_id,
            scope=scope,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"clientId": self.client_id}
        if self.client_secret is not None:
            out["clientSecret"] = self.client_secret
        if self.private_key_file is not None:
            out["privateKeyFile"] = self.private_key_file
        if self.key_id is not None:
            out["keyId"] = self.key_id
        if self.scope is not None:
            out["scope"] = self.scope
        return out


class McpAuthError(RuntimeError):
    """OAuth discovery or the client credentials token request failed."""


def challenge(header: str) -> dict[str, str]:
    """Return the parameters of a ``WWW-Authenticate: Bearer ...`` header."""
    return {name: quoted or bare for name, quoted, bare in _PARAM.findall(header)}


def client_credentials_token(server_url: str, oauth: McpOAuth, www_authenticate: str) -> str:
    """Discover the authorization server for ``server_url`` and return an access token."""
    allow_loopback = _is_loopback(urlsplit(server_url).hostname)
    params = challenge(www_authenticate)
    resource = _protected_resource(
        server_url, params.get("resource_metadata"), allow_loopback=allow_loopback
    )
    servers = resource.get("authorization_servers") or []
    if not isinstance(servers, list) or not servers or not isinstance(servers[0], str):
        raise McpAuthError("Protected resource names no authorization server")
    issuer = servers[0]
    _require_secure(issuer, allow_loopback=allow_loopback)
    metadata = _authorization_server(issuer, allow_loopback=allow_loopback)
    raw_scopes = resource.get("scopes_supported", [])
    default_scope = " ".join(s for s in raw_scopes if isinstance(s, str))
    scope = oauth.scope or params.get("scope") or default_scope
    form: dict[str, str] = {
        "grant_type": "client_credentials",
        "resource": str(resource.get("resource", server_url)),
    }
    if scope:
        form["scope"] = scope
    raw_methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    methods = (
        [m for m in raw_methods if isinstance(m, str)] if isinstance(raw_methods, list) else []
    )
    endpoint = str(metadata.get("token_endpoint", ""))
    _require_secure(endpoint, allow_loopback=allow_loopback)
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if oauth.private_key_file is not None:
        if "private_key_jwt" not in methods:
            raise McpAuthError("Authorization server does not support private_key_jwt")
        raw_algs = metadata.get("token_endpoint_auth_signing_alg_values_supported", [])
        algorithms = (
            [a for a in raw_algs if isinstance(a, str)] if isinstance(raw_algs, list) else []
        )
        form |= {
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion(oauth, endpoint, algorithms),
        }
    elif "client_secret_basic" in methods:
        # RFC 6749 2.3.1: Basic is the default; client_secret_post is NOT RECOMMENDED.
        user = f"{quote_plus(oauth.client_id)}:{quote_plus(oauth.client_secret or '')}"
        headers["Authorization"] = "Basic " + base64.b64encode(user.encode("utf-8")).decode("ascii")
    elif "client_secret_post" in methods:
        form |= {"client_id": oauth.client_id, "client_secret": oauth.client_secret or ""}
    else:
        raise McpAuthError("Authorization server supports no client secret authentication")
    status, body = _http_json(
        endpoint,
        method="POST",
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers=headers,
    )
    if status >= 400 or not isinstance(body.get("access_token"), str):
        reason = body.get("error_description") or body.get("error") or status
        raise McpAuthError(f"Token request failed: {reason}")
    return body["access_token"]


def assertion(oauth: McpOAuth, audience: str, algorithms: list[str]) -> str:
    """Return an RFC 7523 client assertion signed with ``oauth.private_key_file``."""
    assert oauth.private_key_file is not None
    path = Path(oauth.private_key_file).expanduser()
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise McpAuthError(f"Cannot load private key {path}: {exc}") from exc
    digest: hashes.HashAlgorithm
    if isinstance(key, rsa.RSAPrivateKey):
        algorithm, digest = "RS256", hashes.SHA256()
    elif isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name in _CURVES:
        algorithm, digest = _CURVES[key.curve.name]
    else:
        raise McpAuthError(f"Private key {path} must be RSA or EC P-256, P-384, P-521")
    if algorithms and algorithm not in algorithms:
        raise McpAuthError(f"Authorization server does not accept {algorithm} assertions")
    header: dict[str, Any] = {"alg": algorithm, "typ": "JWT"}
    if oauth.key_id:
        header["kid"] = oauth.key_id
    now = int(time.time())
    claims = {
        "iss": oauth.client_id,
        "sub": oauth.client_id,
        "aud": audience,
        "iat": now,
        "exp": now + 300,
        "jti": str(uuid.uuid4()),
    }
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    if isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(signing_input.encode(), padding.PKCS1v15(), digest)
    else:
        r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(digest)))
        size = (key.curve.key_size + 7) // 8
        signature = r.to_bytes(size, "big") + s.to_bytes(size, "big")
    return f"{signing_input}.{_b64(signature)}"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _is_loopback(hostname: str | None) -> bool:
    """Loopback or unspecified host, including ``127.0.0.0/8``, ``localhost.``, and
    IPv4-mapped or integer forms (``[::ffff:127.0.0.1]``, ``2130706433``)."""
    if hostname is None:
        return False
    host = hostname.lower().rstrip(".")
    if host in _LOOPBACK_HOSTS or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(int(host) if host.isdigit() else host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback or addr.is_unspecified


def _resource_matches(server_url: str, resource: str) -> bool:
    srv = urlsplit(server_url)
    res = urlsplit(resource)
    if (srv.scheme.lower(), srv.netloc.lower()) != (res.scheme.lower(), res.netloc.lower()):
        return False
    srv_path = srv.path or "/"
    res_path = (res.path or "/").rstrip("/") or "/"
    if res_path == "/":
        return True
    return srv_path == res_path or srv_path.startswith(res_path + "/")


def _protected_resource(
    server_url: str, metadata_url: str | None, *, allow_loopback: bool
) -> dict[str, Any]:
    """Fetch RFC 9728 metadata and check that it describes ``server_url``."""
    url = urlsplit(server_url)
    root = f"{url.scheme}://{url.netloc}/.well-known/oauth-protected-resource"
    candidates: list[str] = []
    if metadata_url:
        meta_parts = urlsplit(metadata_url)
        if (meta_parts.scheme.lower(), meta_parts.netloc.lower()) != (
            url.scheme.lower(),
            url.netloc.lower(),
        ):
            raise McpAuthError("Protected resource metadata URL must share server origin")
        candidates.append(metadata_url)
    if url.path.strip("/"):
        candidates.append(root + url.path.rstrip("/"))
    candidates.append(root)
    metadata = _first(candidates, allow_loopback=allow_loopback)
    resource = metadata.get("resource")
    if resource is not None and (
        not isinstance(resource, str) or not _resource_matches(server_url, resource)
    ):
        raise McpAuthError("Protected resource metadata does not match server URL")
    return metadata


def _authorization_server(issuer: str, *, allow_loopback: bool) -> dict[str, Any]:
    """Fetch RFC 8414 or OpenID Connect metadata in the MCP priority order."""
    url = urlsplit(issuer)
    origin, path = f"{url.scheme}://{url.netloc}", url.path.rstrip("/")
    if path:
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    else:
        candidates = [
            f"{origin}/.well-known/oauth-authorization-server",
            f"{origin}/.well-known/openid-configuration",
        ]
    metadata = _first(candidates, allow_loopback=allow_loopback)
    if str(metadata.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
        raise McpAuthError("Authorization server metadata does not match issuer")
    return metadata


def _first(urls: list[str], *, allow_loopback: bool) -> dict[str, Any]:
    for url in urls:
        _require_secure(url, allow_loopback=allow_loopback)
        status, body = _http_json(url, method="GET", headers={"Accept": "application/json"})
        if 200 <= status < 300 and body:
            return body
    raise McpAuthError("No valid OAuth metadata found")


def _require_secure(url: str, *, allow_loopback: bool = False) -> None:
    if not url or any(ch in url for ch in ("\r", "\n", "\x00")):
        raise McpAuthError("Authorization URL is invalid")
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise McpAuthError("Authorization URL must not include userinfo or fragments")
    if not parts.hostname:
        raise McpAuthError("Authorization URL must include a host")
    is_lb = _is_loopback(parts.hostname)
    if parts.scheme == "https":
        if is_lb and not allow_loopback:
            raise McpAuthError("Remote server cannot redirect OAuth to loopback")
        return
    if parts.scheme == "http" and allow_loopback and is_lb:
        return
    raise McpAuthError("Authorization URL must use https")


def _http_json(
    url: str,
    *,
    method: str,
    headers: dict[str, str],
    data: bytes | None = None,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            status = resp.status
            raw = resp.read(MAX_OAUTH_RESPONSE_BYTES + 1)
            if len(raw) > MAX_OAUTH_RESPONSE_BYTES:
                raise McpAuthError("OAuth HTTP response exceeds size limit")
            text = raw.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise McpAuthError(f"OAuth HTTP redirect rejected ({exc.code})") from None
        status = exc.code
        text = (
            exc.read(MAX_OAUTH_RESPONSE_BYTES).decode("utf-8", errors="replace") if exc.fp else ""
        )
    except (urllib.error.URLError, OSError, TimeoutError):
        raise McpAuthError("OAuth HTTP request failed") from None
    try:
        parsed = json.loads(text) if text.strip() else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}
