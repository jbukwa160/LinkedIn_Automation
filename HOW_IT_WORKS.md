# How LinkedIn autopost works

LinkedIn autopost is a small Python program that publishes LinkedIn posts on a schedule through
LinkedIn's official API. A timer runs it every 10 minutes. On each run it checks every profile. If
a profile is due to post, it takes the next post from that profile's queue (or has an AI write
one), publishes it, and schedules the next post 2–3 hours later. Settings, posts, logins and state
are all plain files in this folder. There is no database, no server and no browser automation.

- Commands and everyday use: [README.md](README.md)
- Setting it up on another computer: open the folder in Claude Code and ask it to set things up.
  [CLAUDE.md](CLAUDE.md) guides it through the steps.
- Checking a setup: `./autopost.sh doctor` lists every problem and says how to fix it.

## The big picture

```
 every 10 minutes: systemd timer (Linux), cron (macOS) or Task Scheduler (Windows + WSL)
        │
        ▼
 autopost tick ── for each profile in profiles/ ──┐
                                                  ▼
 profile.toml ──────────────▶  Is a post due?  ◀────────────── state.json
 (hours, gap, daily cap)              │                        (next post time, today's count)
                                      │ yes
                                      ▼
                         first file in queue/ ── queue empty ──▶ AI writer
                                      │                          (style.md + post type + topics.txt)
                                      │ ◀──────── new post file ────────┘
                                      ▼
 token.json ────────────────▶  LinkedIn Posts API
 (the login)                          │
                        ┌─────────────┴──────────────┐
                        ▼ published                  ▼ rejected
               posted/  (+ post URL)          failed/  (+ error)
```

## Profiles

A profile is one LinkedIn account plus all of its posting settings. Each profile is a folder in
`profiles/`:

| File | What it holds | Written by |
|---|---|---|
| `profile.toml` | schedule, posting hours, visibility, mix of post types, AI provider | you |
| `style.md` | the voice: who this is, audience, topics, tone, facts the AI may use, words to avoid | you |
| `topics.txt` | topics for the AI, one per line and used in order (`type \| topic`), or `random` | you |
| `queue/` | posts waiting to go out, published in file-name order (`0001-…`, `0002-…`) | you, `add`, or the AI |
| `drafts/` | AI posts waiting for review (only when `review_ai_posts = true`) | the AI |
| `posted/` | published posts, with `posted_at`, `urn` and `url` added to each header | the program |
| `failed/` | posts LinkedIn rejected, with the error in each header | the program |
| `token.json` | the LinkedIn login. Private (mode 600), never shared or committed | `auth` |
| `state.json` | the scheduler's memory: next post time, today's count, API version, topic position, last 50 posts | the program |
| `post_types/` | optional per-profile versions of post types | you |

`profile.toml` only needs the settings you change. Everything else comes from `DEFAULTS` in
`autopost/config.py`. Every setting is checked when the profile loads, so a typo stops the run with
a clear error instead of producing a wrong post. Folders whose names start with `_` are templates:
`new-profile` copies `profiles/_template/`.

A post file holds the post text, optionally with a header on top:

```
---
type: tip
not_before: 2026-12-24 09:00     # optional: hold until then (the profile's time zone)
visibility: CONNECTIONS          # optional: override the profile's setting
---
The text exactly as it should appear on LinkedIn. #hashtags become real hashtags.
```

Files whose names start with `_` or `.` are ignored. To hold back a queued post without deleting
it, rename it to `_something.md`.

## One run, step by step

The timer runs `autopost tick`. For each enabled profile, the program first locks that profile so
that two runs can never publish at the same time (for example the timer and a manual `post-now`).
Then:

1. **Not due yet** (it's earlier than `next_post_at` in state.json): nothing happens, and no
   network calls are made.
2. **Outside posting hours or days**: the next post moves to when the next posting window opens,
   plus a random 0–40 minutes, so posts don't always go out at exactly 07:00.
3. **Daily cap reached** (`max_posts_per_day`): the next post moves to tomorrow's first window.
4. **No working LinkedIn login**: the program logs a reminder and shows a desktop pop-up, at most
   once every 6 hours. Nothing is posted.
5. **Pick a post**: the first file in `queue/` whose `not_before` time has passed. If the queue is
   empty and `content.source = "queue_then_ai"` with an AI writer configured, the AI writes one.
   See [The AI writer](#the-ai-writer).
6. **Publish**: send the post to LinkedIn, move the file to `posted/` with its URL, and set the
   next post time to now plus a random 2–3 hours (`min_hours` to `max_hours`).

Each run publishes at most one post per profile, and the next post time is always counted from the
last post. After the computer has been off or asleep, the first run publishes one post and then the
normal gap starts again, so there is never a burst of catch-up posts. With the defaults (every 2–3
hours between 07:00 and 24:00), that comes to 6–8 posts a day.

`./autopost.sh tick --dry-run` goes through the same steps and reports what it would do, without
changing anything.

## When something goes wrong

The rules: a temporary problem never loses a post, and a problem that keeps coming back pauses the
profile instead of using up the queue.

| What happened | What happens to the post | Next attempt |
|---|---|---|
| Network error, LinkedIn down (5xx), rate limit (429) | stays in `queue/` | in 15 min |
| LinkedIn rejects the login (401) | stays in `queue/` | in 30 min, plus a reminder to run `auth` |
| LinkedIn refuses permission (403) | stays in `queue/` | 3 h pause, plus a reminder |
| LinkedIn says the post is a duplicate (422) | moved to `posted/` with a note, because an earlier attempt most likely went through | after the normal gap |
| LinkedIn rejects the post itself (any other 4xx) | moved to `failed/` with the error | next post in 5 min. A second rejection in a row pauses the profile for 3 h |
| The AI writer fails | nothing is written | in 30 min |
| A bug crashes one profile's run | the error is logged | the other profiles still run |

Everything is logged to `logs/autopost.log` (rotated at 1 MB) and, under systemd, to the journal.
Anything that needs a person, such as an expiring login or a rejected post, also shows a desktop
pop-up on Linux.

## Logging in to LinkedIn

`./autopost.sh auth -p NAME` runs LinkedIn's standard OAuth 2.0 login:

1. It starts a small web server at `http://localhost:8765`, reachable only from this computer, and
   opens that address in the browser.
2. The page forwards to LinkedIn's consent screen, which asks for `openid profile w_member_social`:
   permission to know who you are and to post on your behalf.
3. You click **Allow**. LinkedIn sends the browser back to `http://localhost:8765/callback` with a
   one-time code. The callback also carries a random `state` value, which the program checks so
   that a stale or forged link can't be used.
4. The program exchanges the code for an access token, using the app's Client ID and Secret from
   `.env`. It then asks LinkedIn who the token belongs to (`/v2/userinfo`) and saves everything to
   `profiles/NAME/token.json`, readable only by your user.

What this means in practice:

- The LinkedIn app (in the developer portal) must list `http://localhost:8765/callback` as a
  redirect URL and have two products: **Share on LinkedIn** and **Sign In with LinkedIn using
  OpenID Connect**. `doctor` checks both.
- LinkedIn signs in whichever account the browser is logged in to. To connect a different account,
  open the login page in a private window.
- Logins last **60 days**. Self-serve LinkedIn apps don't get refresh tokens, so renewing means
  running `auth` again. Reminders start 7 days before the login expires.
- The program never sees a password, only the token. One app can serve many people: each person
  logs in with their own account and gets their own token.
- For CI, the token can come from environment variables instead (`LINKEDIN_ACCESS_TOKEN_<PROFILE>`,
  as in the GitHub workflow).

## Publishing

Posts are sent to `POST https://api.linkedin.com/rest/posts`. The author is the logged-in member
(`urn:li:person:<id>`) and the visibility is the profile's setting (`PUBLIC` or `CONNECTIONS`).
LinkedIn answers with the post's ID (`urn:li:share:…`), which becomes the URL saved in `posted/`.

Two details are easy to get wrong:

- **Text format.** LinkedIn reads post text as "little text", in which `( ) [ ] { } < > @ # * _ ~ | \`
  are markup characters. If they aren't escaped, they can silently cut a post short. The program
  escapes all of them, except that `#word` becomes a real, clickable hashtag (`#1` and `C#` stay
  plain text). `./autopost.sh preview file.md` shows exactly what will be sent.
- **API version.** Every call carries a `LinkedIn-Version: YYYYMM` header, and LinkedIn retires
  each version after about a year. That is how hard-coded integrations break. The program tries the
  current month and works backwards until LinkedIn accepts a version, then stores it in state.json
  (`api_version`). LinkedIn refuses a retired version before creating anything, so retrying can't
  post twice. To pin a version, set `linkedin.api_version`.

## The AI writer

The AI writer is optional; the queue works without it. It runs when the queue is empty and
`content.source = "queue_then_ai"`, or on demand with `./autopost.sh generate`.

How a post is written:

1. **Post type.** A `topics.txt` line like `tip | How to write a bug report` sets the type.
   Otherwise the type is picked at random using the weights in `[content.post_types]`. Each type is
   a short brief in `post_types/<type>.md` covering the hook, structure and length. `story` and
   `announcement` have weight 0: they're used only when a topic line supplies the real facts.
2. **Topic.** The next line of `topics.txt` is used. The file loops, and the current position is
   kept in state.json. If the file says `random`, the AI picks from the topics in `style.md`.
3. **Prompt.** The system prompt holds the rules: the language, plain text with no Markdown, at most
   `max_hashtags` hashtags, under 2,200 characters, output only the post, and **never invent
   personal events, clients, numbers, quotes or achievements**. It also includes `style.md` and the
   post-type brief. The request itself names the post type and the topic, and includes the last 5
   published and the next 5 queued posts so the AI doesn't repeat itself.
4. **Checks.** The reply is cleaned up: code fences, wrapping quotes, `**bold**` and extra blank
   lines are removed. It is then rejected if it's under 80 or over 2,800 characters, or if it starts
   with a preamble like "Sure, here's…".
5. **Review (optional).** With `review_ai_posts = true`, the post goes to `drafts/` instead of
   `queue/`. Moving the file to `queue/` approves it. The scheduler stops writing new drafts while 3
   are waiting.

Providers (`[ai] provider` in profile.toml):

- `anthropic` (the default) uses Claude through the official SDK, with model `claude-opus-5-5` and
  effort `medium`. If a safety check declines a request, the API retries it on a fallback model
  within the same call (server-side fallbacks). Credentials: `ant auth login` or
  `ANTHROPIC_API_KEY` in `.env`.
- Any OpenAI-compatible API: `openai`, `gemini`, `openrouter`, `groq`, `deepseek`, `mistral`,
  `xai`, local `ollama` or `lmstudio`, or `custom` with a `base_url`.

## Safety rails

- Official API only, with no scraping or browser automation, so the account isn't at risk of being
  flagged as a bot.
- At most one post per profile per run, random gaps, posting hours, a daily cap, and no catch-up
  bursts.
- A lock per profile prevents double publishing. Duplicates that slip through are detected.
- Temporary failures keep the post. Repeated failures pause the profile.
- Secrets live only in `.env` and `token.json`. Both are readable only by their owner and listed in
  `.gitignore`.
- The AI is told never to invent facts, its output is checked, and a review mode is available.
- `tick --dry-run`, `preview` and `doctor` check things without posting.

## Where it runs

- **Linux:** `deploy/install.sh` installs a systemd user timer that runs every 10 minutes. With
  `loginctl enable-linger $USER`, it keeps running while you're logged out.
  `deploy/install.sh status` shows the last runs, and `deploy/install.sh uninstall` removes the
  timer.
- **macOS:** a cron job runs `autopost.sh tick` every 10 minutes (see CLAUDE.md). There are no
  desktop pop-ups on macOS, so use `status` to check on things.
- **Windows:** only inside WSL2 (the code uses Unix file locks), with Windows Task Scheduler
  starting each run.
- **GitHub Actions (optional):** `.github/workflows/autopost.yml` runs the same `tick` in the cloud,
  so posting doesn't depend on a computer being on. It only runs manually until you enable its
  schedule. It needs the login stored as repository secrets and the profile folder committed to the
  repository, and it commits queue and state changes back. Because `.gitignore` keeps profiles out
  of git, this suits a private repository of your own, not a shared team repository. Use it **or**
  a local timer for a profile, never both.

## Limits

- The computer must be on and awake. Missed time slots are skipped, not made up later.
- Text posts only: no images, video, documents or polls. Those would need LinkedIn's media upload
  APIs.
- Nothing is read back (likes, comments, statistics). LinkedIn only gives those permissions to
  approved partners.
- Logins must be renewed by hand every 60 days.
- Posting as a Company Page needs LinkedIn's Community Management API, which requires a separate
  application and approval.

## Code map

| File | What it does |
|---|---|
| `autopost/cli.py` | the commands (`./autopost.sh <command>`), including `doctor` |
| `autopost/scheduler.py` | each run: the rules above, publishing, failure handling |
| `autopost/linkedin.py` | LinkedIn API client: publish, delete, account lookup, text escaping, version fallback |
| `autopost/oauth.py` | the login page, token exchange and token storage |
| `autopost/postqueue.py` | post files: headers, queue order, moves to `posted/` and `failed/` |
| `autopost/generator.py` | the AI prompt, topic rotation, cleanup and checks |
| `autopost/ai/` | AI providers (`anthropic_provider.py`, `openai_compat.py`) and their presets |
| `autopost/config.py` | paths, `.env` loading, profile settings, defaults and validation |
| `autopost/util.py` | logging, desktop pop-ups, the file lock, time formatting |
| `mcp_server.py` | MCP server, so Claude can check status, queue posts and publish from a chat |
| `deploy/install.sh` | installs and removes the systemd timer |
| `tests/run_tests.py` | offline tests (fake LinkedIn, temporary profiles) |

## Changing and extending it

- **A setting:** add it to `DEFAULTS` in `autopost/config.py`, validate it in `Profile._validate`,
  and document it in `profiles/_template/profile.toml`.
- **A post type:** add `post_types/<name>.md`, or `profiles/<profile>/post_types/<name>.md` for a
  single profile. Then give it a weight in `[content.post_types]`.
- **An AI provider:** if it uses the OpenAI chat API, add a line to `PRESETS` in
  `autopost/ai/__init__.py`. Otherwise, write a class with `label` and
  `generate(system, prompt) -> str`.
- After any change, run `.venv/bin/python tests/run_tests.py`. The tests never touch the network or
  your real profiles.

## Sharing it with colleagues

Besides the code, the project folder holds things that must never be shared:

- `.env`: the LinkedIn app's Client Secret, plus any AI keys.
- `profiles/<you>/token.json`: **your LinkedIn login.** Anyone who has this file can post as you
  until it expires.
- Your profile folder: your posts, your voice, your schedule.

**Through git (GitHub).** `.gitignore` keeps all of these out of the repository: `.env`, every
`token.json`, `logs/`, `.venv/`, and every profile folder except `profiles/_template/`. The
repository therefore holds only the code, the docs and the blank template. Before you commit, check
that `git status` doesn't list any of these files, and never force-add them (`git add -f`).
Personal profiles stay out deliberately. A colleague who cloned someone else's profile and ran
`auth` would publish that person's queued posts under their own name.

**As a zip.** To produce the same clean set of files, run this from the folder that contains
`linkedin-autopost/`:

```bash
zip -r linkedin-autopost-share.zip \
  linkedin-autopost/{autopost,deploy,post_types,profiles/_template,tests,.github} \
  linkedin-autopost/{autopost.sh,mcp_server.py,requirements.txt,.env.example,.gitignore,README.md,HOW_IT_WORKS.md,CLAUDE.md} \
  -x '*__pycache__*'
```

Either way, send the LinkedIn app's Client ID and Secret separately through a private channel,
such as a password manager rather than the team chat, or have colleagues create their own app.
They then open the folder in Claude Code and ask it to set things up. CLAUDE.md takes Claude
through the steps, including creating their profile and logging in with their own LinkedIn
account. Each person posts from their own copy and their own login.
