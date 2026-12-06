"""A stand in for a standard OpenID Connect provider.

This is test scaffolding, not part of a deployment. It speaks enough of the
protocol to verify the whole login round trip without a real Keycloak:

    GET  /.well-known/openid-configuration          the discovery document
    GET  /protocol/openid-connect/certs              the key set
    GET  /protocol/openid-connect/auth               the login page (it just redirects back)
    POST /protocol/openid-connect/token              the token endpoint
    GET  /protocol/openid-connect/userinfo           the profile

Run it with an interpreter that has pyjwt[crypto]:

    python deploy/k8s/fixtures/oidc-mock.py --port 8099
"""

from __future__ import annotations

import argparse
import json
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = ""
CLIENT_ID = "platform"
KEY = None
NONCES: dict[str, str] = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: ARG002 - keep the log quiet
        return

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802 - the http.server API
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path.endswith("/.well-known/openid-configuration"):
            self._json({
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/protocol/openid-connect/auth",
                "token_endpoint": ISSUER + "/protocol/openid-connect/token",
                "userinfo_endpoint": ISSUER + "/protocol/openid-connect/userinfo",
                "jwks_uri": ISSUER + "/protocol/openid-connect/certs",
            })
            return

        if parsed.path.endswith("/protocol/openid-connect/certs"):
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
            jwk["kid"] = "mock-key"
            jwk["use"] = "sig"
            self._json({"keys": [jwk]})
            return

        if parsed.path.endswith("/protocol/openid-connect/auth"):
            # A real provider shows a login page; this one signs the user in
            # straight away and remembers the nonce for the token endpoint.
            state = params.get("state", [""])[0]
            nonce = params.get("nonce", [""])[0]
            code = "mock-code-" + secrets.token_urlsafe(8)
            # The nonce travels to the token endpoint through the code, the
            # way a real provider binds the two together.
            if nonce:
                NONCES[code] = nonce
            redirect = params.get("redirect_uri", [""])[0]
            self._redirect(redirect + "?code=" + code + "&state=" + state)
            return

        if parsed.path.endswith("/protocol/openid-connect/userinfo"):
            self._json({
                "sub": "alice-oidc",
                "email": "alice@acme.test",
                "name": "Alice OIDC",
                "preferred_username": "alice",
                "tenant": "acme",
                "realm_access": {"roles": ["admin"]},
            })
            return

        self._json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802 - the http.server API
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        form = parse_qs(raw)

        if parsed.path.endswith("/protocol/openid-connect/token"):
            nonce = NONCES.pop(form.get("code", [""])[0], "")
            now = int(time.time())
            claims = {
                "iss": ISSUER,
                "aud": CLIENT_ID,
                "sub": "alice-oidc",
                "iat": now,
                "exp": now + 300,
                "email": "alice@acme.test",
                "name": "Alice OIDC",
                "preferred_username": "alice",
                "tenant": "acme",
                "realm_access": {"roles": ["admin"]},
            }
            if nonce:
                claims["nonce"] = nonce
            id_token = jwt.encode(
                claims,
                KEY,
                algorithm="RS256",
                headers={"kid": "mock-key"},
            )
            self._json({
                "access_token": "mock-access-token",
                "id_token": id_token,
                "token_type": "Bearer",
                "expires_in": 300,
            })
            return

        self._json({"error": "not found"}, status=404)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--issuer", default="", help="The issuer the provider publishes.")
    args = parser.parse_args()

    KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ISSUER = args.issuer or f"http://127.0.0.1:{args.port}/realms/acme"
    HTTPServer((args.host, args.port), Handler).serve_forever()
