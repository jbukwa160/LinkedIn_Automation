"""Paths, .env loading and per-profile settings.

A *profile* is one LinkedIn account plus everything about how it posts:
schedule, voice, post types, AI writer, and its own queue of posts.
Each profile is a folder: profiles/<name>/ (see profiles/default/profile.toml).
"""
from __future__ import annotations

import copy
import json
import os
import re
import tomllib
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
PROFILES_DIR = Path(os.environ.get("AUTOPOST_PROFILES_DIR") or ROOT / "profiles")
POST_TYPES_DIR = ROOT / "post_types"
LOG_DIR = Path(os.environ.get("AUTOPOST_LOG_DIR") or ROOT / "logs")

DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SOURCES = ("queue_only", "queue_then_ai")

# Every setting and its default. profile.toml only needs the ones you change.
DEFAULTS: dict = {
    "enabled": True,
    "display_name": "",
    "linkedin": {
        "client_id_env": "LINKEDIN_CLIENT_ID",          # names of the .env variables, not the values
        "client_secret_env": "LINKEDIN_CLIENT_SECRET",
        "scopes": "openid profile w_member_social",
        "redirect_port": 8765,
        "visibility": "PUBLIC",                          # PUBLIC or CONNECTIONS
        "author_urn": "",                                # empty = the account that logged in
        "api_version": "",                               # empty = detect automatically
    },
    "schedule": {
        "min_hours": 2.0,
        "max_hours": 3.0,
        "active_hours": "07:00-24:00",
        "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        "timezone": "",                                  # empty = this computer's time zone
        "max_posts_per_day": 10,
        "start_jitter_minutes": 40,
    },
    "content": {
        "source": "queue_then_ai",                       # queue_only | queue_then_ai
        "language": "English",
        "max_hashtags": 3,
        "review_ai_posts": False,
        "post_types": {"insight": 3, "tip": 3, "list": 2, "hot_take": 1, "question": 1, "myth_vs_reality": 1},
    },
    "ai": {
        "provider": "anthropic",
        "model": "",
        "api_key_env": "",
        "base_url": "",
        "effort": "medium",
        "max_tokens": 16000,
    },
    "notifications": {
        "desktop": True,
        "on_post": True,
    },
}


class ConfigError(RuntimeError):
    pass


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load KEY=value lines from .env. Real environment variables win; empty values are skipped."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key and value and key not in os.environ:
            os.environ[key] = value


def write_json_atomic(path: Path, data, mode: int = 0o644) -> None:
    """Write JSON so a crash never leaves a half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        # post_types is replaced wholesale, so deleting a type in profile.toml really removes it.
        if isinstance(value, dict) and isinstance(out.get(key), dict) and key != "post_types":
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def parse_windows(spec: str) -> list[tuple[int, int]]:
    """'07:00-12:00, 14:00-24:00' -> [(420, 720), (840, 1440)] in minutes. Empty or 'always' = all day."""
    spec = (spec or "").strip().lower()
    if spec in ("", "always", "any", "00:00-24:00"):
        return [(0, 1440)]
    windows = []
    for part in (p.strip() for p in spec.split(",") if p.strip()):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", part)
        if not m:
            raise ConfigError(f"schedule.active_hours: can't read '{part}' (use HH:MM-HH:MM, e.g. 07:00-23:00)")
        h1, m1, h2, m2 = map(int, m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if m1 > 59 or m2 > 59 or not 0 <= start < 1440 or not 0 < end <= 1440 or end <= start:
            raise ConfigError(f"schedule.active_hours: '{part}' must be a forward range inside one day (end may be 24:00)")
        windows.append((start, end))
    return sorted(windows)


def parse_days(spec) -> set[int]:
    """['mon-fri', 'sun'] or 'weekdays' -> {0, 1, 2, 3, 4, 6} (Monday = 0)."""
    items = spec if isinstance(spec, list) else re.split(r"[,\s]+", str(spec))
    days: set[int] = set()
    for item in (str(i).strip().lower() for i in items if str(i).strip()):
        if item in ("daily", "all", "everyday"):
            days |= set(range(7))
        elif item == "weekdays":
            days |= set(range(5))
        elif item == "weekends":
            days |= {5, 6}
        else:
            a, _, b = item.partition("-")
            try:
                i, j = DAY_NAMES.index(a[:3]), DAY_NAMES.index((b or a)[:3])
            except ValueError:
                raise ConfigError(f"schedule.days: unknown day '{item}' (use mon, tue, ... or ranges like mon-fri)") from None
            days |= set(range(i, j + 1)) if i <= j else set(range(i, 7)) | set(range(0, j + 1))
    if not days:
        raise ConfigError("schedule.days: no posting days configured")
    return days


def _local_tz() -> tzinfo:
    """The computer's time zone, DST-aware when it can be found by name."""
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            target = os.path.realpath("/etc/localtime")
            if "zoneinfo/" in target:
                name = target.split("zoneinfo/", 1)[1]
        except OSError:
            name = ""
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return datetime.now().astimezone().tzinfo  # fixed offset; fine as a last resort


class Profile:
    def __init__(self, name: str):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name or ""):
            raise ConfigError(f"Bad profile name '{name}' (use letters, digits, '-', '_', '.').")
        self.name = name
        self.dir = PROFILES_DIR / name
        self.config_file = self.dir / "profile.toml"
        if not self.config_file.exists():
            known = ", ".join(list_profiles()) or "none"
            raise ConfigError(f"No profile '{name}' (missing {self.config_file}). Profiles: {known}.")
        try:
            raw = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{self.config_file}: {e}") from e
        self.cfg = _merge(DEFAULTS, raw)
        sched = self.cfg["schedule"]
        self.windows = parse_windows(sched["active_hours"])
        self.days = parse_days(sched["days"])
        if sched["timezone"]:
            try:
                self.tz: tzinfo = ZoneInfo(sched["timezone"])
            except (ZoneInfoNotFoundError, ValueError):
                raise ConfigError(f"schedule.timezone: unknown time zone '{sched['timezone']}'") from None
        else:
            self.tz = _local_tz()
        self._validate()

    def _validate(self) -> None:
        s, c, li = self.cfg["schedule"], self.cfg["content"], self.cfg["linkedin"]
        try:
            lo, hi = float(s["min_hours"]), float(s["max_hours"])
        except (TypeError, ValueError):
            raise ConfigError("schedule.min_hours and max_hours must be numbers") from None
        if lo <= 0 or hi < lo:
            raise ConfigError("schedule: need 0 < min_hours <= max_hours")
        cap = s["max_posts_per_day"]
        if not isinstance(cap, int) or not 1 <= cap <= 50:
            raise ConfigError("schedule.max_posts_per_day must be a whole number from 1 to 50")
        if c["source"] not in SOURCES:
            raise ConfigError(f"content.source must be one of: {', '.join(SOURCES)}")
        if str(li["visibility"]).upper() not in ("PUBLIC", "CONNECTIONS"):
            raise ConfigError("linkedin.visibility must be PUBLIC or CONNECTIONS")
        for key, weight in c["post_types"].items():
            if isinstance(weight, bool) or not isinstance(weight, (int, float)) or weight < 0:
                raise ConfigError(f"content.post_types.{key}: weight must be a number >= 0")

    # ---- files and folders -------------------------------------------------
    @property
    def queue_dir(self) -> Path:
        return self.dir / "queue"

    @property
    def drafts_dir(self) -> Path:
        return self.dir / "drafts"

    @property
    def posted_dir(self) -> Path:
        return self.dir / "posted"

    @property
    def failed_dir(self) -> Path:
        return self.dir / "failed"

    @property
    def token_file(self) -> Path:
        return self.dir / "token.json"

    @property
    def state_file(self) -> Path:
        return self.dir / "state.json"

    @property
    def lock_file(self) -> Path:
        return self.dir / ".lock"

    # ---- convenience -------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    @property
    def label(self) -> str:
        return self.cfg.get("display_name") or self.name

    @property
    def env_suffix(self) -> str:
        """'my-brand' -> 'MY_BRAND', used for per-profile env vars like LINKEDIN_ACCESS_TOKEN_MY_BRAND."""
        return re.sub(r"[^A-Z0-9]", "_", self.name.upper())

    def app_credentials(self) -> tuple[str, str]:
        li = self.cfg["linkedin"]
        cid = os.environ.get(li["client_id_env"], "").strip()
        secret = os.environ.get(li["client_secret_env"], "").strip()
        if not cid or not secret:
            raise ConfigError(f"Set {li['client_id_env']} and {li['client_secret_env']} in .env (your LinkedIn app's credentials).")
        return cid, secret

    def text_file(self, name: str) -> str:
        path = self.dir / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def load_state(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.state_file.rename(self.state_file.with_suffix(".corrupt.json"))
        return {}

    def save_state(self, state: dict) -> None:
        write_json_atomic(self.state_file, state)


def list_profiles(include_hidden: bool = False) -> list[str]:
    """Profile folder names. Folders starting with '_' (like _template) are templates, not profiles."""
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(
        p.name for p in PROFILES_DIR.iterdir()
        if p.is_dir() and (p / "profile.toml").exists() and (include_hidden or not p.name.startswith(("_", ".")))
    )
