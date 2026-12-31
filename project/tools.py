"""Read-only system tools exposed to Gemini."""

from __future__ import annotations

import os
import platform
import shutil
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(r"C:\JarvisWorkspace").resolve()


def system_status() -> str:
    """Returns local clock, OS, Python, and workspace disk info."""
    now = datetime.now().astimezone().strftime("%A, %Y-%m-%d %H:%M %Z")
    usage = shutil.disk_usage(BASE_DIR.anchor or "C:\\")
    free_gb = round(usage.free / (1024**3), 1)
    env_ok = bool(os.getenv("GEMINI_API_KEY"))
    return (
        f"Local time: {now} | "
        f"OS: {platform.system()} {platform.release()} | "
        f"Python: {platform.python_version()} | "
        f"Free disk: {free_gb} GB | "
        f"GEMINI_API_KEY set: {env_ok}"
    )


TOOLS = [system_status]
