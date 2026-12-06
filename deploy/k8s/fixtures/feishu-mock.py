"""A stand in for the Feishu identity provider.

This is test scaffolding, not part of a deployment. It answers the three
calls the platform makes during a login, so the whole round trip can be
verified without real Feishu credentials.

    POST /open-apis/auth/v3/tenant_access_token/internal
    POST /open-apis/authen/v1/access_token
    GET  /open-apis/authen/v1/user_info
    GET  /authorize            the page a browser would see
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

USER = {
    "name": "张三",
    "en_name": "Zhang San",
    "open_id": "ou_mock",
    "union_id": "on_mock",
    "email": "zhangsan@example.com",
    "enterprise_email": "zhangsan@example.com",
    "tenant_key": "tk_mock",
}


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

    def do_GET(self) -> None:  # noqa: N802 - the http.server API
        parsed = urlparse(self.path)
        if parsed.path == "/authorize":
            params = parse_qs(parsed.query)
            redirect = params.get("redirect_uri", [""])[0]
            state = params.get("state", [""])[0]
            body = (
                "<html><body><h1>Feishu (mock)</h1>"
                "<a href=\"" + redirect + "?code=mock-code&state=" + state + "\">"
                "sign in</a></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/open-apis/authen/v1/user_info":
            self._json({"code": 0, "msg": "ok", "data": USER})
            return
        self._json({"code": 404, "msg": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802 - the http.server API
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if parsed.path == "/open-apis/auth/v3/tenant_access_token/internal":
            # The real endpoint answers at the top level, not inside "data".
            self._json({"code": 0, "msg": "ok", "tenant_access_token": "t-mock", "expire": 7200})
            return
        if parsed.path == "/open-apis/authen/v1/access_token":
            self._json(
                {
                    "code": 0,
                    "msg": "ok",
                    "data": {"access_token": "u-mock", "refresh_token": "r-mock", "expires_in": 7200},
                }
            )
            return
        self._json({"code": 404, "msg": "not found"}, status=404)


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
