"""Tests for the per-agent heartbeat scheduler.

Covers the pure helpers (cadence, hours window, timezone, fire-if-stale),
config normalization for list/dict/legacy-string forms, persisted state with
atomic-write semantics, and prompt-file resolution.
"""

import json
import os

from datetime import datetime, timedelta, timezone

import pytest

from channelmaster.heartbeat import (
    HeartbeatConfigError,
    HeartbeatState,
    cadence_anchor,
    in_hours_window,
    in_weekday_set,
    initial_at_anchor,
    is_due,
    is_due_at,
    load_prompt,
    normalize_entries,
    parse_at_time,
    parse_cadence,
    parse_hours_window,
    parse_weekdays,
    resolve_timezone,
    validate_entry,
)


# ── parse_cadence ──────────────────────────────────────────────────────────


@pytest.mark.parametrize('s, expected', [
    ('30s', 30),
    ('1m', 60),
    ('5m', 300),
    ('2h', 7200),
    ('24h', 86400),
    ('1d', 86400),
    ('7d', 7 * 86400),
])
def test_parse_cadence_accepts_valid_units(s, expected):
    assert parse_cadence(s) == expected


@pytest.mark.parametrize('s', ['', '30', '30x', 'h2', '2hh', '2 h', '-1h'])
def test_parse_cadence_rejects_invalid(s):
    with pytest.raises(HeartbeatConfigError):
        parse_cadence(s)


def test_parse_cadence_rejects_zero():
    # Zero would mean fire-every-tick which is a footgun.
    with pytest.raises(HeartbeatConfigError, match='> 0'):
        parse_cadence('0h')


def test_parse_cadence_rejects_non_string():
    with pytest.raises(HeartbeatConfigError, match='string'):
        parse_cadence(30)


# ── parse_hours_window ─────────────────────────────────────────────────────


def test_parse_hours_window_none_returns_none():
    assert parse_hours_window(None) is None


def test_parse_hours_window_empty_returns_none():
    assert parse_hours_window('') is None
    assert parse_hours_window('   ') is None


@pytest.mark.parametrize('s, expected', [
    ('08-20', (8, 20)),
    ('0-23', (0, 23)),
    ('22-6', (22, 6)),
    ('00-12', (0, 12)),
    # End=24 means "through end of day" — natural shape for "08:00 until midnight".
    ('08-24', (8, 24)),
])
def test_parse_hours_window_accepts_valid(s, expected):
    assert parse_hours_window(s) == expected


def test_in_hours_window_end_24_includes_23_oclock():
    # The whole reason we relaxed the bound: "08-24" must cover the 23:00 hour
    # that "08-23" silently dropped.
    late = datetime(2026, 5, 23, 23, 45, tzinfo=timezone.utc)
    assert in_hours_window(late, timezone.utc, (8, 24)) is True


@pytest.mark.parametrize('s', ['8', '8-', '-20', '08:00-20:00', '24-08', '8-25', 'a-b'])
def test_parse_hours_window_rejects_invalid(s):
    with pytest.raises(HeartbeatConfigError):
        parse_hours_window(s)


# ── resolve_timezone ───────────────────────────────────────────────────────


def test_resolve_timezone_default_is_utc():
    tz = resolve_timezone(None)
    assert tz.utcoffset(datetime(2026, 1, 1)) == timedelta(0)


def test_resolve_timezone_accepts_iana():
    tz = resolve_timezone('Europe/Zurich')
    # 2026-01-01 12:00 UTC → 13:00 CET (UTC+1).
    sample = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert sample.astimezone(tz).hour == 13


def test_resolve_timezone_rejects_unknown():
    with pytest.raises(HeartbeatConfigError, match='IANA'):
        resolve_timezone('Mars/Olympus')


# ── in_hours_window ────────────────────────────────────────────────────────


def test_in_hours_window_none_always_true():
    now = datetime(2026, 5, 23, 3, 0, tzinfo=timezone.utc)
    assert in_hours_window(now, timezone.utc, None) is True


def test_in_hours_window_simple_case_inside():
    now = datetime(2026, 5, 23, 10, 0, tzinfo=timezone.utc)
    assert in_hours_window(now, timezone.utc, (8, 20)) is True


def test_in_hours_window_simple_case_before():
    now = datetime(2026, 5, 23, 7, 59, tzinfo=timezone.utc)
    assert in_hours_window(now, timezone.utc, (8, 20)) is False


def test_in_hours_window_simple_case_at_end_is_excluded():
    # Half-open: [start, end). 20:00 itself is outside.
    now = datetime(2026, 5, 23, 20, 0, tzinfo=timezone.utc)
    assert in_hours_window(now, timezone.utc, (8, 20)) is False


def test_in_hours_window_wrap_around_overnight_inside():
    # Window 22-06 covers 22:00-23:59 AND 00:00-05:59.
    early = datetime(2026, 5, 23, 23, 30, tzinfo=timezone.utc)
    middle = datetime(2026, 5, 24, 2, 0, tzinfo=timezone.utc)
    assert in_hours_window(early, timezone.utc, (22, 6)) is True
    assert in_hours_window(middle, timezone.utc, (22, 6)) is True


def test_in_hours_window_wrap_around_overnight_outside():
    midday = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert in_hours_window(midday, timezone.utc, (22, 6)) is False


def test_in_hours_window_degenerate_treated_as_always_open():
    # start == end is degenerate; treat as 'always' so a config typo doesn't
    # silently mute fires forever.
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert in_hours_window(now, timezone.utc, (10, 10)) is True


def test_in_hours_window_respects_timezone():
    # 06:00 UTC = 08:00 in Europe/Zurich (CEST, UTC+2 in May).
    now = datetime(2026, 5, 23, 6, 0, tzinfo=timezone.utc)
    zurich = resolve_timezone('Europe/Zurich')
    # In Zurich it's 08:00 — exactly the window start, so we're inside.
    assert in_hours_window(now, zurich, (8, 20)) is True
    # 06:00 UTC stays inside in Zurich window (08:00 local).
    # 05:59 UTC = 07:59 Zurich — outside the 08-20 window.
    just_before = datetime(2026, 5, 23, 5, 59, tzinfo=timezone.utc)
    assert in_hours_window(just_before, zurich, (8, 20)) is False


# ── is_due ─────────────────────────────────────────────────────────────────


def test_is_due_cold_start_fires():
    # Never fired before — fire-if-stale subsumes cold start.
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert is_due(None, cadence_seconds=3600, now=now) is True


def test_is_due_within_cadence_does_not_fire():
    last = datetime(2026, 5, 23, 11, 0, tzinfo=timezone.utc)
    now = datetime(2026, 5, 23, 11, 30, tzinfo=timezone.utc)
    assert is_due(last, cadence_seconds=3600, now=now) is False


def test_is_due_after_cadence_fires():
    last = datetime(2026, 5, 23, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert is_due(last, cadence_seconds=3600, now=now) is True


# ── cadence_anchor ─────────────────────────────────────────────────────────

_HOUR = 3600


def test_cadence_anchor_cold_start_is_now():
    now = datetime(2026, 5, 23, 12, 0, 7, tzinfo=timezone.utc)
    assert cadence_anchor(None, _HOUR, now) == now


def test_cadence_anchor_ignores_the_poll_delay():
    last = datetime(2026, 5, 23, 11, 0, tzinfo=timezone.utc)
    noticed = datetime(2026, 5, 23, 12, 0, 9, tzinfo=timezone.utc)
    assert cadence_anchor(last, _HOUR, noticed) == datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)


def test_cadence_anchor_after_downtime_is_the_latest_missed_slot():
    """Several missed slots: one fire, for the latest one, so the entry is
    not due again until the next slot."""
    last = datetime(2026, 5, 23, 8, 0, tzinfo=timezone.utc)
    now = datetime(2026, 5, 23, 12, 40, tzinfo=timezone.utc)
    anchor = cadence_anchor(last, _HOUR, now)
    assert anchor == datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert is_due(anchor, _HOUR, now) is False
    assert is_due(anchor, _HOUR, datetime(2026, 5, 23, 13, 0, tzinfo=timezone.utc)) is True


def test_is_due_exactly_at_cadence_fires():
    last = datetime(2026, 5, 23, 11, 0, tzinfo=timezone.utc)
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)  # exactly +1h
    assert is_due(last, cadence_seconds=3600, now=now) is True


# ── normalize_entries / validate_entry ────────────────────────────────────


def test_normalize_entries_none_yields_empty():
    assert normalize_entries(None) == []


def test_normalize_entries_string_yields_empty():
    # Legacy bare-cron form is ignored by the new pipeline; main.py's
    # on_demand branch still picks it up as a string.
    assert normalize_entries('*/30 * * * *') == []


def test_normalize_entries_dict_yields_single_entry_list():
    entry = {'cadence': '2h', 'prompt_file': 'p.md'}
    result = normalize_entries(entry)
    assert result == [entry]


def test_normalize_entries_list_passes_through():
    entries = [{'cadence': '2h', 'prompt_file': 'a.md'},
               {'cadence': '1d', 'prompt_file': 'b.md'}]
    assert normalize_entries(entries) == entries


def test_normalize_entries_rejects_non_dict_list_member():
    with pytest.raises(HeartbeatConfigError, match='must be a dict'):
        normalize_entries(['not-a-dict'], role_name='dev')


def test_normalize_entries_rejects_wrong_top_level():
    with pytest.raises(HeartbeatConfigError, match='list of entries'):
        normalize_entries(42, role_name='dev')


def test_validate_entry_missing_cadence_raises():
    with pytest.raises(HeartbeatConfigError, match='cadence'):
        validate_entry({'prompt_file': 'p.md'}, role_name='dev')


def test_validate_entry_missing_prompt_file_raises():
    with pytest.raises(HeartbeatConfigError, match='prompt_file'):
        validate_entry({'cadence': '2h'}, role_name='dev')


def test_validate_entry_accepts_optional_fields():
    # hours/timezone are optional; absent is fine.
    validate_entry({'cadence': '2h', 'prompt_file': 'p.md'}, role_name='dev')
    validate_entry({'cadence': '2h', 'prompt_file': 'p.md', 'hours': '08-20',
                    'timezone': 'Europe/Zurich'}, role_name='dev')


def test_validate_entry_rejects_bad_cadence():
    with pytest.raises(HeartbeatConfigError, match='cadence'):
        validate_entry({'cadence': '2 hours', 'prompt_file': 'p.md'}, role_name='dev')


def test_validate_entry_rejects_bad_hours():
    with pytest.raises(HeartbeatConfigError, match='hours'):
        validate_entry({'cadence': '2h', 'prompt_file': 'p.md',
                        'hours': '8:00-20:00'}, role_name='dev')


def test_validate_entry_rejects_unknown_timezone():
    with pytest.raises(HeartbeatConfigError, match='IANA'):
        validate_entry({'cadence': '2h', 'prompt_file': 'p.md',
                        'timezone': 'Atlantis/Capital'}, role_name='dev')


# ── HeartbeatState ─────────────────────────────────────────────────────────


def test_state_empty_returns_none_for_unknown(tmp_path):
    state = HeartbeatState(str(tmp_path / 'state.json'))
    assert state.get_last_fired('manager', 0) is None


def test_state_roundtrip(tmp_path):
    state = HeartbeatState(str(tmp_path / 'state.json'))
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    state.set_last_fired('manager', 0, now)
    assert state.get_last_fired('manager', 0) == now


def test_state_persists_across_instances(tmp_path):
    path = str(tmp_path / 'state.json')
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    a = HeartbeatState(path)
    a.set_last_fired('manager', 0, now)

    b = HeartbeatState(path)
    assert b.get_last_fired('manager', 0) == now


def test_state_supports_multiple_roles_and_indices(tmp_path):
    path = str(tmp_path / 'state.json')
    state = HeartbeatState(path)
    t1 = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 5, 23, 13, 0, tzinfo=timezone.utc)
    state.set_last_fired('manager', 0, t1)
    state.set_last_fired('manager', 1, t2)
    state.set_last_fired('developer', 0, t2)

    reloaded = HeartbeatState(path)
    assert reloaded.get_last_fired('manager', 0) == t1
    assert reloaded.get_last_fired('manager', 1) == t2
    assert reloaded.get_last_fired('developer', 0) == t2


def test_state_corrupt_file_starts_fresh(tmp_path, caplog):
    path = tmp_path / 'state.json'
    path.write_text('this is not json {{{')
    import logging
    with caplog.at_level(logging.ERROR, logger='channelmaster.heartbeat'):
        state = HeartbeatState(str(path))
    assert state.get_last_fired('any', 0) is None
    assert any('unreadable' in r.message for r in caplog.records)


def test_state_wrong_top_level_shape_starts_fresh(tmp_path, caplog):
    path = tmp_path / 'state.json'
    path.write_text('[1, 2, 3]')
    import logging
    with caplog.at_level(logging.ERROR, logger='channelmaster.heartbeat'):
        state = HeartbeatState(str(path))
    assert state.get_last_fired('any', 0) is None
    assert any('top-level' in r.message for r in caplog.records)


def test_state_save_creates_parent_dir(tmp_path):
    # State file lives inside workdir_base which may not exist on a fresh
    # deploy; the state save path should mkdir its parent.
    nested = tmp_path / 'nested' / 'deeper'
    state = HeartbeatState(str(nested / 'state.json'))
    state.set_last_fired('manager', 0, datetime(2026, 5, 23, tzinfo=timezone.utc))
    assert (nested / 'state.json').exists()


def test_state_save_is_atomic(tmp_path):
    # Verify the temp file is renamed-not-copied: after a save, no leftover
    # .heartbeat-* tempfile remains in the directory.
    state = HeartbeatState(str(tmp_path / 'state.json'))
    state.set_last_fired('manager', 0, datetime(2026, 5, 23, tzinfo=timezone.utc))
    leftovers = [p for p in os.listdir(str(tmp_path)) if p.startswith('.heartbeat-')]
    assert leftovers == []


def test_state_handles_naive_iso_as_utc(tmp_path):
    # If an older snapshot wrote a naive isoformat (no tz suffix), treat it
    # as UTC so we don't blow up on first read after an upgrade.
    path = tmp_path / 'state.json'
    path.write_text(json.dumps({'manager': {'0': '2026-05-23T12:00:00'}}))
    state = HeartbeatState(str(path))
    last = state.get_last_fired('manager', 0)
    assert last is not None
    assert last.tzinfo is not None
    assert last == datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)


def test_state_ignores_unparseable_timestamp(tmp_path, caplog):
    path = tmp_path / 'state.json'
    path.write_text(json.dumps({'manager': {'0': 'not-a-timestamp'}}))
    state = HeartbeatState(str(path))
    import logging
    with caplog.at_level(logging.WARNING, logger='channelmaster.heartbeat'):
        assert state.get_last_fired('manager', 0) is None
    assert any('unparseable' in r.message for r in caplog.records)


# ── load_prompt ────────────────────────────────────────────────────────────


def test_load_prompt_reads_file(tmp_path):
    (tmp_path / 'prompts').mkdir()
    (tmp_path / 'prompts' / 'manager.md').write_text('Survey the board.')
    assert load_prompt('prompts/manager.md', str(tmp_path)) == 'Survey the board.'


def test_load_prompt_missing_raises(tmp_path):
    with pytest.raises(HeartbeatConfigError, match='not found'):
        load_prompt('nope.md', str(tmp_path))


def test_load_prompt_re_reads_on_each_call(tmp_path):
    # Re-read each fire: editing the file shouldn't require
    # a channelmaster restart.
    pf = tmp_path / 'p.md'
    pf.write_text('first')
    assert load_prompt('p.md', str(tmp_path)) == 'first'
    pf.write_text('second')
    assert load_prompt('p.md', str(tmp_path)) == 'second'


def test_load_prompt_uses_fallback_when_file_missing(tmp_path):
    # Container deploys mount only channelmaster.yaml; prompt content is baked
    # into the in-memory config at load time and passed as fallback at fire.
    assert load_prompt('nope.md', str(tmp_path), fallback='baked') == 'baked'


def test_load_prompt_prefers_disk_over_fallback(tmp_path):
    # When the file is present, the disk content wins so host-side prompt
    # edits take effect on the next fire without a channelmaster restart.
    (tmp_path / 'p.md').write_text('from-disk')
    got = load_prompt('p.md', str(tmp_path), fallback='from-fallback')
    assert got == 'from-disk'


def test_load_prompt_missing_without_fallback_raises(tmp_path):
    with pytest.raises(HeartbeatConfigError, match='not found'):
        load_prompt('nope.md', str(tmp_path))


# ── parse_at_time ──────────────────────────────────────────────────────────


@pytest.mark.parametrize('s, expected', [
    ('09:00', (9, 0)),
    ('17:30', (17, 30)),
    ('0:00', (0, 0)),
    ('23:59', (23, 59)),
])
def test_parse_at_time_accepts_valid(s, expected):
    assert parse_at_time(s) == expected


@pytest.mark.parametrize('s', ['', '9', '09:0', '9-00', '24:00', '12:60', 'noon'])
def test_parse_at_time_rejects_invalid(s):
    with pytest.raises(HeartbeatConfigError):
        parse_at_time(s)


def test_parse_at_time_rejects_non_string():
    with pytest.raises(HeartbeatConfigError, match='string'):
        parse_at_time(900)


# ── parse_weekdays / in_weekday_set ────────────────────────────────────────


def test_parse_weekdays_none_returns_none():
    assert parse_weekdays(None) is None


def test_parse_weekdays_empty_list_returns_none():
    # Empty list collapses to "no filter" — matches the None-means-off convention.
    assert parse_weekdays([]) is None


def test_parse_weekdays_accepts_day_names():
    assert parse_weekdays(['Mon', 'Wed', 'Fri']) == {0, 2, 4}


def test_parse_weekdays_rejects_unknown_name():
    with pytest.raises(HeartbeatConfigError, match='unknown day'):
        parse_weekdays(['Funday'])


def test_parse_weekdays_rejects_non_list():
    with pytest.raises(HeartbeatConfigError, match='list'):
        parse_weekdays('Mon')


def test_parse_weekdays_rejects_non_string_member():
    with pytest.raises(HeartbeatConfigError, match='string'):
        parse_weekdays([0, 1])


def test_in_weekday_set_none_always_true():
    # 2026-05-23 is a Saturday.
    sat = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    assert in_weekday_set(sat, timezone.utc, None) is True


def test_in_weekday_set_match_and_no_match():
    sat = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)   # Saturday
    mon = datetime(2026, 5, 25, 12, 0, tzinfo=timezone.utc)   # Monday
    weekdays = {0, 1, 2, 3, 4}                                # Mon-Fri
    assert in_weekday_set(sat, timezone.utc, weekdays) is False
    assert in_weekday_set(mon, timezone.utc, weekdays) is True


def test_in_weekday_set_respects_timezone():
    # 22:00 UTC Sun = 00:00 Mon in Zurich (CEST, UTC+2 in May).
    # In Zurich it's a Monday → match should pass for {Mon}.
    zurich = resolve_timezone('Europe/Zurich')
    sun_evening_utc = datetime(2026, 5, 24, 22, 0, tzinfo=timezone.utc)
    assert in_weekday_set(sun_evening_utc, zurich, {0}) is True


# ── is_due_at + initial_at_anchor ──────────────────────────────────────────


def _utc(y, mo, d, h=0, m=0, s=0):
    return datetime(y, mo, d, h, m, s, tzinfo=timezone.utc)


def test_initial_at_anchor_before_today_picks_yesterday():
    # Deployed at 07:00 with at: "09:00" — seed = yesterday's anchor so
    # today's 09:00 crossing fires naturally.
    at_time = (9, 0)
    now = _utc(2026, 5, 23, 7, 0)
    seed = initial_at_anchor(at_time, timezone.utc, now)
    assert seed == _utc(2026, 5, 22, 9, 0)


def test_initial_at_anchor_after_today_picks_today():
    # Deployed at 14:00 with at: "09:00" — seed = today's anchor so today
    # is skipped and tomorrow's 09:00 fires.
    at_time = (9, 0)
    now = _utc(2026, 5, 23, 14, 0)
    seed = initial_at_anchor(at_time, timezone.utc, now)
    assert seed == _utc(2026, 5, 23, 9, 0)


def test_is_due_at_before_today_anchor_not_due():
    at_time = (9, 0)
    seed = _utc(2026, 5, 22, 9, 0)
    now = _utc(2026, 5, 23, 8, 59)
    assert is_due_at(seed, at_time, timezone.utc, now) is False


def test_is_due_at_at_today_anchor_fires():
    at_time = (9, 0)
    seed = _utc(2026, 5, 22, 9, 0)
    now = _utc(2026, 5, 23, 9, 0)
    assert is_due_at(seed, at_time, timezone.utc, now) is True


def test_is_due_at_after_firing_today_not_due():
    # Fired earlier today at 09:00; later check at 14:00 should not refire.
    at_time = (9, 0)
    last = _utc(2026, 5, 23, 9, 0, 5)   # actual fire timestamp ~09:00
    now = _utc(2026, 5, 23, 14, 0)
    assert is_due_at(last, at_time, timezone.utc, now) is False


def test_is_due_at_next_day_fires_again():
    at_time = (9, 0)
    last = _utc(2026, 5, 23, 9, 0, 5)
    now = _utc(2026, 5, 24, 9, 0)
    assert is_due_at(last, at_time, timezone.utc, now) is True


def test_is_due_at_none_last_fired_is_not_due():
    # Defensive — dispatcher seeds via initial_at_anchor so None shouldn't reach
    # the predicate. If it does, treat as 'wait' (not 'catch up').
    at_time = (9, 0)
    now = _utc(2026, 5, 23, 14, 0)
    assert is_due_at(None, at_time, timezone.utc, now) is False


def test_is_due_at_respects_timezone():
    # 06:30 UTC = 08:30 Zurich (CEST). at: "09:00" Zurich means we're still
    # before today's anchor — not due even though seed was yesterday's anchor.
    zurich = resolve_timezone('Europe/Zurich')
    at_time = (9, 0)
    seed = datetime(2026, 5, 22, 9, 0, tzinfo=zurich)
    now = _utc(2026, 5, 23, 6, 30)   # 08:30 Zurich
    assert is_due_at(seed, at_time, zurich, now) is False
    # 07:30 UTC = 09:30 Zurich — past anchor, due.
    later = _utc(2026, 5, 23, 7, 30)
    assert is_due_at(seed, at_time, zurich, later) is True


# ── validate_entry — at-form and weekdays ──────────────────────────────────


def test_validate_entry_at_form_accepts_minimum_fields():
    validate_entry({'at': '09:00', 'prompt_file': 'm.md'}, role_name='mgr')


def test_validate_entry_at_form_with_weekdays_and_tz():
    validate_entry({'at': '09:00', 'prompt_file': 'm.md',
                    'timezone': 'Europe/Zurich',
                    'weekdays': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri']},
                   role_name='mgr')


def test_validate_entry_rejects_both_cadence_and_at():
    with pytest.raises(HeartbeatConfigError, match="exactly one"):
        validate_entry({'cadence': '2h', 'at': '09:00', 'prompt_file': 'p.md'},
                       role_name='mgr')


def test_validate_entry_rejects_neither_cadence_nor_at():
    with pytest.raises(HeartbeatConfigError, match="exactly one"):
        validate_entry({'prompt_file': 'p.md'}, role_name='mgr')


def test_validate_entry_rejects_at_with_hours():
    # `hours` is a gate on cadence; with `at` the time itself is the anchor.
    with pytest.raises(HeartbeatConfigError, match="hours"):
        validate_entry({'at': '09:00', 'prompt_file': 'm.md', 'hours': '08-20'},
                       role_name='mgr')


def test_validate_entry_rejects_bad_at_time():
    with pytest.raises(HeartbeatConfigError, match='at'):
        validate_entry({'at': '9 AM', 'prompt_file': 'm.md'}, role_name='mgr')


def test_validate_entry_rejects_unknown_weekday():
    with pytest.raises(HeartbeatConfigError, match='unknown day'):
        validate_entry({'cadence': '2h', 'prompt_file': 'p.md',
                        'weekdays': ['Funday']}, role_name='dev')
