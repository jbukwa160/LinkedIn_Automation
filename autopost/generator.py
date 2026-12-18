"""Writes new posts with the profile's AI provider.

Inputs, all plain files you can edit:
  profiles/<name>/style.md          who you are and how you sound
  profiles/<name>/topics.txt        what to write about (optional, used in order)
  post_types/<type>.md              how each type of post is built
  profiles/<name>/post_types/*.md   per-profile overrides / extra types
"""
from __future__ import annotations

import random
import re
from datetime import datetime
from pathlib import Path

from . import postqueue
from .ai import AIError, get_provider
from .config import POST_TYPES_DIR, Profile
from .linkedin import MAX_POST_CHARS

TARGET_MAX_CHARS = 2200   # comfortably under LinkedIn's 3000
MIN_CHARS = 80
_PREAMBLE = re.compile(r"^(sure|certainly|of course|absolutely|here(?:'s| is| are))\b", re.I)
_QUOTE_PAIRS = {('"', '"'), ("'", "'"), ("\u201c", "\u201d")}


def post_type_files(profile: Profile) -> dict[str, Path]:
    """Built-in post_types/*.md, overridden or extended by profiles/<name>/post_types/*.md."""
    found: dict[str, Path] = {}
    for folder in (POST_TYPES_DIR, profile.dir / "post_types"):
        if folder.is_dir():
            for p in sorted(folder.glob("*.md")):
                if not p.name.startswith(("_", ".")):
                    found[p.stem.lower()] = p
    return found


def pick_post_type(profile: Profile, rng=random) -> str:
    files = post_type_files(profile)
    if not files:
        raise AIError("No post types found in post_types/.")
    weights = {k.lower(): float(v) for k, v in profile.cfg["content"]["post_types"].items()
               if float(v) > 0 and k.lower() in files}
    if not weights:
        return "insight" if "insight" in files else sorted(files)[0]
    names = sorted(weights)
    return rng.choices(names, weights=[weights[n] for n in names])[0]


def read_topics(profile: Profile) -> list[str]:
    topics = [line.strip() for line in profile.text_file("topics.txt").splitlines()
              if line.strip() and not line.strip().startswith("#")]
    return [] if [t.lower() for t in topics] == ["random"] else topics


def take_topic(profile: Profile, state: dict) -> tuple[str | None, str | None]:
    """Next line of topics.txt (then it loops). 'tip | Some topic' also fixes the post type."""
    topics = read_topics(profile)
    if not topics:
        return None, None
    i = int(state.get("topic_index", 0)) % len(topics)
    state["topic_index"] = i + 1
    line = topics[i]
    ptype, sep, rest = line.partition("|")
    if sep and ptype.strip().lower() in post_type_files(profile):
        return ptype.strip().lower(), rest.strip()
    return None, line


def build_prompt(profile: Profile, post_type: str, type_guide: str, topic: str | None,
                 other_posts: list[str]) -> tuple[str, str]:
    c = profile.cfg["content"]
    style = profile.text_file("style.md").strip() or (
        "(No style guide yet. Write in a direct, friendly, professional first-person voice.)")
    system = f"""You write LinkedIn posts for one specific person. They are published under their name, in their voice.

Rules:
- Write in {c['language']}.
- Follow the style guide and the post-type instructions below.
- Never invent personal events, clients, employers, numbers, quotes or achievements that are not given to you in the style guide or the topic. Opinions, general observations and practical advice are fine. Simple arithmetic is fine; statistics you can't attribute are not.
- Plain text only. LinkedIn does not render Markdown: no **bold**, no headings, no Markdown links. Simple "-" or "→" bullets and numbered lines are fine.
- At most {c['max_hashtags']} hashtags, all on the last line.
- Keep it under {TARGET_MAX_CHARS} characters.
- Output only the post: no preamble, no title, no quotation marks around it, no notes after it.

<style_guide>
{style}
</style_guide>

<post_type name="{post_type}">
{type_guide.strip()}
</post_type>"""
    topic_line = topic or ("Your choice: pick something from the style guide's topics that the posts "
                           "below have not covered yet.")
    others = "\n".join(f"<post>\n{t.strip()}\n</post>" for t in other_posts if t.strip()) or "(none yet)"
    user = f"""Write the next LinkedIn post.

Post type: {post_type}
Topic: {topic_line}

Recent and upcoming posts on this profile. Don't repeat their hooks, structure or ideas:
<other_posts>
{others}
</other_posts>"""
    return system, user


def clean(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z]*\s*\n|\n```\s*$", "", t).strip()
    if len(t) > 1 and (t[0], t[-1]) in _QUOTE_PAIRS:
        t = t[1:-1].strip()
    t = t.replace("**", "")
    return re.sub(r"\n{3,}", "\n\n", t)


def problems(text: str) -> list[str]:
    out = []
    if len(text) < MIN_CHARS:
        out.append(f"too short ({len(text)} characters)")
    if len(text) > MAX_POST_CHARS - 200:
        out.append(f"too long ({len(text)} characters)")
    if _PREAMBLE.match(text):
        out.append("starts with a preamble instead of the post")
    return out


def generate_post(profile: Profile, *, post_type: str | None = None, topic: str | None = None,
                  state: dict | None = None) -> tuple[str, dict]:
    """Returns (post text, header fields). Raises AIError / AINotConfigured."""
    provider = get_provider(profile)
    state = {} if state is None else state
    if post_type is None and topic is None:
        post_type, topic = take_topic(profile, state)
    post_type = (post_type or pick_post_type(profile)).lower()
    files = post_type_files(profile)
    if post_type not in files:
        raise AIError(f"Unknown post type '{post_type}'. Available: {', '.join(sorted(files))}")
    others = postqueue.recent_texts(profile, 5) + [p.body for p in postqueue.list_posts(profile.queue_dir)[:5]]
    system, user = build_prompt(profile, post_type, files[post_type].read_text(encoding="utf-8"), topic, others)
    text = clean(provider.generate(system, user))
    bad = problems(text)
    if bad:
        raise AIError("The AI's post was rejected: " + "; ".join(bad))
    meta = {
        "type": post_type,
        "topic": topic or "(AI's choice)",
        "source": f"ai:{provider.label}",
        "written_at": datetime.now(profile.tz).isoformat(timespec="seconds"),
    }
    return text, meta
