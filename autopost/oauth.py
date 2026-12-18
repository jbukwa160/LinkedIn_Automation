"""LinkedIn login (OAuth 2.0 authorization-code flow). One token per profile.

    ./autopost.sh auth -p default

Starts a small local web server, sends you to LinkedIn, and saves the token to
profiles/<name>/token.json once you click "Allow". The server keeps running
until a login succeeds, so after fixing the app's settings you can just open
http://localhost:8765 again.

The LinkedIn app must list http://localhost:8765/callback under
Auth -> Authorized redirect URLs, and have the products "Share on LinkedIn" and
"Sign In with LinkedIn using OpenID Connect".
"""
from __future__ import annotations

import html
import json
import os
import secrets
import socket
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from .config import Profile, write_json_atomic
from .linkedin import LinkedIn, LinkedInError

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"


def redirect_uri(profile: Profile) -> str:
    return f"http://localhost:{int(profile.cfg['linkedin']['redirect_port'])}/callback"


# ---- token storage ---------------------------------------------------------------

def load_token(profile: Profile) -> dict | None:
    """Env vars win (for CI), else profiles/<name>/token.json. None if not logged in."""
    sfx = profile.env_suffix
    env_token = os.environ.get(f"LINKEDIN_ACCESS_TOKEN_{sfx}", "").strip()
    if env_token:
        expires = os.environ.get(f"LINKEDIN_TOKEN_EXPIRES_AT_{sfx}", "").strip()
        return {
            "access_token": env_token,
            "expires_at": int(expires) if expires.isdigit() else None,
            "author_urn": os.environ.get(f"LINKEDIN_AUTHOR_URN_{sfx}", "").strip() or None,
            "source": "environment",
        }
    if profile.token_file.exists():
        try:
            token = json.loads(profile.token_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        return token if token.get("access_token") else None
    return None


def save_token(profile: Profile, token: dict) -> None:
    write_json_atomic(profile.token_file, token, mode=0o600)


def token_days_left(token: dict) -> float | None:
    exp = token.get("expires_at")
    return None if not exp else (exp - time.time()) / 86400


def _token_from_response(data: dict) -> dict:
    now = int(time.time())
    token = {
        "access_token": data["access_token"],
        "expires_at": now + int(data.get("expires_in", 0)),
        "scope": data.get("scope", ""),
        "obtained_at": now,
    }
    if data.get("refresh_token"):  # only partner-approved apps get refresh tokens
        token["refresh_token"] = data["refresh_token"]
        if data.get("refresh_token_expires_in"):
            token["refresh_token_expires_at"] = now + int(data["refresh_token_expires_in"])
    return token


def exchange_code(profile: Profile, code: str) -> dict:
    cid, secret = profile.app_credentials()
    try:
        r = requests.post(TOKEN_URL, timeout=30, data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(profile),
            "client_id": cid,
            "client_secret": secret,
        })
    except requests.RequestException as e:
        raise LinkedInError(f"Network error during login: {e}", transient=True) from e
    if r.status_code != 200:
        raise LinkedInError(f"Token exchange failed ({r.status_code}): {r.text[:300]}", r.status_code)
    token = _token_from_response(r.json())
    me = LinkedIn(token["access_token"]).me()
    token["author_urn"] = f"urn:li:person:{me['sub']}"
    token["name"] = me.get("name") or " ".join(x for x in (me.get("given_name"), me.get("family_name")) if x)
    return token


def refresh_token(profile: Profile, token: dict) -> dict | None:
    """Use a refresh token if LinkedIn gave us one. Self-serve apps don't get them:
    for those, the answer is logging in again every ~60 days."""
    if not token.get("refresh_token") or token.get("source") == "environment":
        return None
    cid, secret = profile.app_credentials()
    try:
        r = requests.post(TOKEN_URL, timeout=30, data={
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": cid,
            "client_secret": secret,
        })
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    fresh = _token_from_response(r.json())
    fresh.setdefault("refresh_token", token["refresh_token"])
    for key in ("author_urn", "name", "refresh_token_expires_at"):
        if key in token and key not in fresh:
            fresh[key] = token[key]
    save_token(profile, fresh)
    return fresh


# ---- interactive login -------------------------------------------------------------

def _hint(error: str) -> str:
    e = error.lower()
    if "scope" in e:
        return ("In the LinkedIn developer portal, open your app's <b>Products</b> tab and add "
                "<b>Share on LinkedIn</b> and <b>Sign In with LinkedIn using OpenID Connect</b>.")
    if "cancel" in e:
        return "You clicked Cancel."
    return ""


def _login_page_running(port: int) -> str | None:
    """Profile name of a login page already listening on this port, if it's one of ours."""
    try:
        r = requests.get(f"http://127.0.0.1:{port}/whoami", timeout=3)
    except requests.RequestException:
        return None
    return r.text.strip() if r.status_code == 200 else None


def _wait_for_other_login(profile: Profile, start_url: str, open_browser: bool, timeout: float | None, log) -> dict:
    """A login page for this profile is already running (e.g. in the background): use it."""
    before = profile.token_file.stat().st_mtime if profile.token_file.exists() else 0
    log(f"A login page for profile '{profile.name}' is already running: {start_url}")
    if open_browser:
        webbrowser.open(start_url)
    deadline = None if timeout is None else time.monotonic() + timeout
    while deadline is None or time.monotonic() < deadline:
        if profile.token_file.exists() and profile.token_file.stat().st_mtime > before:
            token = load_token(profile)
            if token:
                return token
        time.sleep(2)
    raise LinkedInError("Timed out waiting for the LinkedIn login.")


class _Server4(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Server6(_Server4):
    address_family = socket.AF_INET6


def run_login(profile: Profile, open_browser: bool = True, timeout: float | None = None, log=print) -> dict:
    """Run the browser login and return the saved token. Blocks until it succeeds or times out."""
    cid, _ = profile.app_credentials()
    port = int(profile.cfg["linkedin"]["redirect_port"])
    state = secrets.token_urlsafe(24)
    login_url = AUTH_URL + "?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": cid,
        "redirect_uri": redirect_uri(profile),
        "state": state,
        "scope": profile.cfg["linkedin"]["scopes"],
    })
    done = threading.Event()
    result: dict = {}
    busy = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def _page(self, status: int, title: str, body: str) -> None:
            page = (
                "<!doctype html><meta charset='utf-8'><title>LinkedIn autopost</title>"
                "<body style='font-family:system-ui,sans-serif;max-width:640px;margin:12vh auto;padding:0 20px;line-height:1.5'>"
                f"<h2>{title}</h2><p>{body}</p></body>"
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_GET(self):  # noqa: N802 (http.server naming)
            url = urllib.parse.urlparse(self.path)
            if url.path == "/whoami":  # lets a second `auth` run find this login page
                body = profile.name.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if url.path in ("/", "/login"):
                if done.is_set():
                    self._page(200, "Already connected", "This profile is connected. You can close this tab.")
                    return
                self.send_response(302)
                self.send_header("Location", login_url)
                self.end_headers()
                return
            if url.path != "/callback":
                self._page(404, "Not found", "Open <a href='/'>the login page</a> instead.")
                return
            q = urllib.parse.parse_qs(url.query)
            if q.get("state", [""])[0] != state:
                self._page(400, "This login link is out of date", "Start again from <a href='/'>the login page</a>.")
                return
            if "error" in q:
                err = q.get("error_description", q["error"])[0]
                log(f"LinkedIn returned an error: {err}")
                self._page(400, "LinkedIn didn't allow the login",
                           f"{html.escape(err)}<br><br>{_hint(err)}<br><br>Then <a href='/'>try again</a>.")
                return
            with busy:
                if done.is_set():
                    self._page(200, "Already connected", "You can close this tab.")
                    return
                try:
                    token = exchange_code(profile, q.get("code", [""])[0])
                except Exception as e:  # show any failure in the browser and keep serving
                    log(f"Login failed: {e}")
                    self._page(500, "Login failed", f"{html.escape(str(e))}<br><br><a href='/'>Try again</a>.")
                    return
                save_token(profile, token)
                result["token"] = token
                days = token_days_left(token) or 0
                log(f"Connected profile '{profile.name}' as {token.get('name')} ({token['author_urn']}), "
                    f"token valid {days:.0f} days.")
                self._page(200, "LinkedIn connected",
                           f"Profile <b>{html.escape(profile.name)}</b> will post as "
                           f"<b>{html.escape(token.get('name') or token['author_urn'])}</b>. "
                           f"The token is valid for {days:.0f} days. You can close this tab.")
                done.set()

        def log_message(self, *args):
            pass

    start_url = f"http://localhost:{port}/"
    servers = []
    for cls, host in ((_Server4, "127.0.0.1"), (_Server6, "::1")):
        try:
            srv = cls((host, port), Handler)
        except OSError as e:
            if host == "127.0.0.1":
                if _login_page_running(port) == profile.name:
                    return _wait_for_other_login(profile, start_url, open_browser, timeout, log)
                raise LinkedInError(f"Port {port} is busy (another program, or a login for another profile). {e}") from e
            continue  # no IPv6 loopback: fine
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)

    log(f"Login page for profile '{profile.name}': {start_url}  "
        f"(the LinkedIn app must allow the redirect URL {redirect_uri(profile)})")
    if open_browser:
        webbrowser.open(start_url)
    try:
        finished = done.wait(timeout)
    finally:
        time.sleep(0.5)  # let the success page reach the browser
        for srv in servers:
            srv.shutdown()
            srv.server_close()
    if not finished:
        raise LinkedInError("Timed out waiting for the LinkedIn login.")
    return result["token"]
