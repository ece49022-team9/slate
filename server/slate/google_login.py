import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import urllib.parse
import webbrowser
from pathlib import Path

import httpx
import modal

from slate.agent.google_mcp import GMAIL, SCOPES, TOKEN_URL

CLIENT_FILE = Path.home() / ".config/slate/google-client.json"
SECRET = "slate-google"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_PORT = 8765
ACCOUNT = "sudarshan.jnambiar@gmail.com"
DONE_PAGE = (
    "<html><body style='font-family:system-ui;padding:3em'>"
    "<h2>Slate is connected to your Google account.</h2>"
    "<p>You can close this tab.</p></body></html>"
)


def client() -> dict:
    if not CLIENT_FILE.exists():
        raise SystemExit(f"slate.google_login: no OAuth client at {CLIENT_FILE}")
    return json.loads(CLIENT_FILE.read_text())


def store(values: dict[str, str]) -> None:
    modal.Secret._create_deployed(SECRET, values, overwrite=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--client-only", action="store_true")
    args = parser.parse_args()
    oauth = client()
    if args.client_only:
        modal.Secret.objects.create(
            SECRET,
            {
                "SLATE_GOOGLE_CLIENT_ID": oauth["client_id"],
                "SLATE_GOOGLE_CLIENT_SECRET": oauth["client_secret"],
                "SLATE_GOOGLE_REFRESH_TOKEN": "",
            },
            allow_existing=True,
        )
        print(f"slate.google_login: Modal secret {SECRET} is in place")
        return
    redirect = f"http://127.0.0.1:{args.port}/"
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(16)
    link = (
        AUTH_URL
        + "?"
        + urllib.parse.urlencode(
            {
                "client_id": oauth["client_id"],
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": " ".join(SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "login_hint": ACCOUNT,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if query.get("state") != state or not (
                query.get("code") or query.get("error")
            ):
                self.send_response(404)
                self.end_headers()
                return
            result.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            message = (
                DONE_PAGE
                if "code" in query
                else f"<p>Google said {query.get('error')}. Run it again.</p>"
            )
            self.wfile.write(message.encode())

        def log_message(self, *_) -> None:
            return

    listener = http.server.HTTPServer(("127.0.0.1", args.port), Handler)
    print(f"slate.google_login: open this link to connect Google:\n{link}", flush=True)
    if not args.no_browser:
        webbrowser.open(link)
    while not result:
        listener.handle_request()
    listener.server_close()
    if "error" in result:
        sys.exit(f"slate.google_login: Google refused: {result['error']}")
    exchanged = httpx.post(
        TOKEN_URL,
        data={
            "client_id": oauth["client_id"],
            "client_secret": oauth["client_secret"],
            "code": result["code"],
            "code_verifier": verifier,
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if exchanged.status_code != 200:
        sys.exit(
            f"slate.google_login: token exchange failed with {exchanged.status_code}"
        )
    tokens = exchanged.json()
    granted = set(tokens.get("scope", "").split())
    missing = [scope for scope in SCOPES if scope not in granted]
    if missing or "refresh_token" not in tokens:
        sys.exit(
            "slate.google_login: Google did not grant everything Slate needs: "
            + ", ".join(missing or ["offline access"])
            + ". Run it again and tick every box."
        )
    profile = httpx.get(
        f"{GMAIL}/profile",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        timeout=30,
    ).json()
    store(
        {
            "SLATE_GOOGLE_CLIENT_ID": oauth["client_id"],
            "SLATE_GOOGLE_CLIENT_SECRET": oauth["client_secret"],
            "SLATE_GOOGLE_REFRESH_TOKEN": tokens["refresh_token"],
        }
    )
    print(
        f"slate.google_login: connected {profile.get('emailAddress')} and stored "
        f"the token in Modal secret {SECRET}"
    )


if __name__ == "__main__":
    main()
