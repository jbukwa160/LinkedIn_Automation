"""Offline tests. Never talks to LinkedIn or an AI, never touches your real profiles.

    .venv/bin/python tests/run_tests.py

Builds throwaway profiles in a temp folder, replaces the LinkedIn API with a fake,
and checks the scheduler's rules, failure handling, text escaping, the AI writer
plumbing and the login flow. Run it after changing anything in autopost/.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="autopost-tests-"))
os.environ["AUTOPOST_PROFILES_DIR"] = str(TMP / "profiles")
os.environ["AUTOPOST_LOG_DIR"] = str(TMP / "logs")
os.environ["AUTOPOST_NO_DESKTOP"] = "1"
os.environ.setdefault("LINKEDIN_CLIENT_ID", "test-client-id")
os.environ.setdefault("LINKEDIN_CLIENT_SECRET", "test-client-secret")
for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
    os.environ.pop(key, None)
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from autopost import ai, generator, linkedin, oauth, postqueue, scheduler  # noqa: E402
from autopost.config import ConfigError, Profile, parse_days, parse_windows  # noqa: E402

passed = 0


def check(cond, label):
    global passed
    if not cond:
        raise AssertionError(label)
    passed += 1
    print(f"  ok  {label}")


# ---- a test profile built from the template ---------------------------------------
pdir = TMP / "profiles" / "t"
pdir.mkdir(parents=True)
shutil.copy(ROOT / "profiles/_template/profile.toml", pdir / "profile.toml")
shutil.copy(ROOT / "profiles/_template/style.md", pdir / "style.md")
(pdir / "topics.txt").write_text("tip | Testing topic one\nA plain topic line\n")
P = lambda: Profile("t")  # noqa: E731  (fresh load each time, like separate timer runs)
for i in range(1, 7):
    postqueue.add(P(), f"Test post number {i} (with brackets) about testing.\n\nSecond paragraph.\n\n#AI #Testing",
                  {"type": "tip"})
tz = P().tz


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


# ---- fake LinkedIn API ---------------------------------------------------------------
def resp(status, body="", headers=None):
    r = requests.Response()
    r.status_code = status
    r._content = body.encode()
    r.headers.update(headers or {})
    return r


calls = []
mode = {"create": "ok", "max_version": "202610"}
counter = [7000]


def fake_send(self, method, url, **kw):
    calls.append((method, url, kw.get("headers", {}).get("LinkedIn-Version"), kw.get("json")))
    if url.endswith("/v2/userinfo"):
        return resp(200, json.dumps({"sub": "abc123", "name": "Test Person"}))
    version = kw["headers"]["LinkedIn-Version"]
    if version > mode["max_version"]:
        return resp(426, '{"status":426,"code":"NONEXISTENT_VERSION","message":"Requested version %s is not active"}' % version)
    m = mode["create"]
    if m == "ok":
        counter[0] += 1
        return resp(201, "", {"x-restli-id": f"urn:li:share:{counter[0]}"})
    return {
        "transient": lambda: resp(503, "busy"),
        "reject": lambda: resp(400, '{"message":"bad field"}'),
        "forbidden": lambda: resp(403, '{"message":"no"}'),
        "dup": lambda: resp(422, '{"message":"Content is a duplicate of urn:li:share:1"}'),
        "auth": lambda: resp(401, '{"message":"expired"}'),
    }[m]()


linkedin.LinkedIn._send = fake_send

try:
    print("config parsing")
    check(parse_windows("07:00-24:00") == [(420, 1440)], "window 07-24")
    check(parse_windows("08:00-12:00, 17:00-22:00") == [(480, 720), (1020, 1320)], "two windows")
    check(parse_windows("") == [(0, 1440)], "empty = all day")
    check(parse_days(["mon-fri"]) == {0, 1, 2, 3, 4} and parse_days("weekends") == {5, 6}, "days")
    for bad in ("25:00-26:00", "10:00-09:00", "7-9"):
        try:
            parse_windows(bad)
            check(False, f"bad window {bad}")
        except ConfigError:
            check(True, f"rejects window {bad!r}")

    print("little text")
    lt = linkedin.to_little_text("Hi (x) #AI, C# and #1042 @a_b *c* ~d [e] {f} <g> |h| \\i")
    check("{hashtag|\\#|AI}" in lt and "C\\#" in lt and "\\#1042" in lt, "hashtags vs C#/#1042")
    check(all(s in lt for s in ("\\(x\\)", "\\@a\\_b", "\\*c\\*", "\\~d", "\\[e\\]", "\\{f\\}", "\\<g\\>", "\\|h\\|", "\\\\i")),
          "reserved characters escaped")

    print("scheduler: no login")
    r = scheduler.tick(P(), now=at(2026, 12, 18, 10))
    check(r.startswith("waiting for LinkedIn login"), f"no token -> {r}")
    check(len(postqueue.files(P().queue_dir)) == 6, "nothing consumed without a login")
    oauth.save_token(P(), {"access_token": "T", "expires_at": int(time.time()) + 50 * 86400,
                           "author_urn": "urn:li:person:abc123", "name": "Test Person"})
    check(oct(P().token_file.stat().st_mode & 0o777) == "0o600", "token file is private (600)")

    print("scheduler: posting window + publish")
    r = scheduler.tick(P(), now=at(2026, 12, 18, 3, 0))
    st = P().load_state()
    check(r.startswith("outside posting hours"), f"03:00 -> {r}")
    check(at(2026, 12, 18, 7) <= st["next_post_at"] <= at(2026, 12, 18, 7, 40), "next post lands 07:00-07:40")
    r = scheduler.tick(P(), now=st["next_post_at"] + 60)
    st = P().load_state()
    check(r.startswith("published 0001-"), f"publish -> {r}")
    check(st["api_version"] == "202610", "API version fallback found 202610")
    sent = calls[-1][3]
    check(sent["author"] == "urn:li:person:abc123" and sent["visibility"] == "PUBLIC", "author + visibility")
    check("{hashtag|\\#|AI}" in sent["commentary"] and "\\(with brackets\\)" in sent["commentary"], "text sent as little text")
    gap_h = (st["next_post_at"] - st["last_post_at"]) / 3600
    check(2.0 <= gap_h <= 3.0, f"next gap {gap_h:.2f} h is within 2-3 h")
    posted = postqueue.list_posts(P().posted_dir)
    check(len(posted) == 1 and posted[0].meta["urn"].startswith("urn:li:share:")
          and posted[0].meta["url"].startswith("https://www.linkedin.com/feed/update/"), "archived with URN + URL")
    check(st["posts_today"] == 1 and st["day"] == "2026-12-18", "daily counter")
    n_calls = len(calls)
    r = scheduler.tick(P(), now=st["last_post_at"] + 600)
    check(r.startswith("waiting") and len(calls) == n_calls, "not due -> no API call")
    r = scheduler.tick(P(), now=st["next_post_at"] + 1)
    check(r.startswith("published 0002-") and calls[-1][2] == "202610", "second post reuses the cached version")

    print("scheduler: failures never lose posts")
    mode["create"] = "transient"
    st = P().load_state()
    due = st["next_post_at"] + 1
    r = scheduler.tick(P(), now=due)
    st = P().load_state()
    check("stays queued" in r and abs(st["next_post_at"] - (due + 15 * 60)) < 2, "503 -> post kept, retry in 15 min")
    check(postqueue.files(P().queue_dir)[0].name.startswith("0003-"), "post 0003 still first in the queue")
    mode["create"] = "auth"
    r = scheduler.tick(P(), now=st["next_post_at"] + 1)
    check("rejected the login" in r and postqueue.files(P().queue_dir)[0].name.startswith("0003-"), "401 -> post kept")
    mode["create"] = "forbidden"
    st = P().load_state()
    r = scheduler.tick(P(), now=st["next_post_at"] + 1)
    st2 = P().load_state()
    check("403" in r and postqueue.files(P().queue_dir)[0].name.startswith("0003-")
          and st2["next_post_at"] - st["next_post_at"] > 2.9 * 3600, "403 -> post kept, pause 3 h")
    mode["create"] = "reject"
    r = scheduler.tick(P(), now=st2["next_post_at"] + 1)
    st3 = P().load_state()
    check(r.startswith("rejected") and len(postqueue.files(P().failed_dir)) == 1 and st3["consecutive_failures"] == 1,
          "400 -> failed/, next post in 5 min")
    r = scheduler.tick(P(), now=st3["next_post_at"] + 1)
    st4 = P().load_state()
    check(st4["consecutive_failures"] == 2 and st4["next_post_at"] - st3["next_post_at"] > 2.9 * 3600,
          "second rejection in a row -> pause 3 h")
    check("bad field" in postqueue.list_posts(P().failed_dir)[0].meta["error"], "error recorded in the failed/ file")
    mode["create"] = "dup"
    r = scheduler.tick(P(), now=st4["next_post_at"] + 1)
    dup = [p for p in postqueue.list_posts(P().posted_dir) if p.meta.get("note")]
    check(r.startswith("published") and dup and "duplicate" in dup[0].meta["note"], "422 duplicate -> treated as already posted")
    mode["create"] = "ok"
    check(P().load_state()["consecutive_failures"] == 0, "success resets the failure counter")

    print("scheduler: daily cap, not_before, dry run")
    st = P().load_state()
    st["posts_today"] = 10
    P().save_state(st)
    r = scheduler.tick(P(), now=st["next_post_at"] + 1)
    check(r.startswith("daily cap"), f"cap -> {r}")
    nxt = P().load_state()["next_post_at"]
    check(datetime.fromtimestamp(nxt, tz).date().isoformat() == "2026-12-19", "cap -> moved to the next day")
    queue = postqueue.list_posts(P().queue_dir)
    postqueue.add(P(), "A future post that must wait for its date before it goes out.",
                  {"type": "tip", "not_before": "2030-01-01 09:00"}, first=True)
    r = scheduler.tick(P(), dry_run=True, now=nxt + 1)
    check("would publish " + queue[0].path.name in r, "future not_before is skipped")
    check(P().load_state()["next_post_at"] == nxt, "dry run saves nothing")
    times = scheduler.estimate_times(P(), P().load_state(), 5, now=at(2026, 12, 18, 23, 0))
    check(len(times) == 5 and all(scheduler.in_window(P(), datetime.fromtimestamp(t, tz)) for t in times),
          "estimated times fall inside posting hours")

    print("AI writer")
    ready, why = ai.status(P())
    check(not ready and "ANTHROPIC_API_KEY" in why, "no key -> AI writer not ready")
    for f in postqueue.files(P().queue_dir):
        f.unlink()
    r = scheduler.tick(P(), now=nxt + 1)
    check("AI writer not ready" in r, "empty queue + no key -> waits, posts nothing")

    class FakeProvider:
        label = "fake/model"
        seen = []

        def generate(self, system, prompt):
            self.seen.append((system, prompt))
            return ('"**Bold hook** that the cleaner should fix.\n\n\n\n'
                    'A body with enough words to pass the length check easily, yes.\n\n#Test"')

    generator.get_provider = lambda profile: FakeProvider()
    scheduler.ai.status = lambda profile: (True, "fake")
    r = scheduler.tick(P(), now=nxt + 1)
    check(r.startswith("published"), "empty queue + AI -> writes a post and publishes it")
    system_prompt, user_prompt = FakeProvider.seen[-1]
    check("Post type: tip" in user_prompt and "Testing topic one" in user_prompt, "topics.txt 'type | topic' is honoured")
    check("<style_guide>" in system_prompt and "Never invent personal events" in system_prompt, "style guide + honesty rule in the prompt")
    last = sorted(postqueue.list_posts(P().posted_dir), key=lambda p: p.path.stat().st_mtime)[-1]
    check(last.body.startswith("Bold hook") and "**" not in last.body and "\n\n\n" not in last.body,
          "AI output cleaned (quotes, bold, blank lines)")
    check(last.meta["source"] == "ai:fake/model", "AI source recorded in the file")
    _, meta = generator.generate_post(P(), state=P().load_state())
    check(meta["topic"] == "A plain topic line", "topic rotation moves on")
    check(generator.problems("Here's a post: " + "x" * 100) == ["starts with a preamble instead of the post"],
          "preamble is rejected")

    print("LinkedIn API versions")
    mode["max_version"] = "190001"
    try:
        linkedin.LinkedIn("T").create_post("hello there")
        check(False, "should fail")
    except linkedin.LinkedInError as e:
        check(e.status == 426 and "api_version" in str(e), "no live version -> clear error")
    mode["max_version"] = "202610"

    print("login flow (fake token exchange)")
    for name, port in (("o", 18765), ("a", 18766), ("b", 18766)):
        (TMP / "profiles" / name).mkdir()
        (TMP / "profiles" / name / "profile.toml").write_text(f"[linkedin]\nredirect_port = {port}\n")
    exchanged = []

    def fake_exchange(profile, code):
        exchanged.append(code)
        if code == "bad":
            raise RuntimeError("code expired")
        return {"access_token": "AT-" + profile.name, "expires_at": int(time.time()) + 60 * 86400,
                "author_urn": "urn:li:person:zz", "name": "Zed"}

    oauth.exchange_code = fake_exchange
    quiet = lambda message: None  # noqa: E731
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("tok", oauth.run_login(Profile("o"), open_browser=False, timeout=30, log=quiet)))
    t.start()
    time.sleep(0.6)
    base = "http://localhost:18765"
    r = requests.get(base + "/", allow_redirects=False)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)
    check(r.status_code == 302 and q["redirect_uri"] == ["http://localhost:18765/callback"]
          and q["scope"] == ["openid profile w_member_social"], "login page redirects to LinkedIn with the right URL + scopes")
    state = q["state"][0]
    r = requests.get(base + "/callback", params={"state": state, "error": "unauthorized_scope_error",
                                                 "error_description": 'Scope "w_member_social" is not authorized'})
    check(r.status_code == 400 and "Products" in r.text, "scope error shows the Products-tab hint")
    check(requests.get(base + "/callback", params={"state": "wrong", "code": "x"}).status_code == 400, "forged state refused")
    r = requests.get(base + "/callback", params={"state": state, "code": "bad"})
    check(r.status_code == 500 and "code expired" in r.text and t.is_alive(), "failed exchange shown, server keeps running")
    r = requests.get(base + "/callback", params={"state": state, "code": "good"})
    t.join(5)
    check(r.status_code == 200 and not t.is_alive() and out["tok"]["name"] == "Zed", "success page, then the server stops")
    check(oauth.load_token(Profile("o"))["access_token"] == "AT-o", "token saved for the profile")

    first, second = {}, {}
    t1 = threading.Thread(target=lambda: first.setdefault("tok", oauth.run_login(Profile("a"), open_browser=False, timeout=30, log=quiet)))
    t1.start()
    time.sleep(0.6)
    try:
        oauth.run_login(Profile("b"), open_browser=False, timeout=5, log=quiet)
        check(False, "profile b should be refused")
    except linkedin.LinkedInError as e:
        check("busy" in str(e), "login for another profile on a busy port -> clear error")
    t2 = threading.Thread(target=lambda: second.setdefault("tok", oauth.run_login(Profile("a"), open_browser=False, timeout=30, log=quiet)))
    t2.start()
    time.sleep(0.5)
    loc = requests.get("http://localhost:18766/", allow_redirects=False).headers["location"]
    state = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["state"][0]
    requests.get("http://localhost:18766/callback", params={"state": state, "code": "c"})
    t1.join(5)
    t2.join(10)
    check(first["tok"]["access_token"] == second["tok"]["access_token"] == "AT-a",
          "second `auth` for the same profile reuses the running login page")
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\nALL {passed} CHECKS PASSED")
