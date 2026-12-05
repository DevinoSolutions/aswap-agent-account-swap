"""Tool settings persisted at ``<backup_root>/settings.json``.

One versioned JSON file for user-tunable claude-swap preferences, written
atomically with the backup dir's 0600/0700 modes. v1 carries the
``autoswitch`` and ``ui`` sections; other sections can be added additively.
Unknown keys (future fields, other tools' experiments) survive a round trip.

Reading is forgiving — a missing or corrupt file yields defaults with a logged
warning, never a crash — so a bad hand edit degrades to default behavior.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from claude_swap import statedb
from claude_swap.endpoints import scaled  # test-only clock scale (1.0 outside tests)
from claude_swap.exceptions import ConfigError
from claude_swap.fsutil import replace_with_retry

SETTINGS_SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class AutoSwitchSettings:
    """Policy knobs for the auto-switch engine (``aswap auto``).

    ``threshold`` is binding-window utilization (max of the 5h/7d percentages):
    at or above it the engine looks for a better account. 90 rather than 95
    leaves margin for the macOS ~30s Keychain pickup tail and for heavy
    subagent turns burning past the mark before a swap lands. A proactive
    candidate must itself sit below the threshold (never land somewhere that
    re-triggers next tick) and beat the active account's utilization by at
    least ``hysteresis_pct``, so two accounts hovering at the line never
    ping-pong while a strictly better account is always taken.
    """

    # Master switch. False = observe only: usage is still collected on
    # cadence (so `watch`, the TUI and any external placer keep a warm
    # cache), but the active account is never changed. True by default, so
    # every existing user's behaviour is unchanged.
    enabled: bool = True
    threshold: float = 90.0
    interval_seconds: float = 60.0
    cooldown_seconds: float = 300.0
    hysteresis_pct: float = 10.0
    strategy: str = "best"  # "best" (most headroom) or "consume-first" (soonest weekly reset)
    include_api_key_accounts: bool = False
    unhealthy_ticks: int = 3
    # Comma-separated model display name(s) (e.g. "Fable" or "Fable,Opus"),
    # or "all" for every scoped window an account reports. Each named model's
    # per-model weekly limit is folded into the binding window, so the engine
    # switches off an account whose model quota is exhausted even while its
    # 5h/7d windows still have headroom. None = account-wide 5h/7d only
    # (default).
    model: str | None = None
    # Also fold in the per-model weekly limit of every model a chat on this
    # machine ran within the last few minutes (live_usage.active_models): a
    # nearly spent Fable limit moves the work only while a chat uses Fable,
    # and auto returns to draining the weekly quota once none does.
    models_from_chats: bool = True
    # Opt-in: let `aswap auto` also keep OAuth accounts' five-hour windows
    # started. The warmer keeps its own five-hour duplicate-spend guard.
    warmup_five_hour: bool = False
    # After a switch made outside the engine (`aswap switch`, the TUI, an
    # in-app `/login`), how long the engine leaves that account alone for its
    # OPTIONAL moves (consume-first). Moves that protect the session — at the
    # limit, over the threshold, failover — still happen. 0 disables.
    manual_hold_minutes: float = 60.0
    # The hold's on/off switch, kept apart from its length so turning it off
    # and on again keeps a custom ``manual_hold_minutes``.
    manual_hold: bool = True
    # Comma-separated accounts (emails or slot numbers) auto uses up first,
    # in this order, over every other rule: consume-first ordering, the
    # manual hold, the cooldown. Only the limit moves it off one, and then
    # onto the next priority account with room. None = no priority.
    priority: str | None = None
    # A Claude Code `/login` aswap does not manage yet is added to the next
    # free slot by `aswap auto` (and the TUI's engine) once it has been
    # stable for two polls, and a re-login for a managed slot refreshes its
    # stored credential — no `aswap add` by hand. OAuth logins only.
    auto_add_accounts: bool = True
    # Start `aswap auto` when the user logs in (a per-user login entry, see
    # login_start.py). Off by default: it adds an entry outside aswap's data.
    start_on_login: bool = False
    # CVP accounts (cvp.py: a Mythos model offered = Cyber Verification
    # Program) are scarce. "lastResort": auto uses one only when no other
    # account can take the work, and leaves it as soon as one can. "never":
    # auto never picks one. "normal": no special treatment.
    cvp_policy: str = "lastResort"
    # A reserved CVP account counts as a normal one while its weekly quota
    # is about to be lost (weekly reset or plan end this many hours away).
    # 0 = off.
    cvp_release_hours: float = 12.0

    @property
    def hold_minutes(self) -> float:
        """The manual hold in force: its length, or 0 when it is switched off."""
        return self.manual_hold_minutes if self.manual_hold else 0.0


@dataclass(frozen=True)
class ProfileSettings:
    """Policy for the per-account session profiles (``profiles`` section).

    ``persistent`` asks aswap to keep a profile logged in across an
    ordinary token rotation instead of dropping its credential material and
    making the next launch re-bootstrap. Default ``false``: with it unset
    every dehydration decision is bit-for-bit today's. It changes only the
    benign ROTATION case — a re-login, an import or a switch genuinely
    changes the token family, so those still re-bootstrap the profile.
    """

    persistent: bool = False


@dataclass(frozen=True)
class UiSettings:
    """Appearance preferences (``ui`` section). ``theme`` selects the TUI/CLI
    color theme; ``auto`` follows terminal-background detection."""

    theme: str = "auto"
    view: str = "combined"
    # ``aswap list`` order: "slot" (account number) or "priority" (the order
    # auto prefers switch targets, most preferred first).
    list_order: str = "priority"


@dataclass(frozen=True)
class LoginSettings:
    """``aswap login`` (``login`` section).

    ``push_to`` is a comma-separated list of SSH hosts. After a login mints
    this machine's Claude Code token, each host gets a token of its own for
    the same account (``aswap token push``): a refresh token is single-use,
    so machines sharing one would invalidate each other.
    """

    push_to: str | None = None


_SECTION_DEFAULT_SOURCES = {
    "autoswitch": AutoSwitchSettings,
    "profiles": ProfileSettings,
    "ui": UiSettings,
    "login": LoginSettings,
}

# Boolean keys where a JSON *string* must NOT be believed. `bool("false")`
# is True and `bool("")` is False, so a hand-edited value could silently
# move any of these either way. Each therefore demands a real JSON boolean
# and falls back to its DEFAULT otherwise — i.e. to today's behaviour, never
# to a guess. Membership is decided by consequence: these are the keys where
# reading the file wrong spends quota, changes what is kept on disk, or
# stops aswap doing the job it was left running to do.
_STRICT_BOOL_KEYS = frozenset(
    {
        "autoswitch.enabled",
        "autoswitch.warmupFiveHour",
        "autoswitch.autoAddAccounts",
        "profiles.persistent",
    }
)


@dataclass(frozen=True)
class SettingSpec:
    """Metadata for one user-tunable settings.json key.

    Single source of truth for bounds/choices: both the lenient clamp on load
    (`_clamped`) and the strict validation in `aswap config set`
    (`parse_setting_value`) read from here, so the two can't drift.
    """

    section: str  # top-level JSON section ("autoswitch", "ui")
    json_key: str  # camelCase key inside the section
    field: str  # snake_case AutoSwitchSettings field
    kind: str  # "float" | "int" | "bool" | "choice"
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    help: str = ""

    @property
    def dotted(self) -> str:
        return f"{self.section}.{self.json_key}"

    @property
    def default(self):
        return getattr(_SECTION_DEFAULT_SOURCES[self.section](), self.field)


# settings.json uses camelCase (matching the repo's other JSON artifacts);
# dataclass fields stay snake_case.
SETTING_SPECS: dict[str, SettingSpec] = {
    spec.dotted: spec
    for spec in (
        SettingSpec(
            "autoswitch", "enabled", "enabled", "bool",
            help="Let aswap change the active account at all",
        ),
        SettingSpec(
            "autoswitch", "threshold", "threshold", "float", 50.0, 99.9,
            help="Switch when the binding 5h/7d window reaches this pct",
        ),
        SettingSpec(
            "autoswitch", "intervalSeconds", "interval_seconds", "float",
            scaled(15.0), 3600.0,
            help="Poll interval for the aswap auto loop, in seconds",
        ),
        SettingSpec(
            "autoswitch", "cooldownSeconds", "cooldown_seconds", "float", 0.0, 86400.0,
            help="Minimum seconds between proactive switches",
        ),
        SettingSpec(
            "autoswitch", "hysteresisPct", "hysteresis_pct", "float", 0.0, 50.0,
            help="A target must beat the active account by this many pct",
        ),
        SettingSpec(
            "autoswitch", "strategy", "strategy", "choice",
            choices=("best", "consume-first"),
            help="How auto-switch picks the target account",
        ),
        SettingSpec(
            "autoswitch", "includeApiKeyAccounts", "include_api_key_accounts", "bool",
            help="Allow rotating onto managed API-key accounts (bill per token)",
        ),
        SettingSpec(
            "autoswitch", "unhealthyTicks", "unhealthy_ticks", "int", 1, 100,
            help="Consecutive failed polls before an account is unhealthy",
        ),
        SettingSpec(
            "autoswitch", "model", "model", "string",
            help="Also switch on these models' weekly limits (e.g. Fable, Fable,Opus, or all)",
        ),
        SettingSpec(
            "autoswitch", "modelsFromChats", "models_from_chats", "bool",
            help="Also switch on the weekly limit of any model a chat used in the last 10 minutes",
        ),
        SettingSpec(
            "autoswitch", "warmupFiveHour", "warmup_five_hour", "bool",
            help="Let aswap auto start cold or unconfirmed five-hour windows",
        ),
        SettingSpec(
            "autoswitch", "manualHoldMinutes", "manual_hold_minutes", "float",
            0.0, 1440.0,
            help="Minutes auto leaves a hand-picked account alone (0 = off)",
        ),
        SettingSpec(
            "autoswitch", "manualHold", "manual_hold", "bool",
            help="Hold a hand-picked account for manualHoldMinutes (false = off)",
        ),
        SettingSpec(
            "autoswitch", "priority", "priority", "string",
            help="Accounts auto uses up first, in order (emails or numbers, comma-separated)",
        ),
        SettingSpec(
            "autoswitch", "autoAddAccounts", "auto_add_accounts", "bool",
            help="Let aswap auto add new Claude Code logins (no aswap add)",
        ),
        SettingSpec(
            "autoswitch", "startOnLogin", "start_on_login", "bool",
            help="Start aswap auto when you log in (adds a per-user login entry)",
        ),
        SettingSpec(
            "autoswitch", "cvpPolicy", "cvp_policy", "choice",
            choices=("lastResort", "never", "normal"),
            help="CVP accounts: lastResort (only when nothing else can work), never, or normal",
        ),
        SettingSpec(
            "autoswitch", "cvpReleaseHours", "cvp_release_hours", "float", 0.0, 168.0,
            help="Use a CVP account normally when its weekly quota is lost within this many hours (0 = off)",
        ),
        SettingSpec(
            "profiles", "persistent", "persistent", "bool",
            help="Keep session profiles logged in across token rotations",
        ),
        SettingSpec(
            "ui", "theme", "theme", "choice", choices=("dark", "light", "auto"),
            help="Color theme; auto follows the terminal background",
        ),
        SettingSpec(
            "ui", "view", "view", "choice",
            choices=("combined", "claude", "codex"),
            help="Dashboard view: both providers, or only one",
        ),
        SettingSpec(
            "ui", "listOrder", "list_order", "choice", choices=("slot", "priority"),
            help="aswap list order: slot number, or auto's switch priority (most preferred first)",
        ),
        SettingSpec(
            "login", "pushTo", "push_to", "string",
            help="SSH hosts that get their own token at each aswap login (comma-separated)",
        ),
    )
}

_AUTOSWITCH_KEYS: dict[str, str] = {
    spec.field: spec.json_key
    for spec in SETTING_SPECS.values()
    if spec.section == "autoswitch"
}


def settings_path(backup_root: Path) -> Path:
    return backup_root / SETTINGS_FILENAME


def parse_model_names(value: str | None) -> tuple[str, ...]:
    """Split a comma-separated model list, trimmed and case-insensitively
    deduped (first spelling wins). Shared by the auto engine and the manual
    switch strategies so both read ``autoswitch.model`` identically."""
    if not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def parse_priority(value: str | None) -> tuple[str, ...]:
    """Split ``autoswitch.priority`` into its accounts, in order, trimmed and
    case-insensitively deduped (an email's case never matters)."""
    if not value:
        return ()
    seen: dict[str, str] = {}
    for part in value.replace(" ", ",").split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen[name.lower()] = name
    return tuple(seen.values())


def _strict_bool(spec: SettingSpec, value):
    """A strict-bool key's value, or its default with a warning.

    Shared by both loaders so ``_STRICT_BOOL_KEYS`` means the same thing in
    every section — the entry for ``profiles.persistent`` was dead while
    only ``_clamped`` (which walks ``autoswitch`` alone) consulted it.

    The warning is the point. Reverting in silence is how a hand-edited
    ``"false"`` reads back as ``True`` and aswap keeps doing the thing the
    user believed they had just switched off, with nothing anywhere saying
    the value was ignored.
    """
    if isinstance(value, bool):
        return value
    _logger.warning(
        "settings.json: %s must be true or false, got %r; using %r",
        spec.dotted, value, spec.default,
    )
    return spec.default


def _clamped(settings: AutoSwitchSettings) -> AutoSwitchSettings:
    """Clamp values into the SETTING_SPECS ranges; bad types → the default."""

    def num(value, default: float, lo: float, hi: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return float(min(max(value, lo), hi))

    kwargs = {}
    for spec in SETTING_SPECS.values():
        if spec.section != "autoswitch":
            continue
        value = getattr(settings, spec.field)
        if spec.kind in ("float", "int"):
            clamped = num(value, spec.default, spec.lo, spec.hi)
            kwargs[spec.field] = int(clamped) if spec.kind == "int" else clamped
        elif spec.kind == "bool":
            if spec.dotted in _STRICT_BOOL_KEYS:
                # Only a real JSON boolean may move this key. In particular,
                # the string "false" is truthy.
                kwargs[spec.field] = _strict_bool(spec, value)
            else:
                kwargs[spec.field] = bool(value)
        elif spec.kind == "string":
            # A non-empty string keeps as-is; anything else reverts to default
            # (None) so a null/garbage settings.json value disables the filter.
            kwargs[spec.field] = value if isinstance(value, str) and value else spec.default
        else:  # choice
            if value not in spec.choices:
                _logger.warning(
                    "settings.json: unsupported %s %r; using %r",
                    spec.dotted, value, spec.default,
                )
                value = spec.default
            kwargs[spec.field] = value
    return AutoSwitchSettings(**kwargs)


def _read_raw(path: Path) -> dict:
    try:
        raw = json.loads(statedb.read_text(path))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        _logger.warning("Could not read %s (%s); using defaults", path, e)
        return {}
    if not isinstance(raw, dict):
        _logger.warning("%s is not a JSON object; using defaults", path)
        return {}
    return raw


def load_settings(backup_root: Path) -> AutoSwitchSettings:
    """Load the autoswitch section; missing/corrupt file or fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        return AutoSwitchSettings()
    kwargs = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        if json_key in section:
            kwargs[field] = section[json_key]
    try:
        settings = AutoSwitchSettings(**kwargs)
    except TypeError:
        settings = AutoSwitchSettings()
    return _clamped(settings)


def load_profile_settings(backup_root: Path) -> ProfileSettings:
    """Load the ``profiles`` section; missing/corrupt file or fields → defaults.

    Deliberately strict about booleans (see ``_STRICT_BOOL_KEYS``): a
    ``"false"`` string in the file must not read as ``True`` and start
    keeping credential material on disk nobody asked to keep.
    """
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("profiles")
    default = ProfileSettings()
    if not isinstance(section, dict):
        return default
    spec = SETTING_SPECS["profiles.persistent"]
    if spec.json_key not in section:
        return default
    return ProfileSettings(
        persistent=_strict_bool(spec, section[spec.json_key])
    )


def load_ui_settings(backup_root: Path) -> UiSettings:
    """Load the ui section; missing/corrupt file or bad fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("ui")
    default = UiSettings()
    if not isinstance(section, dict):
        return default
    theme = section.get("theme", default.theme)
    if theme not in SETTING_SPECS["ui.theme"].choices:
        _logger.warning(
            "settings.json: unsupported ui.theme %r; using %r",
            theme, default.theme,
        )
        theme = default.theme
    view = section.get("view", default.view)
    if view not in SETTING_SPECS["ui.view"].choices:
        _logger.warning(
            "settings.json: unsupported ui.view %r; using %r",
            view, default.view,
        )
        view = default.view
    list_order = section.get("listOrder", default.list_order)
    if list_order not in SETTING_SPECS["ui.listOrder"].choices:
        _logger.warning(
            "settings.json: unsupported ui.listOrder %r; using %r",
            list_order, default.list_order,
        )
        list_order = default.list_order
    return UiSettings(theme=theme, view=view, list_order=list_order)


def load_login_settings(backup_root: Path) -> LoginSettings:
    """Load the ``login`` section; missing/corrupt file or fields → defaults."""
    raw = _read_raw(settings_path(backup_root))
    section = raw.get("login")
    if not isinstance(section, dict):
        return LoginSettings()
    value = section.get("pushTo")
    return LoginSettings(push_to=value if isinstance(value, str) and value.strip() else None)


def parse_hosts(value: str | None) -> tuple[str, ...]:
    """Split ``login.pushTo`` (or ``--to``) into hosts, trimmed and deduped."""
    if not value:
        return ()
    return tuple(dict.fromkeys(h.strip() for h in value.replace(" ", ",").split(",") if h.strip()))


def save_settings(backup_root: Path, settings: AutoSwitchSettings) -> None:
    """Write the autoswitch section, preserving unknown keys and sections."""
    path = settings_path(backup_root)
    raw = _read_raw(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get("autoswitch")
    if not isinstance(section, dict):
        section = {}
    for field, json_key in _AUTOSWITCH_KEYS.items():
        section[json_key] = getattr(settings, field)
    raw["autoswitch"] = section
    atomic_write_json(path, raw)


def setting_spec(dotted_key: str) -> SettingSpec:
    """Look up a spec by dotted key; unknown keys raise with the valid list."""
    spec = SETTING_SPECS.get(dotted_key)
    if spec is None:
        raise ConfigError(
            f"unknown setting '{dotted_key}'\n"
            f"Valid keys: {', '.join(SETTING_SPECS)}"
        )
    return spec


_BOOL_WORDS = {
    "true": True, "1": True, "yes": True,
    "false": False, "0": False, "no": False,
}


def parse_setting_value(spec: SettingSpec, raw_value: str):
    """Strictly parse a CLI-provided string for `aswap config set`.

    Unlike the forgiving clamp on load, out-of-range or mistyped values raise
    ConfigError so the user learns about the problem when setting the value,
    not by silently degraded behavior at `aswap auto` time.
    """
    if spec.kind == "bool":
        # Never bool(str): bool("false") is True.
        parsed = _BOOL_WORDS.get(raw_value.strip().lower())
        if parsed is None:
            raise ConfigError(
                f"{spec.dotted} expects true or false (or 1/0, yes/no), "
                f"got '{raw_value}'"
            )
        return parsed
    if spec.kind == "choice":
        if raw_value not in spec.choices:
            raise ConfigError(
                f"{spec.dotted} must be one of: {', '.join(spec.choices)}"
            )
        return raw_value
    if spec.kind == "string":
        value = raw_value.strip()
        if not value:
            raise ConfigError(
                f"{spec.dotted} expects a non-empty value; use "
                f"'aswap config unset {spec.dotted}' to clear it"
            )
        return value
    try:
        value = int(raw_value) if spec.kind == "int" else float(raw_value)
    except ValueError:
        noun = "an integer" if spec.kind == "int" else "a number"
        raise ConfigError(
            f"{spec.dotted} expects {noun}, got '{raw_value}'"
        ) from None
    if not spec.lo <= value <= spec.hi:
        raise ConfigError(
            f"{spec.dotted} must be between {format_setting_value(spec.lo)} "
            f"and {format_setting_value(spec.hi)}"
        )
    return value


def format_setting_value(value) -> str:
    """Render a settings value the way settings.json writes it."""
    if value is None:
        return "(none)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _read_raw_for_write(path: Path) -> dict:
    """Raw read for the config write path: a corrupt file errors, never {}.

    ``_read_raw``'s degrade-to-defaults is right for reads, but a
    read-modify-write starting from ``{}`` would replace a malformed (and
    maybe hand-recoverable) file with a near-empty one.
    """
    try:
        text = statedb.read_text(path)
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"could not read {path}: {e}") from e
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"{path} is not valid JSON ({e}); fix or delete it before "
            "changing settings"
        ) from e
    if not isinstance(raw, dict):
        raise ConfigError(
            f"{path} is not a JSON object; fix or delete it before "
            "changing settings"
        )
    return raw


def set_setting(backup_root: Path, dotted_key: str, raw_value: str):
    """Validate and persist one key for `aswap config set`; returns the value.

    Writes only the given key (plus schemaVersion) — deliberately not
    ``save_settings``, which writes every known key and would freeze the
    current defaults into the file, pinning users to them if a later version
    changes a default. Unknown keys and sections in the file survive.
    """
    spec = setting_spec(dotted_key)
    value = parse_setting_value(spec, raw_value)
    path = settings_path(backup_root)
    raw = _read_raw_for_write(path)
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    section = raw.get(spec.section)
    if not isinstance(section, dict):
        section = {}
    section[spec.json_key] = value
    raw[spec.section] = section
    atomic_write_json(path, raw)
    return value


def unset_setting(backup_root: Path, dotted_key: str) -> bool:
    """Remove one key from settings.json; False if it wasn't set (no write)."""
    spec = setting_spec(dotted_key)
    path = settings_path(backup_root)
    raw = _read_raw_for_write(path)
    section = raw.get(spec.section)
    if not isinstance(section, dict) or spec.json_key not in section:
        return False
    raw["schemaVersion"] = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    del section[spec.json_key]
    if not section:
        del raw[spec.section]
    atomic_write_json(path, raw)
    return True


def export_settings(backup_root: Path) -> dict:
    """The settings document as stored, for ``aswap config export``.

    Never-written settings export as a bare ``schemaVersion`` stub, which
    imports back as "everything at its default".
    """
    raw = _read_raw_for_write(settings_path(backup_root))
    return raw or {"schemaVersion": SETTINGS_SCHEMA_VERSION}


def _parse_json_setting(spec: SettingSpec, value):
    """Validate one value from an imported document with ``config set``'s parser.

    JSON already carries a type, so it is checked first — a quoted ``"80"``
    or ``"false"`` is the hand-edit mistake this exists to catch, and
    stringifying would wave it through. The checked value then goes through
    ``parse_setting_value`` so bounds and choices cannot drift from ``set``.
    """
    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{spec.dotted} expects true or false, got {json.dumps(value)}")
        return value
    if spec.kind in ("float", "int"):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            noun = "an integer" if spec.kind == "int" else "a number"
            raise ConfigError(f"{spec.dotted} expects {noun}, got {json.dumps(value)}")
        return parse_setting_value(spec, str(value))
    if not isinstance(value, str):
        raise ConfigError(f"{spec.dotted} expects a string, got {json.dumps(value)}")
    return parse_setting_value(spec, value)


def validate_settings_document(raw) -> dict:
    """Strictly check a whole settings document for ``aswap config import``.

    The load path forgives (clamps, falls back to defaults) because a bad
    file must not stop ``aswap auto``; an import is the moment to be told.
    Unknown sections and keys are errors too: a typo'd key would otherwise
    be stored and silently ignored forever.
    """
    if not isinstance(raw, dict):
        raise ConfigError("settings must be a JSON object")
    version = raw.get("schemaVersion", SETTINGS_SCHEMA_VERSION)
    if isinstance(version, bool) or version not in range(1, SETTINGS_SCHEMA_VERSION + 1):
        raise ConfigError(
            f"unsupported schemaVersion {json.dumps(version)} "
            f"(this aswap reads {SETTINGS_SCHEMA_VERSION})"
        )
    sections = list(dict.fromkeys(spec.section for spec in SETTING_SPECS.values()))
    out: dict = {"schemaVersion": version}
    for name, section in raw.items():
        if name == "schemaVersion":
            continue
        if name not in sections:
            raise ConfigError(
                f"unknown settings section '{name}'\n"
                f"Valid sections: {', '.join(sections)}"
            )
        if not isinstance(section, dict):
            raise ConfigError(f"'{name}' must be a JSON object")
        clean = {
            key: _parse_json_setting(setting_spec(f"{name}.{key}"), value)
            for key, value in section.items()
        }
        if clean:
            out[name] = clean
    return out


def import_settings(backup_root: Path, raw) -> dict:
    """Replace the settings document with a validated one; returns what was stored.

    All or nothing: one bad value rejects the whole document before anything
    is written.
    """
    clean = validate_settings_document(raw)
    atomic_write_json(settings_path(backup_root), clean)
    return clean


def settings_fingerprint(backup_root: Path) -> float | None:
    """When the settings document was last written; None when there is none.

    The state database keeps ``updated_at`` strictly increasing per document
    (and a symlinked settings file reports its mtime), so a running engine
    can tell "changed since I last looked" with one indexed lookup instead
    of re-reading and re-parsing the document every tick.
    """
    try:
        return statedb.mtime(settings_path(backup_root))
    except OSError:  # absent (FileNotFoundError) or unreadable
        return None


def reload_autoswitch_settings(
    backup_root: Path, previous: AutoSwitchSettings
) -> tuple[AutoSwitchSettings, list[str]]:
    """Re-read the ``autoswitch`` section for an engine that is already running.

    Returns the new settings and one message per value that was refused.

    Strict where :func:`load_settings` forgives: every stored value goes
    through the validation ``aswap config set``/``import`` use, and a value
    that fails it keeps ``previous``'s value for that key instead of being
    clamped or reset to its default. A running engine therefore never moves
    onto a value nobody chose — a hand edit or a half-applied import can only
    leave it where it was. A key that is absent means its default (that is
    what ``aswap config unset`` asks for). A document that cannot be read or
    parsed at all keeps ``previous`` whole.
    """
    try:
        raw = _read_raw_for_write(settings_path(backup_root))
    except ConfigError as e:
        return previous, [f"{e}; keeping the current settings"]
    section = raw.get("autoswitch", {})
    if not isinstance(section, dict):
        return previous, [
            "settings 'autoswitch' is not a JSON object; keeping the current settings"
        ]
    values: dict = {}
    problems: list[str] = []
    for spec in SETTING_SPECS.values():
        if spec.section != "autoswitch":
            continue
        if spec.json_key not in section or (
            # Older writers stored an unset model as null.
            spec.kind == "string" and section[spec.json_key] is None
        ):
            values[spec.field] = spec.default
            continue
        try:
            values[spec.field] = _parse_json_setting(spec, section[spec.json_key])
        except ConfigError as e:
            kept = getattr(previous, spec.field)
            values[spec.field] = kept
            problems.append(f"{e}; keeping {format_setting_value(kept)}")
    return AutoSwitchSettings(**values), problems


def effective_settings(backup_root: Path) -> list[tuple[SettingSpec, object, bool]]:
    """(spec, effective value, explicitly set?) per key, in registry order.

    "Set" means the key is present in the raw file — an explicit value equal
    to the default still counts — so `aswap config`'s "(default)" marker
    reflects the file, not value equality.
    """
    raw = _read_raw(settings_path(backup_root))
    loaded = {
        "autoswitch": load_settings(backup_root),
        "profiles": load_profile_settings(backup_root),
        "ui": load_ui_settings(backup_root),
        "login": load_login_settings(backup_root),
    }
    rows = []
    for spec in SETTING_SPECS.values():
        section = raw.get(spec.section)
        is_set = isinstance(section, dict) and spec.json_key in section
        rows.append((spec, getattr(loaded[spec.section], spec.field), is_set))
    return rows


def cli_overrides(args) -> dict:
    """The AutoSwitchSettings fields a command line set: {field: value}.

    A running ``aswap auto`` keeps these for its whole life — a flag is an
    explicit choice for that process, so a later ``aswap config set`` of the
    same key must not quietly undo it.
    """
    overrides = {}
    for attr, field in (
        ("threshold", "threshold"),
        ("interval", "interval_seconds"),
        ("cooldown", "cooldown_seconds"),
        ("include_api_key_accounts", "include_api_key_accounts"),
        ("model", "model"),
        ("strategy", "strategy"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            overrides[field] = value
    return overrides


def merged_with_cli(settings: AutoSwitchSettings, args) -> AutoSwitchSettings:
    """Overlay non-None CLI overrides (argparse Namespace) onto settings."""
    overrides = cli_overrides(args)
    if not overrides:
        return settings
    return _clamped(dataclasses.replace(settings, **overrides))


def atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write JSON with the backup dir's 0600/0700 modes.

    Shared by settings.json and the autoswitch state file (and any future
    machine-local state files beside them).

    **Writes THROUGH a symlink, never over it.** A rename swaps a directory
    ENTRY and does not follow links, so renaming onto a symlinked path
    DETACHES the link: the write succeeds, the content is right, and the
    link target silently stops receiving updates — until something restores
    the link (a dotfiles deploy), taking every change written since with
    it. Same shape as #192/#193, which fixed ``session.py``'s own writer;
    this is the shared JSON writer. Three consequences, each deliberate:

    - A DANGLING link still writes where it points; linking a path is a
      request to write there.
    - The temp file is created beside the RESOLVED target, so the rename
      stays on one filesystem and remains atomic (beside the LINK it would
      hit EXDEV whenever the target lives on another mount).
    - The 0700 hardening stays on the directory aswap owns. Applying it to
      the resolved parent would narrow a directory belonging to something
      else, and raise ``PermissionError`` outright when that parent is not
      ours to chmod. The written file still gets 0600, and ``mkstemp``
      creates it 0600 to begin with, so the secret is never exposed.

    A state document under the backup root (``settings.json``, the
    autoswitch state, ...) goes to the state database instead, as the same
    bytes; a symlinked one stays a file and is written through as above.
    """
    if statedb.try_write(path, json.dumps(data, indent=2)):
        return
    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        # `path.parent`, NOT the target's: see the docstring.
        os.chmod(path.parent, 0o700)
    fd, tmp_path = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
        os.close(fd)
        fd = -1
        replace_with_retry(tmp_path, str(target))
        if sys.platform != "win32":
            os.chmod(str(target), 0o600)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
