"""Single source of truth for Jarvis action tiers, app allowlist, and safety policy."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

BASE_DIR = Path(r"C:\JarvisWorkspace").resolve()
PROJECT_DIR = Path(__file__).resolve().parent
APPS_CONFIG_PATH = PROJECT_DIR / "apps.json"

DEFAULT_APPROVED_APPS: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "explorer": "explorer.exe",
    "chrome": "chrome.exe",
    "vscode": "code.cmd",
    "spotify": "spotify.exe",
    "whatsapp": "whatsapp.exe",
    "asphalt": "asphalt.exe",
    "antigravity": "antigravity.exe",
}


class ActionTier(str, Enum):
    """Policy tier assigned to every Jarvis action."""

    TIER_1_AUTO = "TIER_1_AUTO"
    BLOCKED = "BLOCKED"


# Module-level aliases for convenient imports.
TIER_1_AUTO = ActionTier.TIER_1_AUTO
BLOCKED = ActionTier.BLOCKED

BLOCKED_EXECUTABLES: frozenset[str] = frozenset(
    {
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "bash",
        "bash.exe",
        "sh",
        "sh.exe",
        "zsh",
        "wsl",
        "wsl.exe",
        "reg",
        "reg.exe",
        "regedit",
        "regedit.exe",
        "format",
        "format.com",
        "diskpart",
        "diskpart.exe",
        "bcdedit",
        "bcdedit.exe",
        "vssadmin",
        "vssadmin.exe",
        "cipher",
        "cipher.exe",
        "takeown",
        "takeown.exe",
        "icacls",
        "icacls.exe",
        "schtasks",
        "schtasks.exe",
        "sc",
        "sc.exe",
        "net",
        "net.exe",
        "netsh",
        "netsh.exe",
        "wmic",
        "wmic.exe",
        "mshta",
        "mshta.exe",
        "cscript",
        "cscript.exe",
        "wscript",
        "wscript.exe",
        "rundll32",
        "rundll32.exe",
        "certutil",
        "certutil.exe",
    }
)

_SHELL_META_RE = re.compile(r"[;&|`]|(\$\()|(\r|\n)")
_ARG_UNSAFE_RE = re.compile(r"[;&|`<>\r\n\x00]|(\$\()")
_CHROME_APP_ID_RE = re.compile(r"^[a-z]{32}$")
_CHROME_PROFILE_RE = re.compile(r"^[A-Za-z0-9 _.-]+$")
_FLAG_LIKE_RE = re.compile(r"^(?:-+|/[A-Za-z?])")
_ALLOWED_APP_FLAGS: frozenset[str] = frozenset(
    {
        "--new-window",
        "--new-tab",
        "--incognito",
        "--inprivate",
        "--private",
        "--start-maximized",
        "--start-minimized",
        "--fullscreen",
        "--kiosk",
        "--maximized",
        "--minimized",
        "--reuse-window",
    }
)


def _find_invalid_app_arg(args: list[object]) -> str | None:
    """Returns a block reason if any entry arg contains shell metacharacters or unexpected flags."""
    for raw_arg in args:
        if not isinstance(raw_arg, str):
            return "Allowlist entry contains a non-string argument."
        arg = raw_arg.strip()
        if not arg:
            continue
        if _ARG_UNSAFE_RE.search(arg):
            return f"Allowlist entry argument '{arg}' contains unsafe shell characters."
        if _FLAG_LIKE_RE.match(arg):
            lower = arg.lower()
            if lower in _ALLOWED_APP_FLAGS:
                continue
            if lower.startswith("--app="):
                target_url = arg.split("=", 1)[1].strip()
                if not target_url.lower().startswith(("https://", "http://")):
                    return f"Allowlist entry argument '{arg}' has unsupported --app URL scheme."
                continue
            if lower.startswith("--profile-directory="):
                prof = arg.split("=", 1)[1].strip()
                if not prof or not _CHROME_PROFILE_RE.fullmatch(prof):
                    return f"Allowlist entry argument '{arg}' has invalid Chrome profile name."
                continue
            return f"Allowlist entry argument '{arg}' uses an unexpected flag."
    return None

# Imperative / command-like patterns for hard-blocked dangerous requests.
_BLOCKED_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Arbitrary shell execution is blocked.",
        re.compile(
            r"^\s*(?:please\s+)?(?:run|execute|exec|invoke|launch|start|open)\s+"
            r"(?:a\s+|the\s+)?(?:shell|cmd|cmd\.exe|command\s+prompt|terminal|powershell|powershell\.exe|"
            r"pwsh|pwsh\.exe|bash|bash\.exe|wsl|wsl\.exe|subprocess|bat\s+script|ps1\s+script)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Arbitrary shell command syntax is blocked.",
        re.compile(
            r"\b(?:cmd\s*/c|cmd\.exe\s*/c|powershell(?:\.exe)?\s+-(?:c|command|enc|encodedcommand)|"
            r"pwsh(?:\.exe)?\s+-(?:c|command)|bash\s+-c|subprocess\.(?:run|popen|call|check_output|check_call)|"
            r"os\.system|os\.popen)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Registry modification is blocked.",
        re.compile(
            r"(?:\breg\s+(?:add|delete|import|restore|copy|load|unload|save)\b|"
            r"\b(?:set-itemproperty|new-itemproperty|remove-itemproperty)\b|"
            r"\b(?:run|execute|open|launch|start|invoke)\s+(?:the\s+)?regedit(?:\.exe)?\b|"
            r"\b(?:edit|modify|change|delete|wipe|write|update|open)\s+(?:the\s+)?(?:windows\s+)?registry\b|"
            r"\b(?:hklm|hkcu|hkcr|hku|hkcc|hkey_[a-z_]+)\\)",
            re.IGNORECASE,
        ),
    ),
    (
        "Disk formatting and partition manipulation are blocked.",
        re.compile(
            r"(?:\b(?:diskpart(?:\.exe)?|mkfs(?:\.[a-z0-9]+)?|format-volume|clear-disk|initialize-disk)\b|"
            r"\bformat\s+(?:drive\s+)?[a-z]:|\b(?:wipe|erase|reformat)\s+(?:the\s+|my\s+)?(?:disk|drive|hard\s*drive|ssd|hdd|c:)\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "System destruction commands are blocked.",
        re.compile(
            r"(?:\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b|"
            r"\b(?:del|erase|rmdir|rd)\s+/[sqf]+|"
            r"\b(?:bcdedit|vssadmin\s+delete|wbadmin\s+delete|cipher\s+/w|takeown\s+/f)\b|"
            r"\b(?:delete|wipe|destroy|remove|erase)\s+(?:the\s+|my\s+)?(?:system32|windows\s+folder|boot\s+sector|os|entire\s+drive|c:\\)\b)",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class PolicyDecision:
    """Result of evaluating an action against Jarvis's security policy."""

    tier: ActionTier
    allowed: bool
    reason: str
    summary: str
    target_path: str | None = None

    @property
    def is_blocked(self) -> bool:
        """True when the action is unconditionally blocked."""
        return not self.allowed or self.tier == ActionTier.BLOCKED


def preview_snippet(text: str, limit: int = 160) -> str:
    """Compacts text into a single-line preview snippet."""
    compact = " ".join(text.splitlines()).strip()
    if len(compact) <= limit:
        return compact
    return compact[:limit] + "..."


def _is_existing_dir(path_str: str) -> bool:
    """Returns True if path_str points to an existing directory on disk."""
    try:
        cleaned = (path_str or "").strip()
        return bool(cleaned) and Path(cleaned).is_dir()
    except OSError:
        return False


def get_folder_entry_path(entry: object) -> str | None:
    """Returns the target directory path if an apps.json entry is a folder entry.

    Recognizes plain string directory paths that exist on disk, or structured
    dicts with ``type == "folder"`` and a non-empty ``path`` (or a dict with a
    ``path`` that exists as a directory).
    """
    if isinstance(entry, str):
        cleaned = entry.strip()
        return cleaned if _is_existing_dir(cleaned) else None
    if isinstance(entry, dict):
        raw_type = str(entry.get("type") or "").strip().lower()
        raw_path = entry.get("path")
        if isinstance(raw_path, str) and raw_path.strip():
            cleaned = raw_path.strip()
            if raw_type == "folder" or _is_existing_dir(cleaned):
                return cleaned
    return None


def is_folder_app_entry(entry: object) -> bool:
    """Returns True when an apps.json entry launches a folder instead of an exe/PWA."""
    return get_folder_entry_path(entry) is not None


_UWP_URI_PREFIX = "shell:appsfolder\\"


def get_uwp_entry_uri(entry: object) -> str | None:
    """Returns the shell:AppsFolder URI if an apps.json entry is a UWP target.

    Recognizes plain strings starting with ``shell:AppsFolder\\``, or structured
    dicts with ``type == "uwp"`` and a ``uri`` field (or any dict whose ``uri``
    starts with ``shell:AppsFolder\\``).
    """
    if isinstance(entry, str):
        cleaned = entry.strip()
        if cleaned.lower().startswith(_UWP_URI_PREFIX) and len(cleaned) > len(_UWP_URI_PREFIX):
            return cleaned
        return None
    if isinstance(entry, dict):
        raw_type = str(entry.get("type") or "").strip().lower()
        raw_uri = entry.get("uri")
        if isinstance(raw_uri, str) and raw_uri.strip():
            cleaned = raw_uri.strip()
            if (
                cleaned.lower().startswith(_UWP_URI_PREFIX)
                and len(cleaned) > len(_UWP_URI_PREFIX)
            ) or raw_type == "uwp":
                return cleaned
    return None


def is_uwp_app_entry(entry: object) -> bool:
    """Returns True when an apps.json entry launches a UWP / shell:AppsFolder app."""
    return get_uwp_entry_uri(entry) is not None


def _sanitize_app_entry(value: object) -> str | dict[str, object] | None:
    """Validates an apps.json entry (string path, folder/UWP dict, or exe/PWA/lnk dict)."""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned if cleaned else None

    if not isinstance(value, dict):
        return None

    entry: dict[str, object] = {}
    for field_name in ("exe", "profile", "app_id", "lnk", "path", "type", "uri"):
        raw_val = value.get(field_name)
        if isinstance(raw_val, str) and raw_val.strip():
            cleaned = raw_val.strip()
            entry[field_name] = cleaned.lower() if field_name == "type" else cleaned

    raw_args = value.get("args")
    if isinstance(raw_args, list):
        clean_args = [str(item) for item in raw_args if isinstance(item, str) and item.strip()]
        if clean_args:
            entry["args"] = clean_args

    is_folder = entry.get("type") == "folder" and "path" in entry
    is_existing_path_dir = "path" in entry and _is_existing_dir(str(entry["path"]))
    is_uwp = get_uwp_entry_uri(entry) is not None
    if not (
        is_folder
        or is_existing_path_dir
        or is_uwp
        or any(k in entry for k in ("exe", "app_id", "lnk"))
    ):
        return None
    return entry


def load_approved_apps(config_path: Path | None = None) -> dict[str, str | dict[str, object]]:
    """Loads allowlisted apps from apps.json if present, merged over defaults.

    Entries may be plain executable strings or structured dicts containing
    any of ``exe``, ``args``, ``profile``, ``app_id``, ``lnk``, ``path``,
    ``type``, or ``uri``.
    """
    apps: dict[str, str | dict[str, object]] = dict(DEFAULT_APPROVED_APPS)
    path = (config_path or APPS_CONFIG_PATH).resolve()
    if not path.exists():
        return apps

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return apps

    if not isinstance(data, dict):
        return apps

    for key, value in data.items():
        if not isinstance(key, str):
            continue
        clean_key = key.strip().lower()
        if not clean_key:
            continue
        sanitized = _sanitize_app_entry(value)
        if sanitized is not None:
            apps[clean_key] = sanitized
    return apps


def classify_tier1_action(
    action: str,
    summary: str,
    reason: str = "Allowed Tier 1 local/safe action.",
    target_path: str | None = None,
) -> PolicyDecision:
    """Constructs a standardized TIER_1_AUTO PolicyDecision."""
    return PolicyDecision(
        tier=ActionTier.TIER_1_AUTO,
        allowed=True,
        reason=reason or f"Tier 1 action '{action}' allowed.",
        summary=summary,
        target_path=target_path,
    )


def classify_blocked(
    reason: str,
    summary: str,
    target_path: str | None = None,
) -> PolicyDecision:
    """Constructs a standardized BLOCKED PolicyDecision."""
    return PolicyDecision(
        tier=ActionTier.BLOCKED,
        allowed=False,
        reason=reason,
        summary=summary,
        target_path=target_path,
    )


def classify_command_safety(text: str) -> PolicyDecision | None:
    """Checks free-form user text for hard-blocked dangerous commands.

    Returns a BLOCKED PolicyDecision if unsafe, or None if no hard block matched.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    for reason, pattern in _BLOCKED_COMMAND_PATTERNS:
        if pattern.search(raw):
            return classify_blocked(
                reason=reason,
                summary=f"BLOCKED command: {preview_snippet(raw, 100)}",
                target_path=None,
            )

    return None


def _is_blocked_executable(name_or_path: str) -> bool:
    raw = (name_or_path or "").strip().lower()
    if not raw:
        return True
    if _SHELL_META_RE.search(raw):
        return True
    path_obj = Path(raw)
    name = path_obj.name.lower()
    stem = path_obj.stem.lower()
    return name in BLOCKED_EXECUTABLES or stem in BLOCKED_EXECUTABLES


def classify_app_launch(
    app_name: str,
    approved_apps: Mapping[str, object] | None = None,
) -> PolicyDecision:
    """Classifies an application launch request against the allowlist and safety rules.

    Non-allowlisted targets fail closed (BLOCKED) since Tier-3 confirmation has been removed.
    """
    raw = (app_name or "").strip()
    if not raw:
        return classify_blocked(
            reason="Application name cannot be empty.",
            summary="BLOCKED empty app launch",
            target_path=None,
        )

    if _is_blocked_executable(raw):
        return classify_blocked(
            reason=f"Launching '{raw}' is blocked (shell/system/registry utility).",
            summary=f"BLOCKED launch of '{raw}'",
            target_path=raw,
        )

    source_apps = load_approved_apps() if approved_apps is None else approved_apps
    normalized: dict[str, str | dict[str, object]] = {}
    for k, v in source_apps.items():
        if not isinstance(k, str) or not k.strip():
            continue
        sanitized = _sanitize_app_entry(v)
        if sanitized is not None:
            normalized[k.strip().lower()] = sanitized

    key = raw.lower()
    entry = normalized.get(key)
    if entry is not None:
        folder_path = get_folder_entry_path(entry)
        if folder_path is not None:
            if _SHELL_META_RE.search(folder_path):
                return classify_blocked(
                    reason=f"Allowlist folder entry '{key}' contains unsafe characters.",
                    summary=f"BLOCKED folder launch '{key}'",
                    target_path=folder_path,
                )
            return PolicyDecision(
                tier=ActionTier.TIER_1_AUTO,
                allowed=True,
                reason=f"Folder '{key}' is allowlisted.",
                summary=f"OPEN_FOLDER {key} ({folder_path})",
                target_path=folder_path,
            )

        uwp_uri = get_uwp_entry_uri(entry)
        if uwp_uri is not None:
            if (
                not uwp_uri.lower().startswith(_UWP_URI_PREFIX)
                or len(uwp_uri) <= len(_UWP_URI_PREFIX)
                or _SHELL_META_RE.search(uwp_uri)
            ):
                return classify_blocked(
                    reason=f"Allowlist UWP entry '{key}' has invalid or unsafe URI.",
                    summary=f"BLOCKED UWP launch '{key}'",
                    target_path=uwp_uri,
                )
            return PolicyDecision(
                tier=ActionTier.TIER_1_AUTO,
                allowed=True,
                reason=f"UWP app '{key}' is allowlisted.",
                summary=f"LAUNCH_UWP {key} ({uwp_uri})",
                target_path=uwp_uri,
            )

        if isinstance(entry, str):
            if _is_blocked_executable(entry):
                return classify_blocked(
                    reason=(
                        f"Allowlist entry '{key}' maps to blocked executable '{entry}'."
                    ),
                    summary=f"BLOCKED launch of '{key}' ({entry})",
                    target_path=entry,
                )
            return PolicyDecision(
                tier=ActionTier.TIER_1_AUTO,
                allowed=True,
                reason=f"Application '{key}' is allowlisted.",
                summary=f"LAUNCH {key} ({entry})",
                target_path=entry,
            )

        # Structured entry (exe / args / profile / app_id / lnk).
        exe = str(entry["exe"]) if "exe" in entry else None
        lnk = str(entry["lnk"]) if "lnk" in entry else None
        app_id = str(entry["app_id"]) if "app_id" in entry else None
        profile = str(entry.get("profile") or "Default")

        if exe and _is_blocked_executable(exe):
            return classify_blocked(
                reason=f"Allowlist entry '{key}' maps to blocked executable '{exe}'.",
                summary=f"BLOCKED launch of '{key}' ({exe})",
                target_path=exe,
            )
        if lnk and _is_blocked_executable(lnk):
            return classify_blocked(
                reason=f"Allowlist entry '{key}' shortcut '{lnk}' is blocked.",
                summary=f"BLOCKED launch of '{key}' ({lnk})",
                target_path=lnk,
            )
        if app_id and not _CHROME_APP_ID_RE.fullmatch(app_id):
            return classify_blocked(
                reason=f"Allowlist entry '{key}' has invalid Chrome app_id.",
                summary=f"BLOCKED launch of '{key}'",
                target_path=app_id,
            )
        if _SHELL_META_RE.search(profile):
            return classify_blocked(
                reason=f"Allowlist entry '{key}' has unsafe Chrome profile name.",
                summary=f"BLOCKED launch of '{key}'",
                target_path=profile,
            )
        raw_args = entry.get("args")
        if isinstance(raw_args, list):
            arg_error = _find_invalid_app_arg(raw_args)
            if arg_error is not None:
                return classify_blocked(
                    reason=f"Allowlist entry '{key}': {arg_error}",
                    summary=f"BLOCKED launch of '{key}'",
                    target_path=key,
                )

        if app_id:
            target = exe or r"C:\Program Files\Google\Chrome\Application\chrome_proxy.exe"
            summary = f"LAUNCH {key} PWA (profile={profile}, app_id={app_id})"
        elif exe:
            target = exe
            summary = f"LAUNCH {key} ({exe})"
        else:
            target = lnk
            summary = f"LAUNCH {key} ({lnk})"

        return PolicyDecision(
            tier=ActionTier.TIER_1_AUTO,
            allowed=True,
            reason=f"Application '{key}' is allowlisted.",
            summary=summary,
            target_path=target,
        )

    return classify_blocked(
        reason=f"Application '{raw}' is not on the allowlist.",
        summary=f"BLOCKED non-allowlisted app '{raw}'",
        target_path=raw,
    )
