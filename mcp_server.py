"""MCP server: lets Claude (Claude Code, Claude Desktop, any MCP client) work with your
LinkedIn autopost setup from chat: check status, queue posts, publish, delete.

    claude mcp add linkedin -- /full/path/.venv/bin/python /full/path/mcp_server.py

Runs over stdio. Uses the same profiles, queue and logins as ./autopost.sh.
"""
from __future__ import annotations

import time
from datetime import datetime

from mcp.server.mcpserver import MCPServer

from autopost import ai, oauth, postqueue, scheduler
from autopost.config import ConfigError, Profile, list_profiles, load_env_file
from autopost.linkedin import MAX_POST_CHARS, LinkedIn, LinkedInError, to_little_text
from autopost.util import setup_logging

load_env_file()
setup_logging()

mcp = MCPServer(
    name="linkedin",
    instructions=(
        "Tools for the user's LinkedIn autopost setup (one or more profiles = LinkedIn accounts). "
        "Always show the user the final post text and get their OK before calling "
        "linkedin_publish_now with confirm=true, unless they explicitly said to post without review. "
        "Prefer linkedin_queue_add for posts that can wait: the scheduler publishes them every few hours."
    ),
)


def _profile(name: str) -> Profile:
    return Profile(name or "default")


@mcp.tool()
def linkedin_status() -> dict:
    """Every profile: connected account, login days left, next scheduled post, queue size, AI writer."""
    out = {}
    for name in list_profiles():
        try:
            p = Profile(name)
        except ConfigError as e:
            out[name] = {"error": str(e)}
            continue
        token = oauth.load_token(p)
        days = oauth.token_days_left(token) if token else None
        state = p.load_state()
        out[name] = {
            "enabled": p.enabled,
            "account": (token or {}).get("name") or ("connected" if token else None),
            "login_days_left": None if days is None else round(days, 1),
            "next_post": scheduler.describe_next(p, state) if token else "waiting for LinkedIn login",
            "queued": len(postqueue.files(p.queue_dir)),
            "posted": len(postqueue.files(p.posted_dir)),
            "failed": len(postqueue.files(p.failed_dir)),
            "last_post": state.get("last_post"),
            "ai_writer": ai.status(p)[1],
        }
    return out


@mcp.tool()
def linkedin_queue_list(profile: str = "default") -> list[dict]:
    """Posts waiting in a profile's queue, in publishing order."""
    p = _profile(profile)
    return [{"file": post.path.name, "type": post.type, "chars": len(post.body), "first_line": post.hook,
             "not_before": post.meta.get("not_before")} for post in postqueue.list_posts(p.queue_dir)]


@mcp.tool()
def linkedin_preview_post(text: str) -> dict:
    """Check a draft: character count, whether it fits, and the escaped text LinkedIn will receive."""
    text = text.strip()
    return {
        "chars": len(text),
        "limit": MAX_POST_CHARS,
        "fits": 0 < len(text) <= MAX_POST_CHARS,
        "first_line": text.splitlines()[0][:140] if text else "",
        "api_commentary": to_little_text(text),
    }


@mcp.tool()
def linkedin_queue_add(text: str, profile: str = "default", post_type: str = "custom", first: bool = False,
                       not_before: str = "") -> dict:
    """Add a post to a profile's queue. The scheduler publishes it in turn (every few hours).

    Args:
        text: the full post text (max 3000 chars). #hashtags become real hashtags.
        profile: which profile/account (default: "default").
        post_type: a label such as tip, insight, list, question, announcement.
        first: put it at the front of the queue.
        not_before: optional local time it may not go out before, e.g. "2026-12-24T09:00".
    """
    p = _profile(profile)
    text = text.strip()
    if not 0 < len(text) <= MAX_POST_CHARS:
        return {"added": False, "error": f"Post must be 1-{MAX_POST_CHARS} characters (it is {len(text)})."}
    meta = {"type": post_type, "source": "mcp", "added_at": datetime.now(p.tz).isoformat(timespec="seconds"),
            "not_before": not_before}
    post = postqueue.add(p, text, meta, first=first)
    return {"added": True, "file": post.path.name, "queue_length": len(postqueue.files(p.queue_dir))}


@mcp.tool()
def linkedin_publish_now(text: str, profile: str = "default", confirm: bool = False) -> dict:
    """Publish a post immediately on a profile's LinkedIn account (it is archived like scheduled posts,
    and the next scheduled post moves to a few hours later).

    Args:
        text: the full post text (max 3000 chars).
        profile: which profile/account (default: "default").
        confirm: must be true to actually publish; false returns a preview only.
    """
    if not confirm:
        return {"dry_run": True, **linkedin_preview_post(text), "note": "Not posted. Call again with confirm=true."}
    p = _profile(profile)
    text = text.strip()
    if not 0 < len(text) <= MAX_POST_CHARS:
        return {"posted": False, "error": f"Post must be 1-{MAX_POST_CHARS} characters (it is {len(text)})."}
    post = postqueue.add(p, text, {"type": "custom", "source": "mcp (publish now)"}, first=True)
    result = scheduler.publish_now(p, file=post.path.name)
    if not result.startswith("published"):
        return {"posted": False, "error": result, "note": "The post was left in the queue."}
    state = p.load_state()
    return {"posted": True, **(state.get("last_post") or {})}


@mcp.tool()
def linkedin_delete_post(post_urn: str, profile: str = "default") -> dict:
    """Delete a published post by its URN, e.g. 'urn:li:share:7123456789'."""
    p = _profile(profile)
    token = oauth.load_token(p)
    if not token:
        return {"deleted": False, "error": f"Profile '{p.name}' isn't logged in."}
    try:
        LinkedIn(token["access_token"], api_version=p.load_state().get("api_version", "")).delete_post(post_urn)
    except LinkedInError as e:
        return {"deleted": False, "error": str(e)}
    return {"deleted": True, "post_urn": post_urn, "at": int(time.time())}


if __name__ == "__main__":
    mcp.run("stdio")
