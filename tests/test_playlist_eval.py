"""Tests for first-class playlists: expansion to occurrences, window
ANDing, deadline generalisation, and the viewer Scheduler's
repeat=False (play-once-per-activation) semantics.

The flat-playlist behaviour (ordering, windows, deadlines without any
named playlists) stays pinned by tests/test_scheduler.py — everything
there runs against the backfilled Default playlist and must keep
passing unchanged. This file covers what only exists now that
playlists are entities.
"""

import itertools
from datetime import datetime, time, timedelta
from typing import Any

import pytest
import time_machine
from django.utils import timezone

from anthias_server.app.models import (
    Asset,
    Playlist,
    PlaylistItem,
    get_default_playlist,
)
from anthias_server.app.playlist_eval import (
    WINDOWED_DEADLINE_CAP_SECONDS,
    evaluate_playlist,
    expand_occurrences,
)
from anthias_server.settings import settings
from anthias_viewer.scheduling import Scheduler

_DEFAULT_PLAY_DAYS = '[1, 2, 3, 4, 5, 6, 7]'


def _make_asset(asset_id: str, **overrides: Any) -> Asset:
    now = timezone.now()
    payload: dict[str, Any] = {
        'asset_id': asset_id,
        'name': asset_id,
        'uri': f'https://example.com/{asset_id}.png',
        'mimetype': 'image',
        'duration': 5,
        'is_enabled': True,
        'is_processing': False,
        'nocache': False,
        'play_order': 0,
        'start_date': now - timedelta(days=1),
        'end_date': now + timedelta(days=30),
        'play_days': _DEFAULT_PLAY_DAYS,
    }
    payload.update(overrides)
    return Asset.objects.create(**payload)


def _make_playlist(name: str, **overrides: Any) -> Playlist:
    return Playlist.objects.create(name=name, **overrides)


def _add(
    playlist: Playlist,
    *,
    asset: Asset | None = None,
    child: Playlist | None = None,
    position: int | None = None,
) -> PlaylistItem:
    if position is None:
        last = playlist.items.order_by('-position').first()
        position = last.position + 1 if last else 0
    return PlaylistItem.objects.create(
        playlist=playlist,
        asset=asset,
        child_playlist=child,
        position=position,
    )


def _remove_from_default(asset: Asset) -> None:
    """Detach an asset from the Default playlist so a test can place
    it only where it intends to."""
    PlaylistItem.objects.filter(
        playlist=get_default_playlist(), asset=asset
    ).delete()


@pytest.fixture(autouse=True)
def _shuffle_off() -> Any:
    original = settings.get('shuffle_playlist', False)
    settings['shuffle_playlist'] = False
    try:
        yield
    finally:
        settings['shuffle_playlist'] = original


@pytest.mark.django_db
def test_new_assets_land_in_default_playlist() -> None:
    asset = _make_asset('a')
    default = get_default_playlist()
    assert list(default.items.values_list('asset_id', flat=True)) == [
        asset.asset_id
    ]


@pytest.mark.django_db
def test_asset_in_two_playlists_yields_two_occurrences() -> None:
    asset = _make_asset('a')
    _remove_from_default(asset)
    first = _make_playlist('first', position=1)
    second = _make_playlist('second', position=2)
    _add(first, asset=asset)
    _add(second, asset=asset)

    occurrences, _ = evaluate_playlist()
    assert [o.asset.asset_id for o in occurrences] == ['a', 'a']
    assert len({o.occurrence_id for o in occurrences}) == 2


@pytest.mark.django_db
def test_asset_twice_in_one_playlist_yields_two_occurrences() -> None:
    asset = _make_asset('a')
    _remove_from_default(asset)
    playlist = _make_playlist('p')
    _add(playlist, asset=asset)
    _add(playlist, asset=asset)

    occurrences, _ = evaluate_playlist()
    assert [o.asset.asset_id for o in occurrences] == ['a', 'a']
    assert len({o.occurrence_id for o in occurrences}) == 2


@pytest.mark.django_db
def test_nested_expansion_is_depth_first_in_item_order() -> None:
    a, b, c = _make_asset('a'), _make_asset('b'), _make_asset('c')
    for asset in (a, b, c):
        _remove_from_default(asset)
    parent = _make_playlist('parent')
    child = _make_playlist('child')
    _add(parent, asset=a, position=0)
    _add(parent, child=child, position=1)
    _add(parent, asset=c, position=2)
    _add(child, asset=b)

    occurrences, _ = evaluate_playlist()
    assert [o.asset.asset_id for o in occurrences] == ['a', 'b', 'c']


@pytest.mark.django_db
def test_disabling_a_playlist_gates_its_whole_subtree() -> None:
    asset = _make_asset('a')
    # Default playlist is the only container; disabling it empties the
    # screen (feasibility doc phase-2 acceptance test).
    default = get_default_playlist()
    default.is_enabled = False
    default.save()

    occurrences, _ = evaluate_playlist()
    assert occurrences == []
    # The asset itself is still active; only the container gates it.
    assert asset.is_active()


@pytest.mark.django_db
def test_disabled_nested_playlist_gates_only_its_subtree() -> None:
    _make_asset('a')
    b = _make_asset('b')
    _remove_from_default(b)
    child = _make_playlist('child', is_enabled=False)
    _add(get_default_playlist(), child=child)
    _add(child, asset=b)

    occurrences, _ = evaluate_playlist()
    assert [o.asset.asset_id for o in occurrences] == ['a']


@pytest.mark.django_db
def test_playlist_dates_are_inert() -> None:
    """There is no date-based expiration: a playlist whose stored
    start_date is in the future — or whose end_date has passed — still
    plays, and the dates contribute no deadline."""
    now = timezone.now()
    asset = _make_asset('a')
    _remove_from_default(asset)
    future = _make_playlist('future', start_date=now + timedelta(days=2))
    expired = _make_playlist(
        'expired', end_date=now - timedelta(hours=1), position=1
    )
    _add(future, asset=asset)
    _add(expired, asset=asset)

    occurrences, deadline = evaluate_playlist(now)
    assert [o.asset.asset_id for o in occurrences] == ['a', 'a']
    assert deadline is None


@pytest.mark.django_db
def test_asset_dates_are_inert() -> None:
    """An enabled asset whose stored end_date has passed keeps playing
    — only the toggle (or a day/time window) takes it off screen."""
    now = timezone.now()
    _make_asset(
        'expired',
        start_date=now - timedelta(days=60),
        end_date=now - timedelta(days=30),
    )

    occurrences, deadline = evaluate_playlist(now)
    assert [o.asset.asset_id for o in occurrences] == ['expired']
    assert deadline is None


@pytest.mark.django_db
def test_playlist_time_window_forces_60s_cap() -> None:
    now = timezone.now()
    asset = _make_asset('a')
    _remove_from_default(asset)
    windowed = _make_playlist(
        'windowed',
        play_time_from=time(0, 0),
        play_time_to=time(23, 59),
    )
    _add(windowed, asset=asset)

    _, deadline = evaluate_playlist(now)
    assert deadline is not None
    assert deadline <= now + timedelta(seconds=WINDOWED_DEADLINE_CAP_SECONDS)


@pytest.mark.django_db
def test_disabled_asset_does_not_force_windowed_cap() -> None:
    """A disabled asset inside a windowed container must not force 60s
    polling — only an operator edit can bring it back, and the DB-mtime
    poll covers that."""
    now = timezone.now()
    asset = _make_asset('a', is_enabled=False)
    _remove_from_default(asset)
    windowed = _make_playlist(
        'windowed',
        play_time_from=time(0, 0),
        play_time_to=time(23, 59),
    )
    _add(windowed, asset=asset)

    _, deadline = evaluate_playlist(now)
    assert deadline is None


@pytest.mark.django_db
def test_unreachable_two_node_cycle_is_dropped_not_hung() -> None:
    a = _make_asset('a')
    _remove_from_default(a)
    p1 = _make_playlist('p1')
    p2 = _make_playlist('p2')
    _add(p1, child=p2)
    _add(p2, asset=a)
    # Hand-create the back edge (the API refuses this): p2 -> p1.
    _add(p2, child=p1)

    # Neither p1 nor p2 is a root any more, so the cycle is simply
    # unreachable; expansion returns without hanging.
    occurrences = expand_occurrences()
    assert [o.asset.asset_id for o in occurrences] == []


@pytest.mark.django_db
def test_nesting_deeper_than_cap_drops_the_tail() -> None:
    chain = [_make_playlist(f'p{i}') for i in range(10)]
    for parent, child in itertools.pairwise(chain):
        _add(parent, child=child)
    deep_asset = _make_asset('deep')
    _remove_from_default(deep_asset)
    _add(chain[-1], asset=deep_asset)
    shallow_asset = _make_asset('shallow')
    _remove_from_default(shallow_asset)
    _add(chain[0], asset=shallow_asset)

    occurrences = expand_occurrences()
    assert [o.asset.asset_id for o in occurrences] == ['shallow']


@pytest.mark.django_db
def test_no_repeat_playlist_plays_each_occurrence_once() -> None:
    a, b = _make_asset('a'), _make_asset('b')
    for asset in (a, b):
        _remove_from_default(asset)
    once = _make_playlist('once', repeat=False)
    _add(once, asset=a)
    _add(once, asset=b)

    scheduler = Scheduler()
    first = scheduler.get_next_asset()
    second = scheduler.get_next_asset()
    assert first is not None and second is not None
    assert {first['asset_id'], second['asset_id']} == {'a', 'b'}
    # Play-through complete: nothing else is scheduled, so the screen
    # goes empty rather than looping.
    assert scheduler.get_next_asset() is None
    assert scheduler.get_next_asset() is None


@pytest.mark.django_db
def test_repeat_playlist_loops_forever_by_default() -> None:
    _make_asset('a')

    scheduler = Scheduler()
    played = [scheduler.get_next_asset() for _ in range(5)]
    assert all(p is not None and p['asset_id'] == 'a' for p in played)


@pytest.mark.django_db
def test_no_repeat_subtree_exhausts_while_siblings_keep_looping() -> None:
    _make_asset('looping')
    one_shot = _make_asset('one-shot')
    _remove_from_default(one_shot)
    once = _make_playlist('once', repeat=False)
    _add(get_default_playlist(), child=once)
    _add(once, asset=one_shot)

    scheduler = Scheduler()
    seen = [
        asset['asset_id']
        for _ in range(6)
        if (asset := scheduler.get_next_asset()) is not None
    ]
    assert seen.count('one-shot') == 1
    assert seen.count('looping') == 5


@pytest.mark.django_db
def test_no_repeat_state_resets_when_membership_changes() -> None:
    a = _make_asset('a')
    _remove_from_default(a)
    once = _make_playlist('once', repeat=False)
    _add(once, asset=a)

    scheduler = Scheduler()
    first = scheduler.get_next_asset()
    assert first is not None and first['asset_id'] == 'a'
    assert scheduler.get_next_asset() is None

    # Operator edits the playlist (adds another occurrence): a fresh
    # play-through starts for the new membership.
    b = _make_asset('b')
    _remove_from_default(b)
    _add(once, asset=b)
    scheduler.update_playlist()

    replay = {
        asset['asset_id']
        for _ in range(2)
        if (asset := scheduler.get_next_asset()) is not None
    }
    assert replay == {'a', 'b'}
    assert scheduler.get_next_asset() is None


@pytest.mark.django_db
def test_no_repeat_state_resets_after_activation_window_flip() -> None:
    """Close the playlist's window (its daily time slot ends), reopen
    it the next day: the play-through restarts (once per activation
    window)."""
    a = _make_asset('a')
    _remove_from_default(a)
    once = _make_playlist(
        'once',
        repeat=False,
        play_time_from=time(9, 0),
        play_time_to=time(17, 0),
    )
    _add(once, asset=a)

    # 2026-01-05 is a Monday; noon is inside the 09:00–17:00 slot.
    with time_machine.travel(_aware(2026, 1, 5, 12)):
        scheduler = Scheduler()
        first = scheduler.get_next_asset()
        assert first is not None and first['asset_id'] == 'a'
        assert scheduler.get_next_asset() is None

    # Past the slot's close (membership -> empty, state resets)…
    with time_machine.travel(_aware(2026, 1, 5, 18)):
        scheduler.update_playlist()
        assert scheduler.get_next_asset() is None

    # …and inside the next day's slot the play-through restarts.
    with time_machine.travel(_aware(2026, 1, 6, 10)):
        scheduler.update_playlist()
        replay = scheduler.get_next_asset()
        assert replay is not None and replay['asset_id'] == 'a'


@pytest.mark.django_db
def test_duplicate_occurrences_survive_cap_driven_refresh() -> None:
    """The shuffle membership guard keys on occurrence ids, so a
    playlist holding the same asset twice must not be treated as
    changed membership on every cap-driven refresh."""
    asset = _make_asset('a')
    _remove_from_default(asset)
    playlist = _make_playlist(
        'p',
        play_time_from=time(0, 0),
        play_time_to=time(23, 59),
    )
    _add(playlist, asset=asset)
    _add(playlist, asset=asset)

    settings['shuffle_playlist'] = True
    scheduler = Scheduler()
    order_before = [a['occurrence_id'] for a in scheduler.assets]
    assert len(order_before) == 2
    # Simulate the windowed 60s cap refresh: membership unchanged, so
    # the play-through order must be preserved exactly.
    scheduler.update_playlist()
    assert [a['occurrence_id'] for a in scheduler.assets] == order_before


def _aware(
    year: int, month: int, day: int, hour: int, minute: int = 0
) -> datetime:
    return timezone.make_aware(
        datetime(year, month, day, hour, minute),
        timezone.get_current_timezone(),
    )


@pytest.mark.django_db
def test_playlist_play_days_gate_the_subtree() -> None:
    # 2026-01-05 is a Monday.
    asset_kwargs = {
        'start_date': _aware(2025, 1, 1, 0),
        'end_date': _aware(2027, 1, 1, 0),
    }
    asset = _make_asset('a', **asset_kwargs)
    _remove_from_default(asset)
    weekend_only = _make_playlist('weekends', play_days='[6, 7]')
    _add(weekend_only, asset=asset)

    with time_machine.travel(_aware(2026, 1, 5, 12)):  # Monday
        occurrences, _ = evaluate_playlist()
        assert occurrences == []
    with time_machine.travel(_aware(2026, 1, 10, 12)):  # Saturday
        occurrences, _ = evaluate_playlist()
        assert [o.asset.asset_id for o in occurrences] == ['a']


# --- per-slot duration/loops overrides ---------------------------------


@pytest.mark.django_db
def test_per_slot_overrides_flow_to_the_viewer_dicts() -> None:
    """The same asset in two slots: one inherits duration/loops from
    the asset, the other overrides both — and the two dicts never share
    the asset's metadata object (cross-contamination guard)."""
    from anthias_viewer.scheduling import _occurrence_to_dict

    asset = _make_asset('shared', metadata={'loops': 2})
    playlist = _make_playlist('P')
    _add(playlist, asset=asset)
    overridden_item = _add(playlist, asset=asset)
    overridden_item.duration = 9
    overridden_item.loops = 7
    overridden_item.save()

    # A bare Asset.create also mirrors one occurrence into the Default
    # playlist; this test cares about P's two slots only.
    occurrences = [
        occurrence
        for occurrence in expand_occurrences()
        if occurrence.asset.asset_id == 'shared'
        and occurrence.path
        and occurrence.path[-1].name == 'P'
    ]
    assert [o.duration for o in occurrences] == [None, 9]
    assert [o.loops for o in occurrences] == [None, 7]

    inherited, overridden = (_occurrence_to_dict(o) for o in occurrences)
    assert inherited['duration'] == 5
    assert inherited['metadata'].get('loops') == 2
    assert overridden['duration'] == 9
    assert overridden['metadata']['loops'] == 7
    assert inherited['metadata'] is not overridden['metadata']
    asset.refresh_from_db()
    assert asset.metadata == {'loops': 2}


@pytest.mark.django_db
def test_video_duration_capped_at_natural_length_in_viewer_dicts() -> None:
    """The 1× rule at the last gate: whatever the row or the slot
    override stores, a video's playback duration never exceeds its
    probed natural length."""
    from anthias_viewer.scheduling import _occurrence_to_dict

    asset = _make_asset(
        'vid',
        mimetype='video',
        duration=500,
        metadata={'duration_seconds': 30},
    )
    playlist = _make_playlist('P')
    item = _add(playlist, asset=asset)

    def in_p() -> Any:
        [occurrence] = [
            o
            for o in expand_occurrences()
            if o.path and o.path[-1].name == 'P'
        ]
        return occurrence

    assert _occurrence_to_dict(in_p())['duration'] == 30

    item.duration = 999
    item.save()
    assert _occurrence_to_dict(in_p())['duration'] == 30

    item.duration = 12
    item.save()
    assert _occurrence_to_dict(in_p())['duration'] == 12


@pytest.mark.django_db
def test_item_effective_helpers_clamp() -> None:
    asset = _make_asset(
        'v2x',
        mimetype='video',
        duration=20,
        metadata={'duration_seconds': 20, 'loops': 3},
    )
    playlist = _make_playlist('P')
    item = _add(playlist, asset=asset)
    assert item.effective_duration() == 20
    assert item.effective_loops() == 3
    item.duration = 0  # videos floor at 1s — 0 would skip the slot
    item.loops = 100000
    assert item.effective_duration() == 1
    assert item.effective_loops() == 100
