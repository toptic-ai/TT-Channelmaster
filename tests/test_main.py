"""Tests for main-loop helpers.

heartbeat_due must fire even if the main loop skipped a minute (e.g., GC
pause, container stall), so cron-scheduled sweeps are not silently dropped.
"""

from datetime import datetime, timedelta, timezone

from channelmaster.main import _heartbeat_due


def test_heartbeat_fires_at_scheduled_minute():
    # Every 30 minutes.
    cron = '*/30 * * * *'
    # Last fired at 10:00 UTC, now 10:30 UTC — should fire.
    last = datetime(2026, 4, 11, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 4, 11, 10, 30, tzinfo=timezone.utc)
    assert _heartbeat_due(cron, last, now) is True


def test_heartbeat_does_not_fire_before_schedule():
    cron = '*/30 * * * *'
    last = datetime(2026, 4, 11, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 4, 11, 10, 15, tzinfo=timezone.utc)
    assert _heartbeat_due(cron, last, now) is False


def test_heartbeat_catches_up_after_skipped_minute():
    # Main loop stalled and we're running 5 minutes late.
    cron = '*/30 * * * *'
    last = datetime(2026, 4, 11, 10, 0, tzinfo=timezone.utc)
    now = datetime(2026, 4, 11, 10, 35, tzinfo=timezone.utc)  # 5 min past 10:30
    assert _heartbeat_due(cron, last, now) is True


def test_heartbeat_first_run_waits_for_next_slot():
    # On startup with no last fire, we wait for the next scheduled time.
    cron = '*/30 * * * *'
    now = datetime(2026, 4, 11, 10, 15, tzinfo=timezone.utc)
    # No prior fire — behavior: wait until the next scheduled slot (10:30).
    assert _heartbeat_due(cron, None, now) is False


def test_heartbeat_first_run_fires_if_at_scheduled_slot():
    cron = '*/30 * * * *'
    # First run right at a scheduled minute should fire.
    now = datetime(2026, 4, 11, 10, 30, tzinfo=timezone.utc)
    # Simulate "last fire" as 30 min ago so get_next lands at 10:30.
    last = now - timedelta(minutes=30)
    assert _heartbeat_due(cron, last, now) is True


def test_heartbeat_invalid_cron_returns_false(caplog):
    assert _heartbeat_due('not a cron', None, datetime.now(timezone.utc)) is False


def test_restart_at_due_fires_at_scheduled_minute():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    now = datetime(2026, 4, 11, 3, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 10, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due('03:00', last, now) is True


def test_restart_at_due_does_not_fire_before_scheduled_minute():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    now = datetime(2026, 4, 11, 2, 59, tzinfo=timezone.utc)
    last = datetime(2026, 4, 10, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due('03:00', last, now) is False


def test_restart_at_due_does_not_fire_twice_same_day():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    now = datetime(2026, 4, 11, 3, 30, tzinfo=timezone.utc)
    last = datetime(2026, 4, 11, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due('03:00', last, now) is False


def test_restart_at_due_ignores_none():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    now = datetime(2026, 4, 11, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due(None, None, now) is False


def test_restart_at_due_does_not_fire_retroactively_when_seeded_at_boot():
    # main() seeds last_restart with boot time so a target that already
    # passed earlier today is treated as satisfied for the current day.
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    boot = datetime(2026, 4, 20, 18, 17, tzinfo=timezone.utc)
    assert _restart_at_due('03:00', boot, boot) is False
    # Next day at 03:00 the schedule fires normally.
    tomorrow = datetime(2026, 4, 21, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due('03:00', boot, tomorrow) is True


def test_restart_at_weekday_fires_on_matching_day():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    # 2026-04-13 is a Monday (weekday=0)
    now = datetime(2026, 4, 13, 4, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 6, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('Mon 04:00', last, now) is True


def test_restart_at_weekday_skips_wrong_day():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    # 2026-04-14 is a Tuesday
    now = datetime(2026, 4, 14, 4, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 6, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('Mon 04:00', last, now) is False


def test_restart_at_multiple_weekdays():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    # 2026-04-16 is a Thursday
    now = datetime(2026, 4, 16, 4, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 13, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('Mon,Thu 04:00', last, now) is True
    # Wednesday should not match
    now_wed = datetime(2026, 4, 15, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('Mon,Thu 04:00', last, now_wed) is False


def test_restart_at_monthly():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    # 1st of the month
    now = datetime(2026, 5, 1, 4, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 1, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('1st 04:00', last, now) is True
    # 2nd of the month — should not fire
    now_2nd = datetime(2026, 5, 2, 4, 0, tzinfo=timezone.utc)
    assert _restart_at_due('1st 04:00', last, now_2nd) is False


def test_restart_at_monthly_15th():
    from channelmaster.main import _restart_at_due
    from datetime import datetime, timezone
    now = datetime(2026, 5, 15, 3, 0, tzinfo=timezone.utc)
    last = datetime(2026, 4, 15, 3, 0, tzinfo=timezone.utc)
    assert _restart_at_due('15th 03:00', last, now) is True


# ── list-form heartbeat dispatch ───────────────────────────────────────────


import pytest

from channelmaster.event_queue import EventQueue
from channelmaster.heartbeat import HeartbeatState
from channelmaster.main import (
    _dispatch_list_heartbeats,
    _make_heartbeat_classification,
)


@pytest.fixture
def hb_setup(tmp_path):
    """Config dir + state file + a couple of prompt files."""
    (tmp_path / 'prompts').mkdir()
    (tmp_path / 'prompts' / 'a.md').write_text('Survey board.')
    (tmp_path / 'prompts' / 'b.md').write_text('Weekly retro.')
    state = HeartbeatState(str(tmp_path / 'state.json'))
    agent_config = {'_config_dir': str(tmp_path)}
    return tmp_path, agent_config, state


def test_make_heartbeat_classification_has_origin_and_no_chat_id():
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    c = _make_heartbeat_classification('manager', 0, 'Survey board.', now)
    assert c.event_type == 'heartbeat'
    assert c.origin == 'heartbeat'
    assert c.chat_id == ''
    assert c.body == 'Survey board.'
    # message_id is unique-per-fire for traceability.
    assert c.message_id.startswith('heartbeat-manager-0-')


def test_dispatch_channels_pushes_to_queue(hb_setup):
    tmp_path, agent_config, state = hb_setup
    queue = EventQueue('manager')
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md'}]
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)

    _dispatch_list_heartbeats(
        role='manager', agent_config=agent_config, entries=entries,
        state=state, queue=queue, mode='channels', now=now,
    )

    assert queue.size == 1
    pushed = queue.take_snapshot().events[0]
    assert pushed.event_type == 'heartbeat'
    assert pushed.body == 'Survey board.'
    assert state.get_last_fired('manager', 0) == now


def test_dispatch_channels_coalesces_when_pending(hb_setup):
    # If a heartbeat is already in the queue, don't stack another. State
    # advances anyway so cadence keeps moving — otherwise a wedged agent
    # accumulates fires forever once its queue clears.
    tmp_path, agent_config, state = hb_setup
    queue = EventQueue('manager')
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md'}]
    now1 = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    now2 = datetime(2026, 5, 23, 14, 0, tzinfo=timezone.utc)

    _dispatch_list_heartbeats('manager', agent_config, entries,
                              state, queue, 'channels', now1)
    assert queue.size == 1
    _dispatch_list_heartbeats('manager', agent_config, entries,
                              state, queue, 'channels', now2)
    # Queue still only contains one (coalesced) but state advanced to now2.
    assert queue.size == 1
    assert state.get_last_fired('manager', 0) == now2


def _run_ticks(agent_config, entries, state, queue, start, duration, poll):
    """Drive the dispatcher like the main loop: one call per poll tick.

    Each delivered heartbeat is taken off the queue right away (the agent
    consumed it); returns the (tick, entry index) of every delivery. The
    last tick is the first one at or after start + duration.
    """
    delivered = []
    tick = start
    while tick < start + duration + poll:
        _dispatch_list_heartbeats('manager', agent_config, entries,
                                  state, queue, 'channels', tick)
        if queue.size:
            snapshot = queue.take_snapshot()
            for event in snapshot.events:
                idx = int(event.message_id.split('-')[2])
                delivered.append((tick, idx))
            queue.drain(snapshot)
        tick += poll
    return delivered


def test_dispatch_cadence_does_not_drift_by_the_poll_delay(hb_setup):
    """The main loop polls every few seconds; a fire noticed late must not
    push the following ones back, or a 15m entry ends up minutes off."""
    tmp_path, agent_config, state = hb_setup
    entries = [{'cadence': '15m', 'prompt_file': 'prompts/a.md'}]
    start = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    poll = timedelta(seconds=7)  # deliberately not a divisor of 15 minutes

    delivered = _run_ticks(agent_config, entries, state, EventQueue('manager'),
                           start, timedelta(hours=8), poll)

    slot = timedelta(minutes=15)
    assert len(delivered) == 8 * 4 + 1
    for n, (tick, _idx) in enumerate(delivered):
        assert timedelta(0) <= tick - (start + n * slot) < poll


def test_dispatch_hourly_and_quarter_hourly_entries_keep_coinciding(hb_setup):
    """Started together, a 1h and a 15m entry are due together every hour;
    the first listed is delivered and absorbs the other."""
    tmp_path, agent_config, state = hb_setup
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md'},
               {'cadence': '15m', 'prompt_file': 'prompts/b.md'}]
    start = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)

    delivered = _run_ticks(agent_config, entries, state, EventQueue('manager'),
                           start, timedelta(hours=6), timedelta(seconds=7))

    hourly = [tick for tick, idx in delivered if idx == 0]
    quarter = [tick for tick, idx in delivered if idx == 1]
    assert len(hourly) == 6 + 1
    # Every hour belongs to the sweep; the 15m entry fills the three quarters between.
    assert len(quarter) == 6 * 3
    assert not set(hourly) & set(quarter)


def test_dispatch_after_downtime_fires_once_and_keeps_the_schedule(hb_setup):
    tmp_path, agent_config, state = hb_setup
    queue = EventQueue('manager')
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md'}]
    state.set_last_fired('manager', 0, datetime(2026, 5, 23, 8, 0, tzinfo=timezone.utc))
    back = datetime(2026, 5, 23, 12, 40, tzinfo=timezone.utc)

    _dispatch_list_heartbeats('manager', agent_config, entries, state, queue, 'channels', back)
    _dispatch_list_heartbeats('manager', agent_config, entries, state, queue, 'channels',
                              back + timedelta(seconds=10))

    assert queue.size == 1
    assert state.get_last_fired('manager', 0) == datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)


def test_dispatch_channels_does_not_fire_when_not_due(hb_setup):
    tmp_path, agent_config, state = hb_setup
    queue = EventQueue('manager')
    entries = [{'cadence': '2h', 'prompt_file': 'prompts/a.md'}]
    last = datetime(2026, 5, 23, 11, 0, tzinfo=timezone.utc)
    state.set_last_fired('manager', 0, last)
    # 30 min later — cadence is 2h, not due yet.
    now = datetime(2026, 5, 23, 11, 30, tzinfo=timezone.utc)

    _dispatch_list_heartbeats('manager', agent_config, entries,
                              state, queue, 'channels', now)

    assert queue.size == 0
    assert state.get_last_fired('manager', 0) == last  # unchanged


def test_dispatch_channels_skips_outside_hours_window(hb_setup):
    tmp_path, agent_config, state = hb_setup
    queue = EventQueue('manager')
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md',
                'hours': '08-20'}]
    # 03:00 UTC is outside 08-20 server-local (UTC) window.
    now = datetime(2026, 5, 23, 3, 0, tzinfo=timezone.utc)

    _dispatch_list_heartbeats('manager', agent_config, entries,
                              state, queue, 'channels', now)

    assert queue.size == 0
    # State is not advanced: a fire that's window-blocked is not a missed
    # fire — it's a config-intended skip. last_fired must stay where it was
    # so we don't drift the cadence by hours-window-bounded ticks.
    assert state.get_last_fired('manager', 0) is None


def test_dispatch_on_demand_returns_prompt_and_updates_state(hb_setup):
    tmp_path, agent_config, state = hb_setup
    entries = [{'cadence': '1h', 'prompt_file': 'prompts/a.md'}]
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)

    fired, prompt = _dispatch_list_heartbeats(
        role='reporter', agent_config=agent_config, entries=entries,
        state=state, queue=None, mode='on_demand', now=now,
    )

    assert fired is True
    assert prompt == 'Survey board.'
    assert state.get_last_fired('reporter', 0) == now


def test_dispatch_on_demand_only_first_due_entry_per_tick(hb_setup):
    # Two due entries — only the first fires per tick to keep the spawn
    # context unambiguous. The second gets picked up on the next tick.
    tmp_path, agent_config, state = hb_setup
    entries = [
        {'cadence': '1h', 'prompt_file': 'prompts/a.md'},
        {'cadence': '1h', 'prompt_file': 'prompts/b.md'},
    ]
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)

    fired, prompt = _dispatch_list_heartbeats(
        'reporter', agent_config, entries, state, None, 'on_demand', now,
    )
    assert fired is True
    assert prompt == 'Survey board.'
    assert state.get_last_fired('reporter', 0) == now
    assert state.get_last_fired('reporter', 1) is None


def test_dispatch_on_demand_no_fire_when_none_due(hb_setup):
    tmp_path, agent_config, state = hb_setup
    state.set_last_fired('reporter', 0,
                         datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc))
    entries = [{'cadence': '2h', 'prompt_file': 'prompts/a.md'}]
    now = datetime(2026, 5, 23, 13, 0, tzinfo=timezone.utc)

    fired, prompt = _dispatch_list_heartbeats(
        'reporter', agent_config, entries, state, None, 'on_demand', now,
    )

    assert fired is False
    assert prompt == ''


def test_dispatch_skips_entry_with_bad_config_continues_others(hb_setup, caplog):
    # A malformed entry should be logged and skipped, not block subsequent
    # well-formed entries (defensive against config-edit-while-running).
    tmp_path, agent_config, state = hb_setup
    entries = [
        {'cadence': 'BOGUS', 'prompt_file': 'prompts/a.md'},
        {'cadence': '1h', 'prompt_file': 'prompts/b.md'},
    ]
    now = datetime(2026, 5, 23, 12, 0, tzinfo=timezone.utc)
    import logging
    with caplog.at_level(logging.ERROR, logger='channelmaster'):
        fired, prompt = _dispatch_list_heartbeats(
            'reporter', agent_config, entries, state, None, 'on_demand', now,
        )

    assert fired is True
    assert prompt == 'Weekly retro.'
    assert any('config error' in r.message for r in caplog.records)


# Startup refuses an unsafe bus directory with one clear line, not a traceback


def test_startup_with_a_file_as_bus_directory_refuses_cleanly(tmp_path, monkeypatch, caplog):
    """A file at bus.socket_dir made os.makedirs raise FileExistsError: exit 1 as wanted, but with a traceback
    instead of the "Refusing to start" line the symlink and wrong-owner cases give (task 232)."""
    import logging

    from channelmaster import main as main_module
    a_file = tmp_path / 'bus'
    a_file.write_text('not a directory')
    monkeypatch.setattr(main_module, 'load_config',
                        lambda path: {'roles': {}, 'tt': {}, 'bus': {'socket_dir': str(a_file)}})
    monkeypatch.setattr(main_module.sys, 'argv', ['channelmaster', '--config', str(tmp_path / 'channelmaster.yaml')])
    monkeypatch.setenv('WORKDIR_BASE', str(tmp_path / 'agents'))

    with caplog.at_level(logging.ERROR, logger='channelmaster'):
        with pytest.raises(SystemExit) as exit_info:
            main_module.main()

    assert exit_info.value.code == 1
    assert [r.message for r in caplog.records] == [
        f"Refusing to start: {a_file} is not a directory of its own (a symlink or a file); remove it"]
