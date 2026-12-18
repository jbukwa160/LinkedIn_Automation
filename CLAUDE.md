# CLAUDE.md

This folder is **LinkedIn autopost**, a Python command-line tool that publishes LinkedIn posts on
a schedule through LinkedIn's official API. Each person has a *profile* in `profiles/<name>/`
holding their settings, voice, post queue and LinkedIn login. A timer runs `./autopost.sh tick`
every 10 minutes, and each run publishes at most one due post per profile.

- Commands and everyday use: `README.md`
- How it works inside: `HOW_IT_WORKS.md`
- `./autopost.sh doctor` checks the whole setup and says what to fix.

The usual request here is "set this up for me". For that, run `./autopost.sh doctor` to see where
things stand, then work through **Setting it up for someone** below one step at a time, telling
the person briefly what each step is for.

## Ground rules

1. **Posting is the owner's decision.** Get the profile owner's explicit OK in this conversation
   before anything that publishes now or later: `post-now`, `tick` without `--dry-run`, installing
   the timer or cron job, adding posts to a queue the timer is already working through, and
   `delete`. These are always safe to run: `doctor`, `status`, `queue`, `preview`, `whoami`,
   `post-types`, `tick --dry-run` and `generate --print`.
2. **Owners log in themselves.** They click Allow in their own browser. Never automate LinkedIn's
   login or consent pages, never ask for a LinkedIn password, and never scrape LinkedIn or drive it
   with browser automation. That breaks LinkedIn's terms and gets accounts restricted.
3. **Keep secrets out of output.** Never print, `cat`, echo, commit or upload `.env` or any
   `token.json`. `.gitignore` keeps those files, `logs/` and personal profile folders out of git;
   never force-add them (`git add -f`). Use `doctor` to check credentials without showing them. Ask the person to type
   secrets into `.env` themselves, in their editor, rather than pasting them into this chat. If
   they paste one here anyway, write it to `.env` and don't repeat it.
4. **One person, one profile, their own login.** Never copy someone else's `token.json` or use
   their AI keys. Each profile runs on one machine only. Never run a profile on both a local timer
   and the GitHub workflow, or its posts go out twice.
5. **Posts must be true.** Don't write or generate posts that invent experiences, clients, numbers,
   quotes or results. Show the person what will be posted before it goes into the queue.
6. **Ask before deleting** profiles, post files (`queue/`, `posted/`, `failed/`) or anything else
   you didn't create.

## Setting it up for someone

`./autopost.sh doctor` checks most of these steps. Run it at the start and again at the end.

1. **Platform.** Linux and macOS work directly. On Windows, use WSL2 (Ubuntu) and do every step
   inside it, because the code uses Unix file locks. Python 3.11 or newer is required
   (`python3 --version`). On macOS, install it with Homebrew (`brew install python@3.12`) or from
   python.org. On Debian or Ubuntu, `sudo apt install python3-venv` may be needed. Ask before
   using sudo or installing system software.
2. **Check that the copy is clean.** A git clone is clean by design. A copy received any other way
   (zip, USB stick) must not contain the sender's `.env`, `profiles/*/token.json`, `state.json`,
   `logs/` or profile folder. At first, only `profiles/_template/` should exist. If any of these are present, stop and tell the person,
   because someone's LinkedIn login may have been shared by accident. With their OK, delete those
   files. Suggest that the sender revokes the app's access in LinkedIn (Settings → Data privacy →
   Permitted services) and then logs in again with `auth`.
3. **Install.** `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`. If the
   scripts lost their permissions in transfer, run `chmod +x autopost.sh deploy/install.sh`.
4. **LinkedIn app.** The person can reuse the team's app (whoever manages it sends the Client ID
   and Secret privately) or create their own at https://www.linkedin.com/developers/apps, which
   requires a LinkedIn Company Page to attach it to. The app needs:
   - **Auth** tab → Authorized redirect URLs: `http://localhost:8765/callback`
   - **Products** tab: **Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**

   Only the app's admins can change these settings in the developer portal.
5. **`.env`.** Run `cp .env.example .env && chmod 600 .env`. The person then fills in
   `LINKEDIN_CLIENT_ID` and `LINKEDIN_CLIENT_SECRET`. After that, `doctor` confirms that LinkedIn
   accepts them and that the redirect URL is registered.
6. **Their profile.** Run `./autopost.sh new-profile <name>` (their lowercase first name works
   well). Then ask the person and fill in these files:
   - `profile.toml`: time zone (the template uses `Europe/Sofia`), posting hours and days, how often
     to post (`min_hours`, `max_hours`, `max_posts_per_day`), visibility, and whether AI posts need
     review first (`review_ai_posts`). The defaults (every 2–3 h between 07:00 and 24:00) add up to
     6–8 posts a day, so ask what they want.
   - `style.md`: who they are, their audience, topics, voice, words to avoid, and the real facts
     the AI may use. Write only what they tell you.
   - `topics.txt`: one topic per line (`type | topic` sets the post type), or `random`.

   When only one profile exists, commands use it automatically. Otherwise, add `-p <name>`.
7. **Log in.** `./autopost.sh auth -p <name>` opens http://localhost:8765 and waits until the
   person clicks Allow. Because it blocks, run it in the background, or ask them to run it in their
   own terminal (or as `! ./autopost.sh auth -p <name>` in Claude Code). LinkedIn uses whichever
   account the browser is signed in to, so for a different account they should open the link in a
   private window. On WSL, add `--no-browser` and have them open the printed link in their Windows
   browser. Check the login with `./autopost.sh whoami -p <name>`. Logins last 60 days, so give
   them the renewal date so they can set a reminder.
8. **Content.** Either write posts with them (`./autopost.sh add -p <name> "text"`, or `.md` files
   in `queue/`, which are published in file-name order), or set up the AI writer:
   - Claude (the default): sign in with `ant auth login`, a browser sign-in to a Claude Console
     account with no key to copy, or put `ANTHROPIC_API_KEY=` in `.env`. If Claude Code warns that
     its own `/login` is expiring or has ended, run `/login` first. Otherwise Claude Code can
     switch to this sign-in without asking, which sends the conversation so far to the Console
     organization and bills it there.
   - Another provider: set `[ai] provider` and `model` in `profile.toml` and put that provider's
     key in `.env` (the list is in README.md, section 7).
   - Test it with `./autopost.sh generate -p <name> --print`, which prints a post and saves
     nothing.
9. **Dry run.** Run `./autopost.sh tick --dry-run -p <name>` and `./autopost.sh queue -p <name>` to
   see what would go out and roughly when. Go through the results with the person.
10. **Start, once they say go.**
    - Linux: run `deploy/install.sh`, then `loginctl enable-linger $USER` so posting continues
      while they're logged out.
    - macOS: add a cron job:
      `(crontab -l 2>/dev/null; echo '*/10 * * * * "/full/path/autopost.sh" tick >> "/full/path/logs/cron.log" 2>&1') | crontab -`.
      macOS blocks cron in Desktop, Documents and Downloads, so keep the folder elsewhere or give
      cron Full Disk Access.
    - Windows/WSL: a Task Scheduler task that runs every 10 minutes:
      `wsl.exe -d Ubuntu -e /home/<user>/linkedin-autopost/autopost.sh tick`. Don't use a systemd
      timer inside WSL, because it stops when WSL goes idle.
    - Finish with `./autopost.sh doctor` and `./autopost.sh status`. Tell the person that the
      computer must be on for posts to go out, and that the log is `logs/autopost.log`.

## Commands

```
./autopost.sh doctor                       # check everything, say what to fix
./autopost.sh status                       # every profile: account, next post, queue, AI writer
./autopost.sh queue [--full]               # queued posts with estimated times
./autopost.sh add "text"  |  --file f.md   # queue a post (--first, --not-before 2026-12-24T09:00)
./autopost.sh preview f.md                 # length, and exactly what LinkedIn receives
./autopost.sh generate -n 3 [--print]      # the AI writes posts into queue/ (or only prints them)
./autopost.sh tick --dry-run               # what the timer would do right now
./autopost.sh post-now                     # publish the next post now (owner's OK first)
./autopost.sh reschedule +2h               # move the next post (now, +90m, 21:15, 2026-12-24T09:00)
./autopost.sh auth | whoami | logout       # the LinkedIn login
./autopost.sh new-profile NAME | profiles | post-types
./autopost.sh delete urn:li:share:...      # delete a published post (owner's OK first)
```

Every command accepts `-p NAME`. When there are several profiles, the commands that act on a single
profile need it.

## Working on the code

- Python 3.11+, the standard library and `requests` (`anthropic` and `mcp` are optional). Don't add
  dependencies without a good reason.
- After every change, run `.venv/bin/python tests/run_tests.py`. The tests run offline against a
  fake LinkedIn and temporary profiles, and never publish real posts.
- Never test by publishing to the real LinkedIn. `tick --dry-run`, `preview` and `doctor` are the
  safe checks against the live setup.
- To add a setting: `DEFAULTS` in `autopost/config.py` → `Profile._validate` → a comment in
  `profiles/_template/profile.toml` → README. To add a post type: `post_types/<name>.md` plus a
  weight. To add an OpenAI-compatible AI provider: `PRESETS` in `autopost/ai/__init__.py`.
- Keep these properties (the tests cover most of them): at most one post per profile per run; a
  temporary error never drops a post; the per-profile lock; little-text escaping before sending;
  no catch-up bursts; the "never invent" rule in the AI prompt (`autopost/generator.py`);
  `token.json` written with mode 600.

## Good to know

- "redirect_uri does not match the registered value" means the app is missing the redirect URL.
  "Scope … is not authorized" means the app is missing a product.
- If `auth` says the port is busy, either a login page is already running (open
  http://localhost:8765) or another profile is logging in. Profiles that log in at the same time
  need different `redirect_port` values, each registered in the app.
- `tick` without `-p` runs every profile in `profiles/`. A copy should hold only the profiles this
  machine posts for; set `enabled = false` for any others.
- Posting as a Company Page (`author_urn = "urn:li:organization:<id>"`) needs LinkedIn's Community
  Management API, which is a separate approval. A normal app can't do it.
- Only text posts are supported; there are no images.
- With `mcp_server.py`, Claude can work with the queue from a chat:
  `claude mcp add linkedin -- /full/path/.venv/bin/python /full/path/mcp_server.py`
