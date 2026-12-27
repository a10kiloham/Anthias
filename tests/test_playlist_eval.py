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
    play_order,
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


# ---------------------------------------------------------------------------
# Shuffle, one switch per list: Enabled (the device setting), each
# playlist, each sub-playlist. A playlist is one row of the list it is
# in, so it stays together whatever that list does.


def _shuffle_tree() -> tuple[Playlist, Playlist]:
    """Enabled: a, Menus[x, y, z, Specials[s1, s2, s3]], b."""
    default = get_default_playlist()
    for asset_id in ('x', 'y', 'z', 's1', 's2', 's3'):
        _remove_from_default(_make_asset(asset_id))
    _make_asset('a')
    _make_asset('b')
    menus = _make_playlist('Menus')
    _add(default, child=menus)
    for position, row in enumerate(
        (
            default.items.get(asset_id='a'),
            default.items.get(child_playlist=menus),
            default.items.get(asset_id='b'),
        )
    ):
        row.position = position
        row.save()
    specials = _make_playlist('Specials')
    for asset_id in ('x', 'y', 'z'):
        _add(menus, asset=Asset.objects.get(asset_id=asset_id))
    _add(menus, child=specials)
    for asset_id in ('s1', 's2', 's3'):
        _add(specials, asset=Asset.objects.get(asset_id=asset_id))
    return menus, specials


def _orders(seeds: int = 60) -> set[tuple[str, ...]]:
    """Every play order the first ``seeds`` seeds give."""
    occurrences, _ = evaluate_playlist()
    return {
        tuple(o.asset.asset_id for o in play_order(occurrences, f'seed-{n}'))
        for n in range(seeds)
    }


_ARRANGED = ('a', 'x', 'y', 'z', 's1', 's2', 's3', 'b')


@pytest.mark.django_db
def test_nothing_shuffles_unless_a_switch_is_on() -> None:
    _shuffle_tree()
    assert _orders() == {_ARRANGED}


@pytest.mark.django_db
def test_a_shuffled_playlist_moves_only_its_own_rows() -> None:
    """Menus shuffles: its three assets and its sub-playlist change
    places with each other. Enabled around it stays as arranged, and
    the sub-playlist, which does not shuffle, stays together in its
    own order."""
    menus, _ = _shuffle_tree()
    menus.shuffle = True
    menus.save()

    orders = _orders()
    assert len(orders) > 1
    for order in orders:
        assert (order[0], order[-1]) == ('a', 'b')
        inside = order[1:-1]
        assert sorted(inside) == ['s1', 's2', 's3', 'x', 'y', 'z']
        start = inside.index('s1')
        assert inside[start : start + 3] == ('s1', 's2', 's3')
    # The sub-playlist is one row of four: it turns up in every place.
    assert {order[1:-1].index('s1') for order in orders} == {0, 1, 2, 3}


@pytest.mark.django_db
def test_a_shuffled_sub_playlist_leaves_its_parent_alone() -> None:
    _, specials = _shuffle_tree()
    specials.shuffle = True
    specials.save()

    orders = _orders()
    assert len(orders) == 6
    for order in orders:
        assert order[:4] == ('a', 'x', 'y', 'z')
        assert sorted(order[4:7]) == ['s1', 's2', 's3']
        assert order[7] == 'b'


@pytest.mark.django_db
def test_shuffled_enabled_keeps_each_playlist_together() -> None:
    """Enabled's switch is the device setting. On, the three rows of
    Enabled (a, Menus, b) change places; Menus is one of them and
    plays through in its own order wherever it lands."""
    _shuffle_tree()
    settings['shuffle_playlist'] = True

    orders = _orders()
    assert len(orders) == 6
    block = ('x', 'y', 'z', 's1', 's2', 's3')
    for order in orders:
        start = order.index('x')
        assert order[start : start + 6] == block
        assert sorted(order[:start] + order[start + 6 :]) == ['a', 'b']


@pytest.mark.django_db
def test_every_level_can_shuffle_at_once() -> None:
    menus, specials = _shuffle_tree()
    settings['shuffle_playlist'] = True
    for playlist in (menus, specials):
        playlist.shuffle = True
        playlist.save()

    orders = _orders(200)
    assert len(orders) > 100
    for order in orders:
        start = min(order.index(i) for i in _ARRANGED[1:-1])
        inside = order[start : start + 6]
        assert sorted(inside) == ['s1', 's2', 's3', 'x', 'y', 'z']
        sub = min(inside.index(i) for i in ('s1', 's2', 's3'))
        assert sorted(inside[sub : sub + 3]) == ['s1', 's2', 's3']


@pytest.mark.django_db
def test_one_seed_gives_one_order_and_a_new_row_slots_in() -> None:
    """The viewer rebuilds the list in the middle of a play-through
    (an edit, the 60 s tick) with the seed it already has. That must
    not move the rows: the same seed gives the same order, and a row
    added to a shuffled list lands somewhere among the others without
    disturbing them."""
    menus, _ = _shuffle_tree()
    menus.shuffle = True
    menus.save()

    def order() -> list[str]:
        occurrences, _ = evaluate_playlist()
        return [o.asset.asset_id for o in play_order(occurrences, 'one')]

    before = order()
    assert order() == before

    _remove_from_default(_make_asset('new'))
    _add(menus, asset=Asset.objects.get(asset_id='new'))
    after = order()
    assert [i for i in after if i != 'new'] == before


@pytest.mark.django_db
def test_two_slots_of_one_asset_shuffle_as_two_rows() -> None:
    asset = _make_asset('a')
    _make_asset('b')
    _add(get_default_playlist(), asset=asset)
    settings['shuffle_playlist'] = True

    assert _orders() == {
        ('a', 'a', 'b'),
        ('a', 'b', 'a'),
        ('b', 'a', 'a'),
    }


def _pass(scheduler: Scheduler) -> list[str]:
    """One play-through, as asset ids."""
    played = []
    for _ in range(len(scheduler.assets)):
        asset = scheduler.get_next_asset()
        assert asset is not None
        played.append(asset['asset_id'])
    return played


@pytest.mark.django_db
def test_each_pass_plays_everything_once_in_a_new_order() -> None:
    """Shuffle draws a new order after every play-through, never
    opens it with what just played, and every pass still holds each
    slot exactly once."""
    for n in range(6):
        _make_asset(f'a{n}')
    settings['shuffle_playlist'] = True
    scheduler = Scheduler()

    passes = [_pass(scheduler) for _ in range(40)]

    assert all(sorted(p) == [f'a{n}' for n in range(6)] for p in passes)
    assert len({tuple(p) for p in passes}) > 20
    for earlier, later in itertools.pairwise(passes):
        assert earlier[-1] != later[0]


@pytest.mark.django_db
def test_next_is_right_across_the_end_of_a_pass() -> None:
    """The dashboard's "Next:" asks the viewer what comes next. While
    the last slot of a pass plays, the next order is already drawn,
    so the answer is the slot that really follows."""
    for n in range(4):
        _make_asset(f'a{n}')
    settings['shuffle_playlist'] = True
    scheduler = Scheduler()

    scheduler.get_next_asset()
    for _ in range(20):
        promised = scheduler.peek_next_asset()
        assert promised is not None
        played = scheduler.get_next_asset()
        assert played is not None
        assert played['occurrence_id'] == promised['occurrence_id']


@pytest.mark.django_db
def test_only_the_shuffled_playlist_changes_between_passes() -> None:
    menus, _ = _shuffle_tree()
    menus.shuffle = True
    menus.save()
    scheduler = Scheduler()

    passes = [_pass(scheduler) for _ in range(30)]

    assert len({tuple(p) for p in passes}) > 10
    for played in passes:
        assert (played[0], played[-1]) == ('a', 'b')
        assert sorted(played) == sorted(_ARRANGED)


@pytest.mark.django_db
def test_enabled_shuffle_switches_without_a_database_change() -> None:
    """Enabled's switch lives in anthias.conf, so flipping it does not
    touch the database the viewer watches. The viewer notices it on
    the next slot all the same."""
    for n in range(6):
        _make_asset(f'a{n}')
    scheduler = Scheduler()
    arranged = [a['asset_id'] for a in scheduler.assets]
    assert not any(a['shuffled'] for a in scheduler.assets)

    settings['shuffle_playlist'] = True
    scheduler.refresh_playlist()
    assert all(a['shuffled'] for a in scheduler.assets)

    settings['shuffle_playlist'] = False
    scheduler.refresh_playlist()
    assert [a['asset_id'] for a in scheduler.assets] == arranged


@pytest.mark.django_db
def test_rearranging_a_list_shows_at_once_beside_a_shuffled_one() -> None:
    """With one playlist shuffled, moving rows in a list that is not
    takes effect on the next rebuild, and the shuffled playlist keeps
    the order it has for this pass."""
    menus, _ = _shuffle_tree()
    menus.shuffle = True
    menus.save()
    scheduler = Scheduler()
    before = [a['asset_id'] for a in scheduler.assets]
    assert (before[0], before[-1]) == ('a', 'b')

    default = get_default_playlist()
    first = PlaylistItem.objects.get(playlist=default, asset_id='a')
    last = PlaylistItem.objects.get(playlist=default, asset_id='b')
    first.position, last.position = last.position, first.position
    first.save()
    last.save()
    scheduler.update_playlist()

    after = [a['asset_id'] for a in scheduler.assets]
    assert after == ['b', *before[1:-1], 'a']


@pytest.mark.django_db
def test_previous_at_the_end_of_a_pass_does_not_draw_a_new_order() -> None:
    for n in range(4):
        _make_asset(f'a{n}')
    settings['shuffle_playlist'] = True
    scheduler = Scheduler()
    order = [a['occurrence_id'] for a in scheduler.assets]

    scheduler.get_next_asset()
    scheduler.reverse = True
    back = scheduler.get_next_asset()

    assert back is not None
    assert back['occurrence_id'] == order[-1]
    assert [a['occurrence_id'] for a in scheduler.assets] == order


@pytest.mark.django_db
def test_upgrade_keeps_a_shuffled_screen_shuffled() -> None:
    """The device setting used to mix every slot of every playlist.
    Now it shuffles Enabled's rows only, so on a screen that had it on
    the upgrade switches each playlist's own shuffle on too; a screen
    that had it off is left alone."""
    from importlib import import_module

    from django.apps import apps

    migration = import_module(
        'anthias_server.app.migrations.0019_keep_playlists_shuffled'
    )
    menus = _make_playlist('Menus')
    _add(get_default_playlist(), child=menus)

    migration.forwards(apps, None)
    menus.refresh_from_db()
    assert menus.shuffle is False

    settings['shuffle_playlist'] = True
    migration.forwards(apps, None)
    menus.refresh_from_db()
    assert menus.shuffle is True
    assert get_default_playlist().shuffle is False
