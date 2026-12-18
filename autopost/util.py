"""Small shared helpers: logging, desktop pop-ups, file locks, time formatting."""
from __future__ import annotations

import fcntl
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, tzinfo
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import LOG_DIR

log = logging.getLogger("autopost")


def setup_logging(verbose: bool = False) -> None:
    """Log to stderr (the systemd journal, when run by the timer) and to logs/autopost.log."""
    if log.handlers:
        return
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(fmt)
    log.addHandler(console)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(LOG_DIR / "autopost.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
    except OSError as e:
        print(f"(can't write the log file: {e})", file=sys.stderr)


def desktop_notify(title: str, body: str = "", urgent: bool = False) -> None:
    """Best-effort desktop pop-up (Linux notify-send). Silently does nothing elsewhere."""
    exe = shutil.which("notify-send")
    if not exe or os.environ.get("AUTOPOST_NO_DESKTOP"):
        return
    env = dict(os.environ)
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        bus = f"/run/user/{os.getuid()}/bus"
        if os.path.exists(bus):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    try:
        subprocess.run(
            [exe, "--app-name=LinkedIn autopost", "-u", "critical" if urgent else "normal", title, body[:400]],
            env=env, timeout=10, check=False, capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class FileLock:
    """An exclusive lock on a file, so two runs never publish for the same profile at once."""

    def __init__(self, path: Path):
        self.path = path
        self.fd: int | None = None

    def acquire(self, wait_seconds: float = 0) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(0.25)

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def _span(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes} min"


def fmt_when(ts: float, tz: tzinfo, now: float | None = None) -> str:
    """'Thu 18 Dec 09:12 (in 2h 05m)'."""
    now = time.time() if now is None else now
    when = datetime.fromtimestamp(ts, tz).strftime("%a %d %b %H:%M")
    delta = ts - now
    rel = "now" if abs(delta) < 60 else (f"in {_span(delta)}" if delta > 0 else f"{_span(-delta)} ago")
    return f"{when} ({rel})"
