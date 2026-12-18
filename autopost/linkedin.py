"""LinkedIn API client: who am I, create a post, delete a post.

Uses LinkedIn's official Posts API (https://api.linkedin.com/rest/posts) with a
member token that has the w_member_social scope (+ openid/profile to look up the
member id). No scraping, no browser automation: that's what keeps the account safe.
"""
from __future__ import annotations

import re
import urllib.parse
from datetime import date

import requests

API = "https://api.linkedin.com"
MAX_POST_CHARS = 3000
USER_AGENT = "linkedin-autopost/2.0"


class LinkedInError(RuntimeError):
    """status: HTTP status (0 = no response). transient: worth retrying later."""

    def __init__(self, message: str, status: int = 0, transient: bool = False):
        super().__init__(message)
        self.status = status
        self.transient = transient

    @property
    def is_duplicate(self) -> bool:
        return self.status == 422 and "duplicate" in str(self).lower()


class AuthError(LinkedInError):
    """Token missing, expired or revoked: log in again."""


# ---- LinkedIn "little text" ----------------------------------------------------
# Post text is sent in LinkedIn's little-text format, where these characters are
# markup. Unescaped ones can silently cut a post short (parentheses especially).
_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")
# '#' + a word starting with a letter is a hashtag; '#1' and 'C#' stay plain text.
_HASHTAG = re.compile(r"(?<![\w&])#([^\W\d_][^\W_]*)")


def to_little_text(text: str) -> str:
    """Escape reserved characters, but turn #hashtags into real, clickable hashtags."""
    out, last = [], 0
    for m in _HASHTAG.finditer(text):
        out.append(_RESERVED.sub(r"\\\1", text[last:m.start()]))
        out.append("{hashtag|\\#|" + m.group(1) + "}")
        last = m.end()
    out.append(_RESERVED.sub(r"\\\1", text[last:]))
    return "".join(out)


def version_candidates(preferred: str = "", today: date | None = None, months: int = 15) -> list[str]:
    """LinkedIn-Version values to try: the preferred one, then this month going backwards.

    LinkedIn wants a YYYYMM version on every /rest call and retires each version
    after about a year, so a hard-coded one eventually breaks. Trying recent
    months keeps this working without anyone editing config.
    """
    today = today or date.today()
    out = [preferred] if preferred else []
    y, m = today.year, today.month
    for _ in range(months):
        v = f"{y}{m:02d}"
        if v not in out:
            out.append(v)
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out


class LinkedIn:
    def __init__(self, access_token: str, api_version: str = "", author_urn: str = ""):
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {access_token}",
            "X-Restli-Protocol-Version": "2.0.0",
            "User-Agent": USER_AGENT,
        })
        self.api_version = api_version or ""
        self._author = author_urn or ""

    def _send(self, method: str, url: str, **kw) -> requests.Response:
        try:
            return self.s.request(method, url, timeout=30, **kw)
        except requests.RequestException as e:
            raise LinkedInError(f"Network error talking to LinkedIn: {e}", transient=True) from e

    @staticmethod
    def _check(r: requests.Response) -> requests.Response:
        if r.status_code < 400:
            return r
        body = r.text[:600]
        if r.status_code == 401:
            raise AuthError(f"LinkedIn says the token is invalid or expired (401); log in again. {body}", 401)
        if r.status_code == 403:
            raise LinkedInError(
                "LinkedIn refused (403): the app or token lacks permission. The app needs the "
                f"'Share on LinkedIn' product and the token the w_member_social scope. {body}", 403)
        if r.status_code == 429:
            raise LinkedInError(f"LinkedIn rate limit hit (429). {body}", 429, transient=True)
        if r.status_code >= 500:
            raise LinkedInError(f"LinkedIn server error {r.status_code}. {body}", r.status_code, transient=True)
        raise LinkedInError(f"LinkedIn API error {r.status_code}: {body}", r.status_code)

    @staticmethod
    def _version_problem(r: requests.Response) -> bool:
        if r.status_code == 426:
            return True
        if r.status_code == 400:
            t = r.text.upper()
            return "VERSION" in t and any(w in t for w in ("NONEXISTENT", "NOT ACTIVE", "INVALID", "MISSING", "UNSUPPORTED"))
        return False

    def _rest(self, method: str, path: str, **kw) -> requests.Response:
        """Call a versioned /rest endpoint, finding a live LinkedIn-Version if needed.

        A request with a retired version is rejected before anything happens,
        so retrying a create with the next version can't double-post.
        """
        tried = []
        for v in version_candidates(self.api_version):
            r = self._send(method, f"{API}/rest/{path}", headers={"LinkedIn-Version": v}, **kw)
            if self._version_problem(r):
                tried.append(v)
                continue
            self.api_version = v
            return self._check(r)
        raise LinkedInError(
            f"LinkedIn accepted none of the API versions {tried[0]}..{tried[-1]}. "
            "Set linkedin.api_version in profile.toml to a current YYYYMM.", 426)

    def me(self) -> dict:
        """Name and member id via OpenID Connect userinfo (needs the openid + profile scopes)."""
        return self._check(self._send("GET", f"{API}/v2/userinfo")).json()

    @property
    def author_urn(self) -> str:
        if not self._author:
            self._author = f"urn:li:person:{self.me()['sub']}"
        return self._author

    def create_post(self, text: str, visibility: str = "PUBLIC") -> str:
        """Publish a text post. Returns its URN, e.g. 'urn:li:share:7123...'."""
        text = text.strip()
        if not text:
            raise LinkedInError("Post text is empty.")
        if len(text) > MAX_POST_CHARS:
            raise LinkedInError(f"Post is {len(text)} characters; LinkedIn allows {MAX_POST_CHARS}.")
        visibility = visibility.upper()
        if visibility not in ("PUBLIC", "CONNECTIONS"):
            raise LinkedInError("visibility must be PUBLIC or CONNECTIONS")
        body = {
            "author": self.author_urn,
            "commentary": to_little_text(text),
            "visibility": visibility,
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        r = self._rest("POST", "posts", json=body)
        return r.headers.get("x-restli-id", "")

    def delete_post(self, post_urn: str) -> None:
        self._rest("DELETE", "posts/" + urllib.parse.quote(post_urn, safe=""))


def post_url(post_urn: str) -> str:
    return f"https://www.linkedin.com/feed/update/{post_urn}/" if post_urn else ""
