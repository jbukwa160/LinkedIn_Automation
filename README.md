# LinkedIn autopost

Publishes LinkedIn posts on a schedule (by default every 2–3 hours, 07:00–24:00) through
LinkedIn's official API. Posts come from a queue of files you (or an AI) write. Several
**profiles** = several LinkedIn accounts, each with its own schedule, voice, post types and AI writer.

```
./autopost.sh status        # what's connected, what's next, how many posts are queued
./autopost.sh queue         # the queue, with estimated publish times
./autopost.sh doctor        # checks the whole setup and says what to fix
```

How it works inside: [HOW_IT_WORKS.md](HOW_IT_WORKS.md). Setting it up for someone else: open the
folder in Claude Code and ask it to; [CLAUDE.md](CLAUDE.md) has the steps.

## 1. One-time LinkedIn setup

1. https://www.linkedin.com/developers/apps → your app:
   - **Auth** tab → *Authorized redirect URLs* → add `http://localhost:8765/callback`
   - **Products** tab → add **Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**
2. Client ID / Secret go in `.env` (copy `.env.example`, then `chmod 600 .env`).
3. Log in: `./autopost.sh auth` → browser opens → **Allow**. The token is saved to
   `profiles/default/token.json` and posting starts at the next timer run (within 10 min).

LinkedIn logins last **60 days** (no refresh token for self-serve apps). You get a desktop
notification during the last week; renew with `./autopost.sh auth` again.

## 2. The scheduler

A systemd **user timer** runs `./autopost.sh tick` every 10 minutes (survives reboots; installed with
`deploy/install.sh`, removed with `deploy/install.sh uninstall`). Each run, per profile:

| Situation | What happens |
|---|---|
| Not due yet | nothing |
| Outside `active_hours` / `days` | next post moves to when the window opens (+ random 0–40 min) |
| `max_posts_per_day` reached | next post moves to tomorrow |
| Not logged in / login expired | desktop reminder every 6 h, queue untouched |
| Due | publish the next file in `queue/`, archive it in `posted/` (with its URL), next post in 2–3 h |
| Queue empty + AI key set | the AI writes a post (style.md + post type + topics.txt) and it's published |
| Network / LinkedIn down / rate limit | post stays queued, retried in 15 min |
| LinkedIn rejects a post | moved to `failed/` with the error; two in a row → pause 3 h + notification |

The computer has to be on (and awake) for the timer to run. Missed runs catch up once on wake: there's no burst of backlogged posts.

## 3. Everyday commands

```
./autopost.sh doctor                      # check Python, .env, the LinkedIn app, logins, timer
./autopost.sh status                      # all profiles at a glance
./autopost.sh queue [--full]              # queued posts + estimated times
./autopost.sh add "text..."               # queue a post (or --file post.md, or paste via stdin)
./autopost.sh add --file p.md --first     # ...at the front of the queue
./autopost.sh post-now                    # publish the next queued post immediately
./autopost.sh reschedule +30m             # next post in 30 min (also: now, 21:15, 2026-12-24T09:00)
./autopost.sh preview queue-file.md       # length + exactly what LinkedIn will receive
./autopost.sh delete urn:li:share:123     # delete a published post
./autopost.sh generate -n 5 [--type tip]  # AI writes 5 posts into the queue (needs an AI key)
./autopost.sh post-types                  # available post types and their weights
./autopost.sh tick --dry-run              # what would happen right now, without doing it
```

Every command takes `-p PROFILE` (default: `default`). Logs: `logs/autopost.log`, and
`journalctl --user -u linkedin-autopost`.

## 4. Files

```
.env                         secrets: LinkedIn app credentials, AI keys (never commit)
autopost.sh                  the command-line entry point
post_types/*.md              how each post type is built (insight, tip, list, hot_take, question, ...)
profiles/default/
  profile.toml               schedule, active hours, visibility, post-type mix, AI provider (commented)
  style.md                   your voice: who you are, topics, tone, things to never say
  topics.txt                 topics for the AI writer ("type | topic" or "random")
  queue/                     posts waiting, published in file-name order (0001-..., 0002-...)
  drafts/                    AI drafts waiting for your review (if review_ai_posts = true)
  posted/  failed/           archive, with LinkedIn URL or error in each file's header
  token.json  state.json     login (private) and scheduler state
profiles/_template/          blank starting point for new profiles
```

A post file is plain text with an optional header:

```
---
type: tip
not_before: 2026-12-24 09:00     # optional: hold until then
visibility: CONNECTIONS          # optional: override the profile's PUBLIC
---
The text exactly as it should appear. #hashtags become real hashtags.
```

Edit, reorder (rename), or delete queue files any time; the next run picks up the change.

## 5. More accounts, other styles

```
./autopost.sh new-profile company          # copies profiles/_template
# edit profiles/company/profile.toml + style.md, then log in as that account:
./autopost.sh auth -p company
```

LinkedIn logs in whichever account your browser is signed in to. To connect a *different*
account, open `http://localhost:8765` in a private window (or sign out of LinkedIn first).
To **switch** a profile to another account, just run `auth` again for it; `logout` forgets the login.

- Different LinkedIn app per profile: put its keys in `.env` under new names and set
  `client_id_env` / `client_secret_env` in that `profile.toml`.
- Company Page instead of a person: set `author_urn = "urn:li:organization:<id>"` and add
  `w_organization_social` to `scopes` (requires LinkedIn's Community Management API approval).
- Turn a profile off: `enabled = false`.

## 6. Post types

`post_types/*.md` describe the shape of each type: hook, structure, length. The AI picks a type
by the weights in `[content.post_types]`. To change a type for one profile only, copy its file to
`profiles/<name>/post_types/`. To add a new type, drop a new `.md` file there and give it a weight.
`story` and `announcement` have weight 0: they're used only when a topic line gives the real facts
(`story | what actually happened ...`), so the AI never invents events.

## 7. Adding an AI writer later

The queue works without any AI. To let an AI write posts when the queue runs dry
(or on demand with `generate`), give the profile credentials:

- **Claude (default, `provider = "anthropic"`, model `claude-opus-5-5`)**: sign in with
  `ant auth login` (Anthropic's CLI, browser sign-in, no key to copy), or put
  `ANTHROPIC_API_KEY=...` in `.env`. Note for Claude Code users: if Claude Code warns that its
  own `/login` is expiring or has ended, run `/login` first. Otherwise Claude Code can
  switch to this sign-in without asking, which sends the conversation so far to the Console
  organization and bills it.
- **Others**: set `provider` (and `model`) in `profile.toml` and the matching key in `.env`:
  `openai`, `gemini`, `openrouter`, `groq`, `deepseek`, `mistral`, `xai` (keys `OPENAI_API_KEY`,
  `GEMINI_API_KEY`, ...), local `ollama` / `lmstudio` (no key), or `custom` + `base_url` for any
  OpenAI-compatible endpoint.

Check with `./autopost.sh status` (AI writer line), then try `./autopost.sh generate --print`.
Set `review_ai_posts = true` to have AI posts wait in `drafts/` until you move them to `queue/`.
The Claude writer uses server-side refusal fallbacks (`fallbacks: "default"`); remove them in
`autopost/ai/anthropic_provider.py` if you don't want that.

## 8. Troubleshooting

Start with `./autopost.sh doctor`: it checks everything below and says what to fix.

| Symptom | Fix |
|---|---|
| "The redirect_uri does not match the registered value" | add `http://localhost:8765/callback` in the app's Auth tab |
| "Scope ... is not authorized" | add both products in the app's Products tab |
| `auth`: "Port 8765 is busy" | a login page is already running: open http://localhost:8765 (or stop the other `auth`) |
| 401 / login expired | `./autopost.sh auth` |
| 403 | the app lacks *Share on LinkedIn*, or the token lacks `w_member_social` |
| 426 / version errors | handled automatically (tries recent `LinkedIn-Version`s); or set `linkedin.api_version` |
| Nothing posted overnight | laptop asleep or off; check `deploy/install.sh status` and `logs/autopost.log` |

## 9. MCP server (post from a Claude chat)

```
claude mcp add linkedin -- /full/path/.venv/bin/python /full/path/mcp_server.py
```

Tools: `linkedin_status`, `linkedin_queue_list`, `linkedin_queue_add`, `linkedin_preview_post`,
`linkedin_publish_now` (needs `confirm=true`), `linkedin_delete_post`. All take `profile`.

## 10. Optional: run in the cloud (GitHub Actions)

`.github/workflows/autopost.yml` runs the same `tick` on GitHub, so it posts even when this computer
is off. Use **either** that **or** the local timer for a profile, never both (posts would double).
It needs repo secrets `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET`,
`LINKEDIN_ACCESS_TOKEN_DEFAULT`, `LINKEDIN_TOKEN_EXPIRES_AT_DEFAULT`, `LINKEDIN_AUTHOR_URN_DEFAULT`
(values from `profiles/default/token.json`) and optionally an AI key. The schedule there is
commented out until you enable it. It also needs the profile folder committed, which `.gitignore`
prevents by default (personal profiles stay on each person's machine). Use it only in a private
repository of your own, after deleting the `profiles/*` lines from `.gitignore` there.

## Setup from scratch (another machine)

Easiest: open the folder in Claude Code and ask it to set things up ([CLAUDE.md](CLAUDE.md) has
the steps, including macOS and Windows). By hand, on Linux:

```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env   # fill in the LinkedIn app credentials
./autopost.sh new-profile NAME           # then edit profiles/NAME/profile.toml + style.md
./autopost.sh auth -p NAME               # log in
./autopost.sh doctor                     # everything OK?
deploy/install.sh                        # start the timer
```

Never copy someone's whole folder: it holds their `.env` and LinkedIn login (`token.json`).
[HOW_IT_WORKS.md](HOW_IT_WORKS.md#sharing-it-with-colleagues) shows how to make a clean copy.

## Tests

`.venv/bin/python tests/run_tests.py` runs offline checks of the scheduler, failure handling, text
escaping, AI writer plumbing and login flow, against a fake LinkedIn and temporary profiles.
# LinkedIn_Automation
