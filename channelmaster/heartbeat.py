"""Per-agent heartbeat scheduler — periodic synthetic events.

A channels-mode agent is otherwise purely event-driven, sitting idle between
chat messages and task changes. Heartbeats let the role periodically check in
on its own (board sweep for the manager, notification sweep for a developer,
etc.) without needing an external trigger.

Configured per-agent as a list of entries. Two scheduling shapes, mutually
exclusive — pick one per entry:

    heartbeat:
      # Duration-based ("every N, while inside hours window"):
      - cadence: 2h                           # duration: digits + s/m/h/d
        prompt_file: prompts/manager.md       # path relative to config dir
        hours: "08-24"                        # optional, HH-HH local window
        timezone: Europe/Zurich               # optional, IANA, default UTC
        weekdays: [Mon, Tue, Wed, Thu, Fri]   # optional, soft-skip otherwise

      # Anchored daily ("at this wall-clock time, once per day"):
      - at: "09:00"
        prompt_file: prompts/morning.md
        timezone: Europe/Zurich
        weekdays: [Mon, Tue, Wed, Thu, Fri]   # optional

State (last-fired times) is persisted as JSON so restarts don't redo or miss
work. Cadence is measured as ``now - last_fired >= cadence_seconds``, which is
restart-safe and not over-firing. The stored time is the scheduled one
(``cadence_anchor``), not the moment the poll loop noticed it, so entries keep
their schedule and entries with multiple cadences stay in step.

This module is pure semantics + a small state file; orchestration lives in
``channelmaster.main``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile

from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)


class HeartbeatConfigError(Exception):
    """Raised on invalid heartbeat config (cadence, hours, timezone, paths)."""


_CADENCE_PATTERN = re.compile(r'^(\d+)([smhd])$')
_CADENCE_UNIT_SECONDS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
# Hours window: HH-HH only for v0.2. HH:MM-HH:MM can be added later if needed.
_HOURS_PATTERN = re.compile(r'^(\d{1,2})-(\d{1,2})$')
# At-time anchor: HH:MM. Local in the entry's timezone.
_AT_PATTERN = re.compile(r'^(\d{1,2}):(\d{2})$')

# 3-letter day names mirror Python's calendar module + RFC 5545. Capitalised
# only — silent case-normalisation tends to hide config typos.
WEEKDAY_NAMES = {
    'Mon': 0, 'Tue': 1, 'Wed': 2, 'Thu': 3, 'Fri': 4, 'Sat': 5, 'Sun': 6,
}


# ── Pure parsers ────────────────────────────────────────────────────────────


def parse_cadence(s) -> int:
    """Parse '30s', '5m', '2h', '1d' into seconds. Raises on anything else."""
    if not isinstance(s, str):
        raise HeartbeatConfigError(
            f"cadence must be a string, got {type(s).__name__}"
        )
    m = _CADENCE_PATTERN.match(s.strip())
    if not m:
        raise HeartbeatConfigError(
            f"cadence {s!r} must look like '30s', '5m', '2h', or '1d' "
            f"(digits followed by one of s/m/h/d)"
        )
    n, unit = int(m.group(1)), m.group(2)
    if n <= 0:
        raise HeartbeatConfigError(f"cadence {s!r} must be > 0")
    return n * _CADENCE_UNIT_SECONDS[unit]


def parse_hours_window(s) -> Optional[tuple[int, int]]:
    """Parse 'HH-HH' into (start, end). None/empty/absent -> no gating."""
    if s is None:
        return None
    if not isinstance(s, str):
        raise HeartbeatConfigError(
            f"hours must be a string, got {type(s).__name__}"
        )
    s = s.strip()
    if not s:
        return None
    m = _HOURS_PATTERN.match(s)
    if not m:
        raise HeartbeatConfigError(
            f"hours window {s!r} must be 'HH-HH' (e.g. '08-20')"
        )
    start, end = int(m.group(1)), int(m.group(2))
    # End may be 24 — half-open `[start, 24)` is the natural way to say
    # "through end of day". Start stays capped at 23 (24:00 as a start is
    # meaningless; the wrap-around branch uses end=0 for overnight windows).
    if not (0 <= start <= 23) or not (0 <= end <= 24):
        raise HeartbeatConfigError(
            f"hours window {s!r}: start must be 0-23, end must be 0-24 "
            f"(use 24 for 'through end of day')"
        )
    return start, end


def resolve_timezone(name):
    """Return a tzinfo for `name`. None/empty -> UTC (server-local convention)."""
    if not name:
        return timezone.utc
    if not isinstance(name, str):
        raise HeartbeatConfigError(
            f"timezone must be a string IANA name, got {type(name).__name__}"
        )
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise HeartbeatConfigError(f"unknown IANA timezone: {name!r}")


def in_hours_window(now: datetime, tz, window: Optional[tuple[int, int]]) -> bool:
    """True if `now` projected into `tz` is within `window`.

    Window is half-open `[start, end)`. Wrap-around windows like (22, 6) cover
    22:00-23:59 AND 00:00-05:59. A degenerate window where start == end is
    treated as 'always open' so a config typo doesn't silently mute fires.
    """
    if window is None:
        return True
    start, end = window
    if start == end:
        return True
    hour = now.astimezone(tz).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def is_due(last_fired: Optional[datetime], cadence_seconds: int, now: datetime) -> bool:
    """Fire-if-stale: True if never fired, or now - last_fired >= cadence.

    Subsumes the cold-start case (last_fired is None) into the same predicate
    used for steady-state checks.
    """
    if last_fired is None:
        return True
    return (now - last_fired).total_seconds() >= cadence_seconds


def cadence_anchor(last_fired: Optional[datetime], cadence_seconds: int, now: datetime) -> datetime:
    """The scheduled time a due cadence entry fires for, to store as last_fired.

    The latest `last_fired + k * cadence` (k >= 1) at or before `now`: the
    poll loop notices a due entry up to one poll interval late, and storing
    `now` would push every later fire back by that much. After a downtime
    of several cadences this is the most recent missed slot, so the entry
    fires once and continues on its schedule. Never fired: `now` starts it.
    """
    if last_fired is None:
        return now
    elapsed_slots = int((now - last_fired).total_seconds() // cadence_seconds)
    return last_fired + timedelta(seconds=elapsed_slots * cadence_seconds)


# ── At-time anchor + weekday filter ─────────────────────────────────────────


def parse_at_time(s) -> tuple[int, int]:
    """Parse 'HH:MM' (24h, local in the entry's timezone) into (hour, minute).

    The anchored daily form pegs to wall-clock, unlike cadence which drifts
    from the previous fire. Used together with `is_due_at`.
    """
    if not isinstance(s, str):
        raise HeartbeatConfigError(
            f"at must be a string 'HH:MM', got {type(s).__name__}"
        )
    m = _AT_PATTERN.match(s.strip())
    if not m:
        raise HeartbeatConfigError(
            f"at {s!r} must look like 'HH:MM' (e.g. '09:00', '17:30')"
        )
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        raise HeartbeatConfigError(
            f"at {s!r}: hour must be 0-23, minute must be 0-59"
        )
    return hour, minute


def parse_weekdays(value) -> Optional[set]:
    """Parse a list of day names ('Mon'…'Sun') into a set of weekday ints.

    None or empty list → None (no filtering). Used by both schedule shapes.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise HeartbeatConfigError(
            f"weekdays must be a list of day names, got {type(value).__name__}"
        )
    if not value:
        return None
    out = set()
    for item in value:
        if not isinstance(item, str):
            raise HeartbeatConfigError(
                f"weekdays entry {item!r} must be a string day name"
            )
        key = item.strip()
        if key not in WEEKDAY_NAMES:
            raise HeartbeatConfigError(
                f"weekdays entry {key!r}: unknown day "
                f"(use Mon/Tue/Wed/Thu/Fri/Sat/Sun)"
            )
        out.add(WEEKDAY_NAMES[key])
    return out


def in_weekday_set(now: datetime, tz, weekdays: Optional[set]) -> bool:
    """True if `now` projected into `tz` falls on one of `weekdays`.

    None → always True (no filtering). Mirrors `in_hours_window` semantics:
    out-of-set is a soft skip — the dispatcher should not advance state.
    """
    if weekdays is None:
        return True
    return now.astimezone(tz).weekday() in weekdays


def _today_anchor(at_time: tuple[int, int], tz, now: datetime) -> datetime:
    """Return today's at-time as a tz-aware datetime in `tz`."""
    local_now = now.astimezone(tz)
    return local_now.replace(
        hour=at_time[0], minute=at_time[1], second=0, microsecond=0,
    )


def initial_at_anchor(at_time: tuple[int, int], tz, now: datetime) -> datetime:
    """Seed for `last_fired` on first encounter of an at-form entry.

    By design, a cold-start past today's anchor waits for tomorrow (less
    spammy). To make that work without a perpetual wait, the dispatcher seeds
    `last_fired` so the *next* anchor crossing is the next fire:

      - before today's anchor  → seed = yesterday's anchor (today still fires)
      - at/after today's anchor → seed = today's anchor      (tomorrow fires)
    """
    today = _today_anchor(at_time, tz, now)
    if now.astimezone(tz) < today:
        return today - timedelta(days=1)
    return today


def is_due_at(last_fired: Optional[datetime], at_time: tuple[int, int],
              tz, now: datetime) -> bool:
    """Fire-once-per-day predicate for at-form entries.

    True iff `now` has crossed today's anchor in `tz` and the last fire was
    before that anchor. The dispatcher seeds `last_fired` via
    `initial_at_anchor` on first encounter, so callers should never pass
    None here — but we treat None as 'not due' defensively.
    """
    today = _today_anchor(at_time, tz, now)
    if now.astimezone(tz) < today:
        return False
    if last_fired is None:
        return False
    return last_fired.astimezone(tz) < today


# ── Per-entry normalization ─────────────────────────────────────────────────


def normalize_entries(raw, role_name: str = '') -> list[dict]:
    """Return a list-of-dicts shape regardless of how the user wrote it.

    Accepted inputs:
      - None / missing                → []
      - bare cron string (legacy)     → [] (handled by the on_demand cron path)
      - dict (single entry shorthand) → [dict]
      - list of dicts                 → list of dicts

    The legacy cron-string form is intentionally returned as `[]` here so the
    new pipeline ignores it; the old on_demand cron path still picks it up in
    main.py via `agent_config.get('heartbeat')` as a string.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        return []
    if isinstance(raw, dict):
        return [dict(raw)]
    if isinstance(raw, list):
        out = []
        for i, entry in enumerate(raw):
            if not isinstance(entry, dict):
                raise HeartbeatConfigError(
                    f"role {role_name!r} heartbeat[{i}] must be a dict, "
                    f"got {type(entry).__name__}"
                )
            out.append(dict(entry))
        return out
    raise HeartbeatConfigError(
        f"role {role_name!r} heartbeat must be a list of entries "
        f"(or omitted), got {type(raw).__name__}"
    )


def validate_entry(entry: dict, role_name: str = '', idx: int = 0) -> None:
    """Validate one heartbeat entry. Raises HeartbeatConfigError on issues.

    Each entry must specify exactly one of `cadence` (duration) or `at`
    (anchored daily HH:MM). `hours` is cadence-only — the at-form already
    pins a specific time. `weekdays` is optional on either form. Does not
    check prompt_file existence on disk; that's the loader's job.
    """
    if not isinstance(entry, dict):
        raise HeartbeatConfigError(
            f"role {role_name!r} heartbeat[{idx}] must be a dict"
        )
    has_cadence = bool(entry.get('cadence'))
    has_at = bool(entry.get('at'))
    if has_cadence == has_at:
        raise HeartbeatConfigError(
            f"role {role_name!r} heartbeat[{idx}] must specify exactly one of "
            f"'cadence' or 'at'"
        )
    if has_cadence:
        parse_cadence(entry['cadence'])
        parse_hours_window(entry.get('hours'))
    else:
        parse_at_time(entry['at'])
        if entry.get('hours') is not None:
            raise HeartbeatConfigError(
                f"role {role_name!r} heartbeat[{idx}] 'hours' cannot be used "
                f"with 'at' (the time itself is the anchor)"
            )
    prompt_file = entry.get('prompt_file')
    if not prompt_file:
        raise HeartbeatConfigError(
            f"role {role_name!r} heartbeat[{idx}] missing 'prompt_file'"
        )
    if not isinstance(prompt_file, str):
        raise HeartbeatConfigError(
            f"role {role_name!r} heartbeat[{idx}] prompt_file must be a string, "
            f"got {type(prompt_file).__name__}"
        )
    parse_weekdays(entry.get('weekdays'))
    resolve_timezone(entry.get('timezone'))


# ── Prompt-file resolution (re-read each fire) ─────────────────────────────


def load_prompt(prompt_file: str, config_dir: str,
                fallback: Optional[str] = None) -> str:
    """Read the prompt-file contents at fire time.

    Path is resolved relative to the config dir so each config folder stays
    self-contained (matching how role_file and include_files work). When the
    file exists on disk, it's re-read on every fire so prompt iteration is
    trivial on host runs. When it doesn't (typical for container deploys that
    bake the content into the in-memory config at load time), the ``fallback``
    string is returned instead. If neither is available, raise.
    """
    full = os.path.join(config_dir, prompt_file)
    if os.path.exists(full):
        with open(full) as f:
            return f.read()
    if fallback is not None:
        return fallback
    raise HeartbeatConfigError(
        f"prompt_file not found: {full} (relative to config dir {config_dir!r})"
    )


# ── Persisted state ─────────────────────────────────────────────────────────


class HeartbeatState:
    """Persisted last-fired times, keyed by (role, heartbeat_idx).

    The state file lives at the path provided to __init__ (typically inside
    workdir_base so it survives container restarts when the workdir is mounted
    as a volume). On startup, channelmaster computes ``last_fired + cadence``
    as the next due time — so a restart followed by a long-enough downtime
    fires immediately (fire-if-stale), a restart followed by a short downtime
    waits out the remainder of the cadence.

    File format is JSON: ``{role: {str(idx): iso_ts}}``. Atomic via
    tempfile + rename to survive crashes mid-write.
    """

    def __init__(self, path: str):
        self.path = path
        self._data: dict[str, dict[str, str]] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            # Corrupt state file is non-fatal — start fresh and log loudly.
            # Operators can investigate; channelmaster shouldn't crash-loop
            # because of one bad write that didn't get atomic-renamed.
            logger.error(
                f"heartbeat state file {self.path} unreadable ({e}); "
                f"starting with empty state"
            )
            return
        if not isinstance(data, dict):
            logger.error(
                f"heartbeat state file {self.path} has wrong top-level shape; "
                f"starting fresh"
            )
            return
        self._data = data

    def get_last_fired(self, role: str, idx: int) -> Optional[datetime]:
        per_role = self._data.get(role, {})
        iso = per_role.get(str(idx))
        if not iso:
            return None
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            logger.warning(
                f"heartbeat state: ignoring unparseable timestamp "
                f"{iso!r} for {role}[{idx}]"
            )
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def set_last_fired(self, role: str, idx: int, now: datetime) -> None:
        per_role = self._data.setdefault(role, {})
        per_role[str(idx)] = now.astimezone(timezone.utc).isoformat()
        self._save()

    def _save(self) -> None:
        parent = os.path.dirname(self.path) or '.'
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix='.heartbeat-', suffix='.json')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(self._data, f, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
