"""Command line.   ./autopost.sh <command> [-p PROFILE] [options]

Run ./autopost.sh --help (or <command> --help) for the list.
"""
from __future__ import annotations

import argparse
import importlib.util
import platform
import re
import shutil
import subprocess
import sys
import textwrap
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import __version__, ai, generator, oauth, postqueue, scheduler
from .config import ENV_FILE, PROFILES_DIR, ROOT, ConfigError, Profile, list_profiles, load_env_file
from .linkedin import MAX_POST_CHARS, LinkedIn, LinkedInError, to_little_text
from .util import FileLock, fmt_when, log, setup_logging

TIMER = "linkedin-autopost.timer"


# ---- helpers ---------------------------------------------------------------------

def _one_profile(args) -> Profile:
    name = getattr(args, "profile", None)
    if not name:
        names = list_profiles()
        if "default" in names or not names:
            name = "default"
        elif len(names) == 1:
            name = names[0]
        else:
            raise ConfigError(f"There are several profiles ({', '.join(names)}); choose one with -p NAME.")
    return Profile(name)


def _timer_state() -> str:
    """What runs `tick` on this machine: the systemd timer (Linux), a cron job (macOS), Task Scheduler (WSL)."""
    if "microsoft" in platform.release().lower():
        return "n/a on WSL (Windows Task Scheduler runs it, see CLAUDE.md)"
    if shutil.which("systemctl"):
        try:
            r = subprocess.run(["systemctl", "--user", "is-active", TIMER], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        state = r.stdout.strip() or "unknown"
        if state == "active":
            return "running (checks every 10 min)"
        return f"{state}: install it with deploy/install.sh"
    if shutil.which("crontab"):
        try:
            r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        jobs = [line for line in r.stdout.splitlines()
                if "autopost" in line and "tick" in line and not line.lstrip().startswith("#")]
        return "running (cron job)" if jobs else "no cron job yet (see CLAUDE.md)"
    return "n/a (no systemd or cron here)"


def _parse_when(spec: str, profile: Profile) -> float:
    spec = spec.strip().lower()
    now = time.time()
    if spec == "now":
        return now
    m = re.fullmatch(r"\+\s*(?:(\d+(?:\.\d+)?)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?", spec)
    if spec.startswith("+") and m and (m.group(1) or m.group(2)):
        return now + float(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", spec)
    if m:
        today = datetime.now(profile.tz)
        dt = today.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if dt.timestamp() <= now:
            dt += timedelta(days=1)
        return dt.timestamp()
    try:
        dt = datetime.fromisoformat(spec)
    except ValueError:
        raise ConfigError(f"Can't read '{spec}'. Use: now, +90m, +2h, +1h30m, 21:15 or 2026-12-24T09:00") from None
    return (dt if dt.tzinfo else dt.replace(tzinfo=profile.tz)).timestamp()


def _read_post_input(args) -> tuple[dict, str]:
    if getattr(args, "file", None):
        text = Path(args.file).read_text(encoding="utf-8")
    elif getattr(args, "text", None):
        text = args.text
    else:
        if sys.stdin.isatty():
            print("Paste the post, then press Ctrl+D:", file=sys.stderr)
        text = sys.stdin.read()
    return postqueue.parse_text(text)


# ---- commands --------------------------------------------------------------------

def cmd_status(args) -> int:
    names = [args.profile] if args.profile else list_profiles()
    print(f"LinkedIn autopost {__version__}   timer: {_timer_state()}\n")
    if not names:
        print("No profiles yet. Create one: ./autopost.sh new-profile NAME")
        return 1
    for name in names:
        try:
            p = Profile(name)
        except ConfigError as e:
            print(f"# {name}: CONFIG ERROR - {e}\n")
            continue
        state = p.load_state()
        s = p.cfg["schedule"]
        token = oauth.load_token(p)
        if not token:
            account = f"NOT CONNECTED -> run ./autopost.sh auth -p {p.name}"
            next_post = "waiting for LinkedIn login"
        else:
            days = oauth.token_days_left(token)
            who = token.get("name") or token.get("author_urn") or "connected"
            if days is None:
                account = who
            elif days <= 0:
                account = f"{who}  LOGIN EXPIRED -> ./autopost.sh auth -p {p.name}"
            else:
                account = f"{who}  (login valid {days:.0f} more days)"
            next_post = scheduler.describe_next(p, state)
        queue = postqueue.list_posts(p.queue_dir)
        ai_ready, ai_desc = ai.status(p)
        print(f"# {p.name}: {p.label}{'' if p.enabled else '   [DISABLED]'}")
        print(f"  Account:    {account}")
        print(f"  Schedule:   every {s['min_hours']:g}-{s['max_hours']:g} h, {s['active_hours']} "
              f"({p.cfg['schedule']['timezone'] or 'local time'}), max {s['max_posts_per_day']}/day")
        print(f"  Next post:  {next_post}")
        if state.get("last_post_at"):
            last = state.get("last_post", {})
            print(f"  Last post:  {fmt_when(state['last_post_at'], p.tz)}  {last.get('url', '')}")
        else:
            print("  Last post:  none yet")
        head = f" (next: {queue[0].path.name})" if queue else ""
        print(f"  Queue:      {len(queue)} waiting{head}")
        print(f"  Archive:    {len(postqueue.files(p.posted_dir))} posted, {len(postqueue.files(p.failed_dir))} failed, "
              f"{len(postqueue.files(p.drafts_dir))} drafts to review")
        print(f"  AI writer:  {ai_desc}{'' if ai_ready else '  (posting from the queue only)'}")
        print()
    return 0


def cmd_tick(args) -> int:
    names = [args.profile] if args.profile else list_profiles()
    rc = 0
    for name in names:
        try:
            p = Profile(name)
        except ConfigError as e:
            log.error("[%s] config error: %s", name, e)
            rc = 1
            continue
        try:
            log.info("[%s] %s", name, scheduler.tick(p, dry_run=args.dry_run))
        except Exception:  # one broken profile must not stop the others
            log.exception("[%s] unexpected error", name)
            rc = 1
    return rc


def cmd_post_now(args) -> int:
    p = _one_profile(args)
    result = scheduler.publish_now(p, file=args.file)
    print(result)
    return 0 if result.startswith("published") else 1


def cmd_auth(args) -> int:
    p = _one_profile(args)
    print(f"Logging in profile '{p.name}'. LinkedIn will use whichever account is signed in to your browser;")
    print("to connect a different account, use a private window or sign out of LinkedIn first.\n")
    token = oauth.run_login(p, open_browser=not args.no_browser, timeout=args.timeout, log=print)
    print(f"\nDone. Profile '{p.name}' posts as {token.get('name')} ({token['author_urn']}).")
    print(f"The login lasts {oauth.token_days_left(token):.0f} days; renew it before then with the same command.")
    return 0


def cmd_logout(args) -> int:
    p = _one_profile(args)
    if p.token_file.exists():
        p.token_file.unlink()
        print(f"Removed the LinkedIn login for profile '{p.name}'.")
    else:
        print(f"Profile '{p.name}' wasn't logged in.")
    return 0


def cmd_whoami(args) -> int:
    p = _one_profile(args)
    token = oauth.load_token(p)
    if not token:
        print(f"Not logged in. Run ./autopost.sh auth -p {p.name}")
        return 1
    me = LinkedIn(token["access_token"]).me()
    days = oauth.token_days_left(token)
    print(f"Profile '{p.name}' posts as: {me.get('name')} (urn:li:person:{me.get('sub')})")
    if days is not None:
        print(f"Login valid for {days:.1f} more days.")
    return 0


def cmd_queue(args) -> int:
    p = _one_profile(args)
    state = p.load_state()
    queue = postqueue.list_posts(p.queue_dir)
    times = scheduler.estimate_times(p, state, len(queue)) if oauth.load_token(p) else []
    print(f"Queue for '{p.name}': {len(queue)} posts" + ("" if times else "  (publishing starts after login)"))
    for i, post in enumerate(queue):
        when = f"~{datetime.fromtimestamp(times[i], p.tz):%a %d %b %H:%M}" if i < len(times) else ""
        extra = f"  not before {post.meta['not_before']}" if post.meta.get("not_before") else ""
        print(f"  {i + 1:>2}. {when:<17} [{post.type}] {post.path.name}  ({len(post.body)} chars){extra}")
        print(f"      {post.hook[:100]}")
        if args.full:
            print(textwrap.indent(post.body, "      | ") + "\n")
    drafts = postqueue.list_posts(p.drafts_dir)
    if drafts:
        print(f"\nDrafts waiting for review ({p.drafts_dir}): move a file into queue/ to approve it.")
        for post in drafts:
            print(f"   - {post.path.name} [{post.type}] {post.hook[:80]}")
    return 0


def cmd_add(args) -> int:
    p = _one_profile(args)
    meta, body = _read_post_input(args)
    if not body:
        print("Nothing to add: the post is empty.")
        return 1
    if len(body) > MAX_POST_CHARS:
        print(f"Too long: {len(body)} characters (LinkedIn allows {MAX_POST_CHARS}).")
        return 1
    meta.setdefault("type", args.type)
    meta.setdefault("added_at", datetime.now(p.tz).isoformat(timespec="seconds"))
    if args.not_before:
        meta["not_before"] = args.not_before
    post = postqueue.add(p, body, meta, first=args.first)
    print(f"Added queue/{post.path.name} ({len(body)} characters).")
    return 0


def cmd_generate(args) -> int:
    p = _one_profile(args)
    to_drafts = args.drafts or bool(p.cfg["content"]["review_ai_posts"])
    folder = p.drafts_dir if to_drafts else p.queue_dir
    lock = FileLock(p.lock_file)
    if not lock.acquire(wait_seconds=60):
        print("Busy: the scheduler is working on this profile, try again in a minute.")
        return 1
    try:
        state = p.load_state()
        for i in range(max(1, args.count)):
            body, meta = generator.generate_post(p, post_type=args.type, topic=args.topic, state=state)
            if args.print_only:
                print(f"----- [{meta['type']}] {meta['topic']} ({len(body)} chars)\n{body}\n")
            else:
                post = postqueue.add(p, body, meta, folder=folder)
                print(f"Saved {folder.name}/{post.path.name} [{meta['type']}]  {post.hook[:80]}")
        if not args.print_only:
            p.save_state(state)
    finally:
        lock.release()
    return 0


def cmd_preview(args) -> int:
    if args.file:
        meta, body = postqueue.parse_text(Path(args.file).read_text(encoding="utf-8"))
    else:
        meta, body = postqueue.parse_text(sys.stdin.read())
    hook = next((line for line in body.splitlines() if line.strip()), "")
    print(f"{len(body)} characters (LinkedIn limit {MAX_POST_CHARS})  {'OK' if 0 < len(body) <= MAX_POST_CHARS else 'TOO LONG'}")
    print(f"Type: {meta.get('type', 'custom')}")
    print(f"First line (shown before 'see more'): {hook}")
    print("\n--- sent to LinkedIn as ---")
    print(to_little_text(body))
    return 0


def cmd_delete(args) -> int:
    p = _one_profile(args)
    token = oauth.load_token(p)
    if not token:
        print(f"Not logged in. Run ./autopost.sh auth -p {p.name}")
        return 1
    LinkedIn(token["access_token"], api_version=p.load_state().get("api_version", "")).delete_post(args.urn)
    print(f"Deleted {args.urn}")
    return 0


def cmd_reschedule(args) -> int:
    p = _one_profile(args)
    ts = _parse_when(args.when, p)
    lock = FileLock(p.lock_file)
    if not lock.acquire(wait_seconds=30):
        print("Busy, try again in a minute.")
        return 1
    try:
        state = p.load_state()
        state["next_post_at"] = ts
        p.save_state(state)
    finally:
        lock.release()
    print(f"Next post for '{p.name}': {scheduler.describe_next(p, p.load_state())}")
    return 0


def cmd_profiles(args) -> int:
    names = list_profiles()
    if not names:
        print("No profiles. Create one: ./autopost.sh new-profile NAME")
    for name in names:
        try:
            p = Profile(name)
        except ConfigError as e:
            print(f"  {name:<16} CONFIG ERROR: {e}")
            continue
        token = oauth.load_token(p)
        who = (token or {}).get("name") or ("connected" if token else "not logged in")
        print(f"  {name:<16} {'enabled ' if p.enabled else 'disabled'}  {who:<28} {p.label}")
    return 0


def cmd_new_profile(args) -> int:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.name):
        print("Use letters, digits, '-', '_' or '.' for the profile name.")
        return 1
    src, dst = PROFILES_DIR / args.source, PROFILES_DIR / args.name
    if not (src / "profile.toml").exists():
        print(f"No profile or template '{args.source}' to copy from.")
        return 1
    if dst.exists():
        print(f"Profile '{args.name}' already exists.")
        return 1
    dst.mkdir(parents=True)
    for item in ("profile.toml", "style.md", "topics.txt"):
        if (src / item).exists():
            shutil.copy2(src / item, dst / item)
    if (src / "post_types").is_dir():
        shutil.copytree(src / "post_types", dst / "post_types")
    for folder in ("queue", "drafts", "posted", "failed"):
        (dst / folder).mkdir()
    print(f"Created profiles/{args.name}/ (copied from '{args.source}'). Next:")
    print(f"  1. Edit profiles/{args.name}/profile.toml and style.md")
    print(f"  2. ./autopost.sh auth -p {args.name}    (sign in as the account this profile should post as)")
    print(f"  3. Put posts in profiles/{args.name}/queue/ or add an AI key and let it write them")
    return 0


def cmd_post_types(args) -> int:
    p = _one_profile(args)
    weights = {k.lower(): v for k, v in p.cfg["content"]["post_types"].items()}
    files = generator.post_type_files(p)
    print(f"Post types for '{p.name}' (weight = how often the AI picks it; 0 = only on request):")
    for name, path in sorted(files.items()):
        first = next((line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()), "")
        where = "profile" if path.parent.parent == p.dir else "built-in"
        print(f"  {name:<16} weight {weights.get(name, 0):<4g} {where:<8}  {first[:70]}")
    return 0


def _check_linkedin_app(p: Profile, cid: str, secret: str) -> list[tuple[bool | None, str, str]]:
    """Check the LinkedIn app from the outside, without logging in or posting anything."""
    out: list[tuple[bool | None, str, str]] = []
    redirect = oauth.redirect_uri(p)
    try:  # an app-token request: LinkedIn checks the ID and Secret before saying "not allowed"
        r = requests.post(oauth.TOKEN_URL, timeout=20, data={
            "grant_type": "client_credentials", "client_id": cid, "client_secret": secret})
        try:
            error = r.json().get("error", "")
        except ValueError:
            error = ""
        if r.status_code == 200 or error == "access_denied":
            out.append((True, "LinkedIn Client ID / Secret accepted", ""))
        elif error == "invalid_client_id":
            out.append((False, "LinkedIn doesn't know this Client ID", "copy it again from the app's Auth tab into .env"))
        elif error == "invalid_client":
            out.append((False, "LinkedIn rejected the Client Secret", "copy it again from the app's Auth tab into .env"))
        else:
            out.append((None, f"LinkedIn Client ID / Secret: unexpected answer ({r.status_code})", r.text[:160]))
    except requests.RequestException as e:
        out.append((None, "LinkedIn Client ID / Secret: can't reach LinkedIn", str(e)))
    try:
        url = oauth.AUTH_URL + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": cid, "redirect_uri": redirect, "state": "doctor",
            "scope": p.cfg["linkedin"]["scopes"]})
        r = requests.get(url, timeout=20, allow_redirects=False, headers={"User-Agent": "Mozilla/5.0"})
        location = r.headers.get("location", "")
        if "does not match the registered value" in r.text:
            out.append((False, f"redirect URL {redirect}", "add it in the LinkedIn app: Auth tab -> Authorized redirect URLs"))
        elif location.startswith(redirect) and "error=" in location:
            err = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
            why = (err.get("error_description") or err.get("error") or ["?"])[0]
            out.append((False, f"LinkedIn app products: {why}",
                        "Products tab: add 'Share on LinkedIn' and 'Sign In with LinkedIn using OpenID Connect'"))
        elif "something went wrong" in r.text.lower():
            out.append((False, "LinkedIn shows an error page for this app", "open http://localhost:8765 after `auth` to see it"))
        else:
            out.append((True, f"redirect URL {redirect} registered", ""))
    except requests.RequestException as e:
        out.append((None, "redirect URL: can't reach LinkedIn", str(e)))
    return out


def cmd_doctor(args) -> int:
    problems = 0

    def line(ok: bool | None, label: str, hint: str = "") -> None:
        nonlocal problems
        problems += ok is False
        mark = {True: " ok ", False: "FIX ", None: "  - "}[ok]
        print(f"  [{mark}] {label}" + (f"\n          -> {hint}" if hint and ok is not True else ""))

    print("This machine")
    line(sys.version_info >= (3, 11), f"Python {platform.python_version()}", "" if sys.version_info >= (3, 11) else "needs Python 3.11 or newer")
    line((ROOT / ".venv").is_dir(), ".venv", "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt")
    for module, why in (("requests", "required"), ("anthropic", "only for the Claude AI writer"), ("mcp", "only for mcp_server.py")):
        found = importlib.util.find_spec(module) is not None
        line(True if found else (False if module == "requests" else None), f"package {module} ({why})",
             "" if found else ".venv/bin/pip install -r requirements.txt")
    line(ENV_FILE.exists(), ".env", "cp .env.example .env && chmod 600 .env, then add the LinkedIn app's Client ID and Secret")
    timer = _timer_state()
    line(True if timer.startswith("running") else (None if timer.startswith(("n/a", "unknown")) else False), f"timer: {timer}",
         "" if timer.startswith("running") else "Linux: deploy/install.sh   macOS: a cron entry (see CLAUDE.md)")

    names = [args.profile] if args.profile else list_profiles()
    if not names:
        line(False, "no profiles yet", "./autopost.sh new-profile YOUR_NAME")
    apps_checked: dict = {}
    for name in names:
        print(f"\nProfile '{name}'")
        try:
            p = Profile(name)
        except ConfigError as e:
            line(False, "profile.toml", str(e))
            continue
        line(True, f"profile.toml is valid ({'enabled' if p.enabled else 'disabled'}, {p.cfg['schedule']['timezone'] or 'local time'})")
        try:
            cid, secret = p.app_credentials()
        except ConfigError as e:
            line(False, "LinkedIn app credentials", str(e))
            continue
        if (cid, secret) not in apps_checked:
            apps_checked[(cid, secret)] = _check_linkedin_app(p, cid, secret)
        for result in apps_checked[(cid, secret)]:
            line(*result)
        token = oauth.load_token(p)
        if not token:
            line(False, "not logged in to LinkedIn", f"./autopost.sh auth -p {p.name}")
        else:
            days = oauth.token_days_left(token)
            try:
                me = LinkedIn(token["access_token"]).me()
                left = "" if days is None else f", {days:.0f} days left"
                line(days is None or days > 7, f"logged in as {me.get('name')}{left}",
                     "" if days is None or days > 7 else f"renew soon: ./autopost.sh auth -p {p.name}")
            except LinkedInError as e:
                line(False, f"LinkedIn login doesn't work: {e}", f"./autopost.sh auth -p {p.name}")
        queued = len(postqueue.files(p.queue_dir))
        ai_ready, ai_desc = ai.status(p)
        line(bool(queued or ai_ready), f"{queued} posts queued; AI writer: {ai_desc}",
             "" if queued or ai_ready else f"add posts to profiles/{p.name}/queue/ or an AI key to .env")
    print("\nAll good." if not problems else f"\n{problems} thing(s) to fix.")
    return 0 if not problems else 1


# ---- parser ----------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autopost",
        description="Queue, schedule and publish LinkedIn posts for one or more profiles.",
        epilog="Most used: status | queue | add | post-now | auth | generate. Logs: logs/autopost.log",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="more logging")
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def command(name: str, help_text: str, fn, profile: str | None = "one") -> argparse.ArgumentParser:
        cp = sub.add_parser(name, help=help_text, description=help_text)
        if profile == "one":
            cp.add_argument("-p", "--profile", help="profile name (default: 'default')")
        elif profile == "all":
            cp.add_argument("-p", "--profile", help="only this profile (default: every profile)")
        cp.set_defaults(func=fn)
        return cp

    command("doctor", "Check the whole setup (Python, .env, LinkedIn app, login, timer) and say what to fix.", cmd_doctor, "all")
    command("status", "Show account, schedule and queue for each profile.", cmd_status, "all")
    c = command("tick", "Publish whatever is due now (the timer runs this every 10 min).", cmd_tick, "all")
    c.add_argument("--dry-run", action="store_true", help="say what would happen, change nothing")
    c = command("post-now", "Publish the next queued post right now, ignoring the schedule.", cmd_post_now)
    c.add_argument("--file", help="publish this file from queue/ instead of the next one")
    c = command("auth", "Log in to LinkedIn for a profile (also: switch its account, renew the login).", cmd_auth)
    c.add_argument("--no-browser", action="store_true", help="don't open a browser, just print the link")
    c.add_argument("--timeout", type=float, default=None, help="give up after this many seconds")
    command("logout", "Forget a profile's LinkedIn login.", cmd_logout)
    command("whoami", "Check that a profile's LinkedIn login works.", cmd_whoami)
    c = command("queue", "List queued posts with estimated publish times.", cmd_queue)
    c.add_argument("--full", action="store_true", help="show the whole text of each post")
    c = command("add", "Add a post to the queue (text, --file, or paste via stdin).", cmd_add)
    c.add_argument("text", nargs="?", help="the post text (or use --file / stdin)")
    c.add_argument("--file", help="read the post from this file (a '---' header is kept)")
    c.add_argument("--type", default="custom", help="post type label (default: custom)")
    c.add_argument("--first", action="store_true", help="put it at the front of the queue")
    c.add_argument("--not-before", help="don't publish before this local time, e.g. 2026-12-24T09:00")
    c = command("generate", "Have the AI write new posts into the queue (needs an AI key).", cmd_generate)
    c.add_argument("-n", "--count", type=int, default=1, help="how many posts (default 1)")
    c.add_argument("--type", help="post type, e.g. tip, insight, list (default: random by weight)")
    c.add_argument("--topic", help="what to write about (default: topics.txt / AI's choice)")
    c.add_argument("--drafts", action="store_true", help="save to drafts/ for review instead of queue/")
    c.add_argument("--print", dest="print_only", action="store_true", help="only print, don't save")
    c = command("preview", "Show a post's length and how it will be sent to LinkedIn.", cmd_preview, None)
    c.add_argument("file", nargs="?", help="post file (default: read stdin)")
    c = command("delete", "Delete a published post by its URN.", cmd_delete)
    c.add_argument("urn", help="e.g. urn:li:share:7123456789")
    c = command("reschedule", "Change when the next post goes out.", cmd_reschedule)
    c.add_argument("when", help="now | +90m | +2h | 21:15 | 2026-12-24T09:00")
    command("profiles", "List profiles and which account each posts as.", cmd_profiles, None)
    c = command("new-profile", "Create a profile for another account or posting style.", cmd_new_profile, None)
    c.add_argument("name")
    c.add_argument("--from", dest="source", default="_template",
                   help="copy settings from this profile (default: the blank _template)")
    command("post-types", "List the available post types and their weights.", cmd_post_types)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    args = build_parser().parse_args(argv)
    setup_logging(verbose=args.verbose)
    try:
        return int(args.func(args) or 0)
    except (ConfigError, LinkedInError, ai.AIError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
