"""Post files: the queue, drafts, and the posted/failed archives.

A post is a .md or .txt file. An optional header between '---' lines holds
settings; everything after it is exactly the text that gets published:

    ---
    type: tip
    topic: Writing the README first
    not_before: 2026-12-24 09:00     (optional: don't publish before this, local time)
    visibility: CONNECTIONS          (optional: override the profile's visibility)
    ---
    Try writing the README before you write the code.
    ...

Folders inside each profile:
    queue/   waiting to be published, in file-name order (0001-..., 0002-...)
    drafts/  AI drafts waiting for your review; move a file to queue/ to approve it
    posted/  published posts, with the LinkedIn URL added to the header
    failed/  posts LinkedIn rejected, with the error in the header
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path

from .config import Profile

SUFFIXES = (".md", ".txt")


@dataclass
class Post:
    path: Path
    meta: dict = field(default_factory=dict)
    body: str = ""

    @property
    def type(self) -> str:
        return self.meta.get("type") or "custom"

    @property
    def hook(self) -> str:
        """The first line: what people see before 'see more'."""
        return next((line.strip() for line in self.body.splitlines() if line.strip()), "")

    def not_before(self, tz: tzinfo) -> datetime | None:
        """Raises ValueError if the header value can't be read."""
        raw = (self.meta.get("not_before") or "").strip()
        if not raw:
            return None
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def parse_text(text: str) -> tuple[dict, str]:
    meta: dict = {}
    body = text
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                for line in lines[1:i]:
                    key, sep, value = line.partition(":")
                    if sep and key.strip():
                        meta[key.strip().lower()] = value.strip()
                body = "\n".join(lines[i + 1:])
                break
    return meta, body.strip()


def render(meta: dict, body: str) -> str:
    head = "".join(
        f"{key}: {' '.join(str(value).split())}\n" for key, value in meta.items() if value not in (None, "")
    )
    return (f"---\n{head}---\n" if head else "") + body.strip() + "\n"


def load(path: Path) -> Post:
    meta, body = parse_text(path.read_text(encoding="utf-8"))
    return Post(path, meta, body)


def files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(
        p for p in folder.iterdir()
        if p.is_file() and p.suffix.lower() in SUFFIXES and not p.name.startswith((".", "_"))
    )


def list_posts(folder: Path) -> list[Post]:
    return [load(p) for p in files(folder)]


def next_due(profile: Profile, now: datetime) -> Post | None:
    """First queued post whose not_before (if any) has passed. Bad dates are skipped."""
    for post in list_posts(profile.queue_dir):
        if not post.body:
            continue
        try:
            nb = post.not_before(profile.tz)
        except ValueError:
            continue
        if nb is None or nb <= now:
            return post
    return None


def slugify(text: str, max_len: int = 48) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:max_len].rstrip("-")


def _next_number(profile: Profile) -> int:
    best = 0
    for folder in (profile.queue_dir, profile.drafts_dir, profile.posted_dir, profile.failed_dir):
        for p in files(folder):
            m = re.match(r"(\d+)-", p.name)
            if m:
                best = max(best, int(m.group(1)))
    return best + 1


def _free_path(folder: Path, stem: str) -> Path:
    path, n = folder / f"{stem}.md", 2
    while path.exists():
        path, n = folder / f"{stem}-{n}.md", n + 1
    return path


def add(profile: Profile, body: str, meta: dict | None = None, folder: Path | None = None,
        first: bool = False) -> Post:
    """Save a new post. first=True puts it at the front of the queue."""
    folder = folder or profile.queue_dir
    folder.mkdir(parents=True, exist_ok=True)
    meta = dict(meta or {})
    body = body.strip()
    slug = slugify(next((line for line in body.splitlines() if line.strip()), "")) or slugify(meta.get("type", "")) or "post"
    prefix = f"0000-{datetime.now():%Y%m%d%H%M%S}" if first else f"{_next_number(profile):04d}"
    path = _free_path(folder, f"{prefix}-{slug}")
    path.write_text(render(meta, body), encoding="utf-8")
    return Post(path, meta, body)


def _move(post: Post, folder: Path, extra_meta: dict) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dest = _free_path(folder, post.path.stem)
    dest.write_text(render({**post.meta, **extra_meta}, post.body), encoding="utf-8")
    post.path.unlink()
    return dest


def mark_posted(profile: Profile, post: Post, urn: str, url: str, when: datetime, note: str = "") -> Path:
    return _move(post, profile.posted_dir, {
        "posted_at": when.isoformat(timespec="seconds"), "urn": urn, "url": url, "note": note,
    })


def mark_failed(profile: Profile, post: Post, error, when: datetime) -> Path:
    return _move(post, profile.failed_dir, {
        "failed_at": when.isoformat(timespec="seconds"), "error": str(error)[:400],
    })


def recent_texts(profile: Profile, n: int = 5) -> list[str]:
    """Bodies of the most recently published posts, newest first."""
    posted = files(profile.posted_dir)
    posted.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [load(p).body for p in posted[:n]]
