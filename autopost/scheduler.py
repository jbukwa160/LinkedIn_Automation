"""Decides whether a profile should post right now, and publishes.

The systemd timer runs `tick` every 10 minutes. For each enabled profile:
  1. not time yet                 -> nothing
  2. outside active hours / days  -> move the next post to when the window opens
  3. daily cap reached            -> move it to tomorrow
  4. not logged in to LinkedIn    -> remind (at most every few hours), nothing else
  5. otherwise: take the next queued post (or have the AI write one), publish
     it, archive it in posted/, and schedule the next one min-max hours later.

Safety rules: a temporary problem (network, LinkedIn down, rate limit) never
throws a post away, it is retried in 15 minutes. A post LinkedIn rejects goes
to failed/. Two rejections in a row, or a permissions problem, pause the
profile for a few hours instead of burning through the queue.
"""
from __future__ import annotations

import random
import time
from datetime import datetime, time as dtime, timedelta

from . import ai, generator, oauth, postqueue
from .config import Profile
from .linkedin import AuthError, LinkedIn, LinkedInError, post_url
from .util import FileLock, desktop_notify, fmt_when, log

RETRY_TRANSIENT_MIN = 15
NEXT_AFTER_REJECTED_MIN = 5
PAUSE_AFTER_REPEATED_FAILURES_H = 3
RETRY_AI_MIN = 30
MAX_PENDING_DRAFTS = 3


# ---- time windows ----------------------------------------------------------------

def in_window(profile: Profile, dt: datetime) -> bool:
    if dt.weekday() not in profile.days:
        return False
    minute = dt.hour * 60 + dt.minute
    return any(start <= minute < end for start, end in profile.windows)


def next_window_start(profile: Profile, dt: datetime) -> datetime:
    """dt itself if it's inside a posting window, else when the next window opens."""
    if in_window(profile, dt):
        return dt
    for offset in range(8):
        day = (dt + timedelta(days=offset)).date()
        if day.weekday() not in profile.days:
            continue
        for start, _end in profile.windows:
            candidate = datetime.combine(day, dtime(start // 60, start % 60), tzinfo=profile.tz)
            if candidate > dt:
                return candidate
    return dt + timedelta(days=1)  # unreachable with a valid config


def _jitter(profile: Profile) -> float:
    return random.uniform(0, max(0.0, float(profile.cfg["schedule"]["start_jitter_minutes"])) * 60)


def _gap(profile: Profile) -> float:
    s = profile.cfg["schedule"]
    return random.uniform(float(s["min_hours"]), float(s["max_hours"])) * 3600


def describe_next(profile: Profile, state: dict, now: float | None = None) -> str:
    now = time.time() if now is None else now
    if not profile.enabled:
        return "never (profile disabled)"
    t = max(float(state.get("next_post_at") or 0), now)
    dt = datetime.fromtimestamp(t, profile.tz)
    if not in_window(profile, dt):
        t = next_window_start(profile, dt).timestamp()
    if t <= now + 60:
        return "due now (goes out at the next timer run, within ~10 min)"
    return fmt_when(t, profile.tz, now)


def estimate_times(profile: Profile, state: dict, count: int, now: float | None = None) -> list[float]:
    """Rough publish times for the next `count` posts (average gap, mid jitter)."""
    now = time.time() if now is None else now
    s = profile.cfg["schedule"]
    gap = (float(s["min_hours"]) + float(s["max_hours"])) / 2 * 3600
    mid_jitter = float(s["start_jitter_minutes"]) * 30
    t = max(float(state.get("next_post_at") or 0), now)
    per_day: dict = {}
    if state.get("day"):
        per_day[state["day"]] = int(state.get("posts_today", 0))
    out: list[float] = []
    for _ in range(count * 20):  # hard stop, can't loop forever
        if len(out) >= count:
            break
        dt = datetime.fromtimestamp(t, profile.tz)
        if not in_window(profile, dt):
            t = next_window_start(profile, dt).timestamp() + mid_jitter
            continue
        day = dt.date().isoformat()
        if per_day.get(day, 0) >= s["max_posts_per_day"]:
            tomorrow = datetime.combine(dt.date() + timedelta(days=1), dtime(0, 0), tzinfo=profile.tz)
            t = next_window_start(profile, tomorrow).timestamp() + mid_jitter
            continue
        out.append(t)
        per_day[day] = per_day.get(day, 0) + 1
        t += gap
    return out


# ---- reminders -------------------------------------------------------------------

def _remind(profile: Profile, state: dict, key: str, message: str, every_hours: float = 6.0,
            urgent: bool = False) -> None:
    """Log + desktop pop-up, at most once every `every_hours` for the same key."""
    notices = state.setdefault("notices", {})
    now = time.time()
    if now - float(notices.get(key, 0)) < every_hours * 3600:
        return
    notices[key] = now
    log.warning("[%s] %s", profile.name, message)
    if profile.cfg["notifications"]["desktop"]:
        desktop_notify(f"LinkedIn autopost ({profile.name})", message, urgent=urgent)


# ---- the tick --------------------------------------------------------------------

def tick(profile: Profile, dry_run: bool = False, now: float | None = None) -> str:
    """Do whatever is due for one profile. Returns a one-line summary."""
    lock = FileLock(profile.lock_file)
    if not lock.acquire():
        return "skipped: another run is busy with this profile"
    if dry_run:  # a dry run never pops anything up
        profile.cfg["notifications"] = {**profile.cfg["notifications"], "desktop": False}
    try:
        state = profile.load_state()
        result = _tick(profile, state, dry_run, time.time() if now is None else now)
        if not dry_run:
            profile.save_state(state)
        return result
    finally:
        lock.release()


def _tick(profile: Profile, state: dict, dry_run: bool, now: float) -> str:
    if not profile.enabled:
        return "disabled in profile.toml"
    sched = profile.cfg["schedule"]
    now_dt = datetime.fromtimestamp(now, profile.tz)

    due_at = float(state.get("next_post_at") or 0)
    if now < due_at:
        return f"waiting: next post {fmt_when(due_at, profile.tz, now)}"

    if not in_window(profile, now_dt):
        start = next_window_start(profile, now_dt).timestamp() + _jitter(profile)
        state["next_post_at"] = start
        return f"outside posting hours: next post {fmt_when(start, profile.tz, now)}"

    today = now_dt.date().isoformat()
    if state.get("day") != today:
        state["day"], state["posts_today"] = today, 0
    if int(state.get("posts_today", 0)) >= sched["max_posts_per_day"]:
        tomorrow = datetime.combine(now_dt.date() + timedelta(days=1), dtime(0, 0), tzinfo=profile.tz)
        start = next_window_start(profile, tomorrow).timestamp() + _jitter(profile)
        state["next_post_at"] = start
        return f"daily cap ({sched['max_posts_per_day']}) reached: next post {fmt_when(start, profile.tz, now)}"

    token, problem = _usable_token(profile, state)
    if not token:
        return problem

    post, why = _pick_post(profile, state, now_dt, dry_run)
    if post is None:
        return why
    if dry_run:
        return f"dry run: would publish {post.path.name} [{post.type}] {post.hook[:70]!r}"
    return _publish(profile, state, token, post, now)


def _usable_token(profile: Profile, state: dict) -> tuple[dict | None, str]:
    token = oauth.load_token(profile)
    cmd = f"./autopost.sh auth -p {profile.name}"
    if not token:
        _remind(profile, state, "needs_auth", f"Not connected to LinkedIn yet. Run: {cmd}", urgent=True)
        return None, f"waiting for LinkedIn login ({cmd})"
    days = oauth.token_days_left(token)
    if days is not None and days < 7:
        fresh = oauth.refresh_token(profile, token)
        if fresh:
            token, days = fresh, oauth.token_days_left(fresh)
    if days is not None and days <= 0:
        _remind(profile, state, "needs_auth", f"The LinkedIn login has expired. Run: {cmd}", urgent=True)
        return None, f"LinkedIn login expired ({cmd})"
    if days is not None and days < 7:
        _remind(profile, state, "token_expiring",
                f"The LinkedIn login expires in {days:.0f} days. Renew it with: {cmd}", every_hours=24)
    return token, ""


def _pick_post(profile: Profile, state: dict, now_dt: datetime, dry_run: bool):
    """(post, "") or (None, reason)."""
    post = postqueue.next_due(profile, now_dt)
    if post:
        return post, ""
    if profile.cfg["content"]["source"] == "queue_only":
        _remind(profile, state, "queue_empty",
                "The queue is empty. Add posts to queue/ or run ./autopost.sh generate", every_hours=24)
        return None, "queue empty (source = queue_only)"
    ready, why = ai.status(profile)
    if not ready:
        _remind(profile, state, "queue_empty",
                f"The queue is empty and the AI writer isn't set up: {why}", every_hours=24)
        return None, f"queue empty; AI writer not ready ({why})"
    review = bool(profile.cfg["content"]["review_ai_posts"])
    if review and len(postqueue.files(profile.drafts_dir)) >= MAX_PENDING_DRAFTS:
        return None, "queue empty; AI drafts are waiting for your review in drafts/"
    if dry_run:
        return None, "dry run: queue empty, would ask the AI to write a post"
    try:
        body, meta = generator.generate_post(profile, state=state)
    except ai.AIError as e:
        state["next_post_at"] = time.time() + RETRY_AI_MIN * 60
        _remind(profile, state, "ai_error", f"The AI writer failed: {e}", every_hours=3)
        return None, f"AI writer failed, retrying in {RETRY_AI_MIN} min: {e}"
    if review:
        draft = postqueue.add(profile, body, meta, folder=profile.drafts_dir)
        _remind(profile, state, "draft_ready", f"New AI draft to review: drafts/{draft.path.name}", every_hours=1)
        return None, f"AI draft saved for review: drafts/{draft.path.name}"
    post = postqueue.add(profile, body, meta)
    log.info("[%s] AI wrote %s", profile.name, post.path.name)
    return post, ""


def _publish(profile: Profile, state: dict, token: dict, post: postqueue.Post, now: float) -> str:
    li_cfg = profile.cfg["linkedin"]
    client = LinkedIn(
        token["access_token"],
        api_version=li_cfg["api_version"] or state.get("api_version", ""),
        author_urn=li_cfg["author_urn"] or token.get("author_urn") or "",
    )
    visibility = (post.meta.get("visibility") or li_cfg["visibility"]).upper()
    cmd = f"./autopost.sh auth -p {profile.name}"
    note = ""
    try:
        urn = client.create_post(post.body, visibility=visibility)
    except AuthError as e:
        state["next_post_at"] = now + 30 * 60
        _remind(profile, state, "needs_auth", f"LinkedIn rejected the login. Run: {cmd}", urgent=True)
        return f"LinkedIn rejected the login ({e}); {post.path.name} stays queued"
    except LinkedInError as e:
        if e.is_duplicate:
            urn = ""
            note = "LinkedIn reported this text as a duplicate: it was most likely published on an earlier attempt."
        elif e.transient:
            state["next_post_at"] = now + RETRY_TRANSIENT_MIN * 60
            log.warning("[%s] temporary problem, retry in %d min: %s", profile.name, RETRY_TRANSIENT_MIN, e)
            return f"temporary problem, {post.path.name} stays queued, retry in {RETRY_TRANSIENT_MIN} min: {e}"
        elif e.status == 403:
            state["next_post_at"] = now + PAUSE_AFTER_REPEATED_FAILURES_H * 3600
            _remind(profile, state, "forbidden", f"LinkedIn refused to post (permissions): {e}", urgent=True)
            return f"LinkedIn refused (403), paused {PAUSE_AFTER_REPEATED_FAILURES_H} h; {post.path.name} stays queued"
        else:
            dest = postqueue.mark_failed(profile, post, e, datetime.fromtimestamp(now, profile.tz))
            failures = int(state.get("consecutive_failures", 0)) + 1
            state["consecutive_failures"] = failures
            if failures >= 2:
                state["next_post_at"] = now + PAUSE_AFTER_REPEATED_FAILURES_H * 3600
                _remind(profile, state, "repeated_failures",
                        f"{failures} posts in a row were rejected; pausing {PAUSE_AFTER_REPEATED_FAILURES_H} h. "
                        f"Last error: {e}", every_hours=0, urgent=True)
            else:
                state["next_post_at"] = now + NEXT_AFTER_REJECTED_MIN * 60
                _remind(profile, state, "rejected", f"LinkedIn rejected {dest.name}: {e}", every_hours=0, urgent=True)
            return f"rejected by LinkedIn, moved to failed/{dest.name}: {e}"
    finally:
        if client.api_version and client.api_version != state.get("api_version"):
            state["api_version"] = client.api_version

    url = post_url(urn)
    dest = postqueue.mark_posted(profile, post, urn, url, datetime.fromtimestamp(now, profile.tz), note)
    state["consecutive_failures"] = 0
    state["posts_today"] = int(state.get("posts_today", 0)) + 1
    state["last_post_at"] = now
    state["last_post"] = {"file": dest.name, "urn": urn, "url": url}
    state["next_post_at"] = now + _gap(profile)
    history = state.setdefault("history", [])
    history.append({"at": datetime.fromtimestamp(now, profile.tz).isoformat(timespec="seconds"),
                    "file": dest.name, "type": post.type, "urn": urn, "url": url})
    del history[:-50]
    log.info("[%s] Published %s -> %s", profile.name, dest.name, url or "(no id returned)")
    notes = profile.cfg["notifications"]
    if notes["desktop"] and notes["on_post"]:
        desktop_notify(f"Posted to LinkedIn ({profile.name})", post.hook)
    return f"published {dest.name} {url}"


def publish_now(profile: Profile, file: str | None = None) -> str:
    """Publish the next queued post (or a given queue file) immediately, ignoring the schedule."""
    lock = FileLock(profile.lock_file)
    if not lock.acquire(wait_seconds=30):
        return "busy: another run is working on this profile, try again in a minute"
    try:
        state = profile.load_state()
        token, problem = _usable_token(profile, state)
        if not token:
            profile.save_state(state)
            return problem
        now = time.time()
        if file:
            path = profile.queue_dir / file
            if not path.exists():
                return f"no such file in queue/: {file}"
            post = postqueue.load(path)
        else:
            post = postqueue.next_due(profile, datetime.fromtimestamp(now, profile.tz))
            if post is None:
                return "the queue is empty"
        today = datetime.fromtimestamp(now, profile.tz).date().isoformat()
        if state.get("day") != today:
            state["day"], state["posts_today"] = today, 0
        result = _publish(profile, state, token, post, now)
        profile.save_state(state)
        return result
    finally:
        lock.release()
