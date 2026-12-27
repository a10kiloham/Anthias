import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
import time_machine
from django.utils import timezone

from anthias_server.app.models import Asset
from anthias_server.settings import settings
from anthias_viewer.scheduling import (
    WINDOWED_DEADLINE_CAP_SECONDS,
    Scheduler,
    generate_asset_list,
)

logging.disable(logging.CRITICAL)


_DEFAULT_PLAY_DAYS = '[1, 2, 3, 4, 5, 6, 7]'

ASSET_X = {
    'mimetype': 'web',
    'asset_id': '4c8dbce552edb5812d3a866cfe5f159d',
    'name': 'WireLoad',
    'uri': 'http://www.wireload.net',
    'start_date': timezone.now() - timedelta(days=3),
    'end_date': timezone.now() + timedelta(days=3),
    'duration': 5,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 1,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_X_DIFF = {'duration': 10}

ASSET_Y = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9b',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() - timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=2),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 0,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_Z = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9c',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() - timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=1),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 2,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

ASSET_TOMORROW = {
    'mimetype': 'image',
    'asset_id': '7e978f8c1204a6f70770a1eb54a76e9c',
    'name': 'Google',
    'uri': 'https://www.google.com/images/srpr/logo3w.png',
    'start_date': timezone.now() + timedelta(days=1),
    'end_date': timezone.now() + timedelta(days=1),
    'duration': 6,
    'is_enabled': 1,
    'nocache': 0,
    'is_processing': 0,
    'play_order': 2,
    'skip_asset_check': 0,
    'skip_ssl_verify': 0,
    'play_days': _DEFAULT_PLAY_DAYS,
    'play_time_from': None,
    'play_time_to': None,
    'is_reachable': True,
    'last_reachability_check': None,
    'metadata': {},
    'touch_home': False,
}

FAKE_DB_PATH = '/tmp/fakedb'


@pytest.fixture
def restore_shuffle_setting() -> Iterator[None]:
    try:
        yield
    finally:
        settings['shuffle_playlist'] = False


def _create_assets(assets: list[dict[str, Any]]) -> None:
    for asset in assets:
        Asset.objects.create(**asset)


def _bare(asset: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip the occurrence bookkeeping keys so playlist entries can be
    compared against the raw asset payloads the tests are written in
    terms of."""
    if asset is None:
        return None
    return {
        k: v
        for k, v in asset.items()
        if k not in ('occurrence_id', 'no_repeat_playlist_ids', 'shuffled')
    }


@pytest.mark.django_db
def test_generate_asset_list_assets_should_return_list_sorted_by_play_order(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    assets, _ = generate_asset_list()
    assert [_bare(a) for a in assets] == [ASSET_Y, ASSET_X]


@pytest.mark.django_db
def test_generate_asset_list_check_deadline_if_both_active(
    restore_shuffle_setting: None,
) -> None:
    """Dates are inert and neither asset has a day/time window, so
    nothing can flip on its own — no deadline."""
    _create_assets([ASSET_X, ASSET_Y])
    _, deadline = generate_asset_list()
    assert deadline is None


@pytest.mark.django_db
def test_generate_asset_list_future_dated_asset_plays_now(
    restore_shuffle_setting: None,
) -> None:
    """There is no date-based scheduling: an enabled asset whose
    stored start_date is tomorrow still plays right now."""
    _create_assets([ASSET_X, ASSET_TOMORROW])
    assets, deadline = generate_asset_list()
    assert {a['asset_id'] for a in assets} == {
        ASSET_X['asset_id'],
        ASSET_TOMORROW['asset_id'],
    }
    assert deadline is None


@pytest.mark.django_db
def test_get_next_asset_should_be_y_and_x(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    expected_y = scheduler.get_next_asset()
    expected_x = scheduler.get_next_asset()

    assert [_bare(expected_y), _bare(expected_x)] == [ASSET_Y, ASSET_X]


@pytest.mark.django_db
def test_get_next_asset_missing_extra_asset_warns_and_falls_back(
    restore_shuffle_setting: None,
) -> None:
    """An operator jump to a since-deleted / still-processing asset is
    a benign race, not a bug — it must log at warning (not error, which
    pages Sentry) and fall back to the playlist (Sentry ANTHIAS-3V)."""
    from unittest import mock

    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.extra_asset = 'nonexistent-asset-id'

    with (
        mock.patch('anthias_viewer.scheduling.logger.warning') as m_warn,
        mock.patch('anthias_viewer.scheduling.logger.error') as m_error,
    ):
        result = scheduler.get_next_asset()

    m_warn.assert_called_once()
    m_error.assert_not_called()
    assert scheduler.extra_asset is None
    assert _bare(result) in (ASSET_X, ASSET_Y)


@pytest.mark.django_db
def test_keep_same_position_on_playlist_update(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.get_next_asset()

    _create_assets([ASSET_Z])
    scheduler.update_playlist()

    assert scheduler.index == 1


@pytest.mark.django_db
def test_removing_playing_asset_does_not_skip_the_next_one(
    restore_shuffle_setting: None,
) -> None:
    """Removing the asset on screen must not cost the playlist a second
    asset.

    Playlist [Y, X, Z] with Y on screen leaves the cursor at index 1
    (X is up next). Deactivating Y shortens the list to [X, Z]; holding
    the numeric index would land on Z and X would never get its turn.
    """
    _create_assets([ASSET_X, ASSET_Y, ASSET_Z])
    scheduler = Scheduler()
    playing = scheduler.get_next_asset()
    assert playing is not None

    Asset.objects.filter(asset_id=playing['asset_id']).update(is_enabled=False)
    scheduler.update_playlist()

    next_asset = scheduler.get_next_asset()
    assert next_asset is not None
    assert next_asset['asset_id'] == ASSET_X['asset_id']


@pytest.mark.django_db
def test_removing_the_up_next_asset_falls_back_to_position(
    restore_shuffle_setting: None,
) -> None:
    """When the asset that was up next is itself removed there is
    nothing to anchor to, so the cursor holds its numeric position and
    the asset that slid into that slot plays."""
    _create_assets([ASSET_X, ASSET_Y, ASSET_Z])
    scheduler = Scheduler()
    scheduler.get_next_asset()  # plays Y, cursor now on X

    Asset.objects.filter(asset_id=ASSET_X['asset_id']).update(is_enabled=False)
    scheduler.update_playlist()

    next_asset = scheduler.get_next_asset()
    assert next_asset is not None
    assert next_asset['asset_id'] == ASSET_Z['asset_id']


@pytest.mark.django_db
def test_counter_should_increment_after_full_asset_loop(
    restore_shuffle_setting: None,
) -> None:
    settings['shuffle_playlist'] = True
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    assert scheduler.counter == 0

    scheduler.get_next_asset()
    scheduler.get_next_asset()

    assert scheduler.counter == 1


@pytest.mark.django_db
def test_check_get_db_mtime(restore_shuffle_setting: None) -> None:
    original_database = settings['database']
    try:
        settings['database'] = FAKE_DB_PATH
        with open(FAKE_DB_PATH, 'a'):
            os.utime(FAKE_DB_PATH, (0, 0))

        assert Scheduler().get_db_mtime() == 0
    finally:
        settings['database'] = original_database


@pytest.mark.django_db
def test_get_db_mtime_tracks_wal_sidecar(
    restore_shuffle_setting: None,
    tmp_path: Any,
) -> None:
    # Under journal_mode=WAL (#3015) commits land in the -wal/-shm
    # sidecars while the main DB file's mtime stays frozen. get_db_mtime
    # must surface the newer sidecar mtime, otherwise refresh_playlist
    # never reloads and the first asset on a fresh install never shows
    # (issue #3061). Uses a unique tmp_path dir so the -wal sidecar can't
    # leak into test_check_get_db_mtime under `pytest -n auto`.
    db_path = str(tmp_path / 'anthias.db')
    wal_path = db_path + '-wal'
    original_database = settings['database']
    try:
        settings['database'] = db_path
        with open(db_path, 'a'):
            os.utime(db_path, (1000, 1000))
        with open(wal_path, 'a'):
            os.utime(wal_path, (2000, 2000))

        # The newer -wal write wins over the stale main-file mtime.
        assert Scheduler().get_db_mtime() == 2000
    finally:
        settings['database'] = original_database


@pytest.mark.django_db
def test_playlist_should_be_updated_after_deadline_reached(
    restore_shuffle_setting: None,
) -> None:
    """The windowed 60s cap is the only deadline left; crossing a
    day boundary through it drops the asset whose day filter no
    longer matches."""
    # 2026-01-05 is a Monday; 'mon-only' plays Mondays only.
    with time_machine.travel(_aware(2026, 1, 5, 23, 59)):
        _create_assets(
            [
                _scheduled_asset('all-days'),
                _scheduled_asset('mon-only', play_days='[1]'),
            ]
        )
        scheduler = Scheduler()
        assert {a['asset_id'] for a in scheduler.assets} == {
            'all-days',
            'mon-only',
        }
        assert scheduler.deadline is not None

    with time_machine.travel(_aware(2026, 1, 6, 0, 1)):  # Tuesday
        scheduler.refresh_playlist()
        assert [a['asset_id'] for a in scheduler.assets] == ['all-days']


def _aware(
    year: int, month: int, day: int, hour: int, minute: int = 0
) -> datetime:
    return timezone.make_aware(
        datetime(year, month, day, hour, minute),
        timezone.get_current_timezone(),
    )


def _scheduled_asset(
    asset_id: str = 'abc123', **overrides: Any
) -> dict[str, Any]:
    """Asset payload with date range covering the test reference era
    (so time_machine.travel into 2026 doesn't fall outside it)."""
    base = dict(ASSET_X)
    base['asset_id'] = asset_id
    base['name'] = asset_id
    base['start_date'] = _aware(2025, 1, 1, 0, 0)
    base['end_date'] = _aware(2027, 1, 1, 0, 0)
    base.update(overrides)
    return base


def _first_asset() -> Asset:
    asset = Asset.objects.first()
    assert asset is not None
    return asset


@pytest.mark.django_db
def test_play_days_restricts_weekday() -> None:
    # 2026-01-05 is a Monday.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        assert _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 6, 12, 0)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_play_time_window_restricts_hour() -> None:
    Asset.objects.create(
        **_scheduled_asset(
            play_time_from=time(9, 0),
            play_time_to=time(17, 0),
        ),
    )
    with time_machine.travel(_aware(2026, 1, 5, 10, 0)):
        assert _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 5, 6, 0)):
        assert not _first_asset().is_active()
    with time_machine.travel(_aware(2026, 1, 5, 17, 0)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_overnight_window_active_before_and_after_midnight() -> None:
    Asset.objects.create(
        **_scheduled_asset(
            play_days='[1]',
            play_time_from=time(22, 0),
            play_time_to=time(6, 0),
        ),
    )
    # Mon 23:30 — pre-midnight portion.
    with time_machine.travel(_aware(2026, 1, 5, 23, 30)):
        assert _first_asset().is_active()
    # Tue 02:30 — post-midnight, "yesterday" was Mon (in days).
    with time_machine.travel(_aware(2026, 1, 6, 2, 30)):
        assert _first_asset().is_active()
    # Tue 23:30 — pre-midnight, today is Tue (not in days).
    with time_machine.travel(_aware(2026, 1, 6, 23, 30)):
        assert not _first_asset().is_active()
    # Wed 02:30 — post-midnight, "yesterday" was Tue (not in days).
    with time_machine.travel(_aware(2026, 1, 7, 2, 30)):
        assert not _first_asset().is_active()


@pytest.mark.django_db
def test_play_time_window_follows_active_timezone() -> None:
    """The core of the timezone feature end-to-end: the play-time window
    is matched in the *active* timezone, so one fixed UTC instant is
    inside or outside the window purely as a function of the
    operator-selected zone. This is what makes an in-UI timezone
    correct scheduling on balena, where the host is always UTC.
    """
    Asset.objects.create(
        **_scheduled_asset(
            play_time_from=time(9, 0),
            play_time_to=time(17, 0),
        ),
    )
    # 08:00 UTC on a Monday. Europe/Berlin (UTC+1) sees 09:00 — inside
    # the 09:00-17:00 window; America/Chicago (UTC-6) sees 02:00 —
    # outside it.
    instant = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)
    with time_machine.travel(instant):
        timezone.activate('Europe/Berlin')
        try:
            assert _first_asset().is_active()
        finally:
            timezone.deactivate()

        timezone.activate('America/Chicago')
        try:
            assert not _first_asset().is_active()
        finally:
            timezone.deactivate()


@pytest.mark.django_db
def test_unscheduled_asset_unchanged() -> None:
    """Backward compat: defaults must not narrow is_active().

    ASSET_X carries no play_days/play_time_* overrides, so the new
    window filter should be a no-op and the existing date-range
    check should continue to govern is_active().
    """
    Asset.objects.create(**ASSET_X)
    assert _first_asset().is_active()


@pytest.mark.django_db
def test_windowed_cap_applies_when_any_asset_has_window() -> None:
    # An asset with a play_days filter should cap the deadline at
    # ~ now + WINDOWED_DEADLINE_CAP_SECONDS, even if its date
    # boundaries are far out.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        now = timezone.now()
        _, deadline = generate_asset_list()
        assert deadline is not None
        cap = now + timedelta(seconds=WINDOWED_DEADLINE_CAP_SECONDS)
        # Allow tiny clock drift; deadline should be at the cap.
        assert abs((deadline - cap).total_seconds()) <= 1


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_without_window() -> None:
    Asset.objects.create(**ASSET_X)
    _, deadline = generate_asset_list()
    assert deadline is None


@pytest.mark.django_db
def test_windowed_cap_does_not_apply_for_partial_time_window() -> None:
    """Partial windows (only one of from/to set) are no-ops in
    _matches_play_window — has_window_filter() must agree, otherwise
    the 60s cap fires forever without actually filtering anything.
    The v2 API rejects this shape, but admin/DB edits can produce it.
    """
    Asset.objects.create(
        **_scheduled_asset(play_time_from=time(9, 0), play_time_to=None)
    )
    _, deadline = generate_asset_list()
    # Cap must NOT apply, and nothing else can produce a deadline.
    assert deadline is None


@pytest.mark.django_db
def test_windowed_cap_applies_regardless_of_stored_dates() -> None:
    """Dates are inert: a windowed asset gets the 60s cap even when
    its stored start_date is in the future or its end_date has long
    passed."""
    Asset.objects.create(
        **_scheduled_asset(
            'future-dated',
            play_days='[1]',
            start_date=_aware(2027, 1, 1, 0, 0),
            end_date=_aware(2027, 12, 31, 0, 0),
        )
    )
    Asset.objects.create(
        **_scheduled_asset(
            'past-dated',
            play_days='[1]',
            start_date=_aware(2024, 1, 1, 0, 0),
            end_date=_aware(2024, 12, 31, 0, 0),
        )
    )
    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):  # Monday
        now = timezone.now()
        assets, deadline = generate_asset_list()
        assert {a['asset_id'] for a in assets} == {
            'future-dated',
            'past-dated',
        }
        assert deadline is not None
        cap = now + timedelta(seconds=WINDOWED_DEADLINE_CAP_SECONDS)
        assert abs((deadline - cap).total_seconds()) <= 1


@pytest.mark.django_db
def test_deadline_never_lands_in_the_past() -> None:
    """A windowed-but-currently-inactive asset must not poison the
    deadline with its long-past start_date — that would cause
    refresh_playlist() to fire on every tick.
    """
    # Tue (day 2) at noon. Asset is restricted to Mon only.
    Asset.objects.create(**_scheduled_asset(play_days='[1]'))
    with time_machine.travel(_aware(2026, 1, 6, 12, 0)):
        now = timezone.now()
        _, deadline = generate_asset_list()
    assert deadline is not None
    assert deadline > now


@pytest.mark.django_db
def test_get_play_days_malformed_json_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='not json'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_non_list_json_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='{"a": 1}'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_out_of_range_int_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='[0, 8]'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_get_play_days_non_int_element_falls_back_to_all_days() -> None:
    a = Asset.objects.create(**_scheduled_asset(play_days='["mon"]'))
    assert a.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_play_order_change_propagates_when_shuffle_off(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle off, an admin reordering assets via play_order
    should take effect on the next refresh — the membership-equality
    fast path is shuffle-only."""
    a = Asset.objects.create(**_scheduled_asset(asset_id='a', play_order=0))
    b = Asset.objects.create(**_scheduled_asset(asset_id='b', play_order=1))
    scheduler = Scheduler()
    assert [x['asset_id'] for x in scheduler.assets] == ['a', 'b']

    a.play_order = 2
    a.save()
    scheduler.update_playlist()
    assert [x['asset_id'] for x in scheduler.assets] == ['b', 'a']
    # Silence unused-binding warnings
    _ = b


@pytest.mark.django_db
def test_cap_driven_refresh_preserves_shuffle_play_through(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle_playlist on, the ~60s windowed-asset deadline cap
    must not reshuffle mid-cycle. Membership is unchanged, so the
    Scheduler should keep its current order/index/counter and only
    refresh the deadline.
    """
    settings['shuffle_playlist'] = True
    # Enough assets for shuffle to almost certainly differ from sort order.
    for i in range(8):
        Asset.objects.create(
            **_scheduled_asset(asset_id=f'a{i}', play_order=i)
        )
    # Make one asset windowed so generate_asset_list() applies the cap.
    a0 = Asset.objects.get(asset_id='a0')
    a0.play_days = '[1]'
    a0.save()

    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):  # Mon noon
        scheduler = Scheduler()
        original_assets = list(scheduler.assets)
        scheduler.index = 3
        scheduler.counter = 2
        # Simulate an expired cap-driven deadline.
        scheduler.deadline = timezone.now() - timedelta(seconds=1)
        scheduler.refresh_playlist()

    assert scheduler.assets == original_assets
    assert scheduler.index == 3
    assert scheduler.counter == 2


@pytest.mark.django_db
def test_shuffle_refresh_picks_up_field_edits_when_membership_unchanged(
    restore_shuffle_setting: None,
) -> None:
    """With shuffle on and membership unchanged, the cap-driven refresh
    must still surface DB-driven field edits (e.g. duration) on the
    next play-through — order is preserved, contents are refreshed."""
    settings['shuffle_playlist'] = True
    Asset.objects.create(**_scheduled_asset(asset_id='a', play_days='[1]'))
    Asset.objects.create(**_scheduled_asset(asset_id='b'))

    with time_machine.travel(_aware(2026, 1, 5, 12, 0)):
        scheduler = Scheduler()
        original_order = [x['asset_id'] for x in scheduler.assets]

        target = Asset.objects.get(asset_id='b')
        target.duration = 999
        target.save()

        scheduler.deadline = timezone.now() - timedelta(seconds=1)
        scheduler.refresh_playlist()

    assert [x['asset_id'] for x in scheduler.assets] == original_order
    refreshed = next(x for x in scheduler.assets if x['asset_id'] == 'b')
    assert refreshed['duration'] == 999


@pytest.mark.django_db
def test_peek_next_asset_matches_without_advancing(
    restore_shuffle_setting: None,
) -> None:
    """peek_next_asset names exactly what get_next_asset will return,
    and never advances the rotation itself — it backs the dashboard's
    "Next:" legend, which must not eat slots."""
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    first_peek = scheduler.peek_next_asset()
    assert first_peek is not None
    first = scheduler.get_next_asset()
    assert first is not None
    assert first_peek['asset_id'] == first['asset_id']

    second_peek = scheduler.peek_next_asset()
    assert second_peek is not None
    assert second_peek['asset_id'] != first['asset_id']
    second = scheduler.get_next_asset()
    assert second is not None
    assert second_peek['asset_id'] == second['asset_id']

    # Repeated peeks are idempotent.
    assert scheduler.peek_next_asset() == scheduler.peek_next_asset()


@pytest.mark.django_db
def test_peek_next_asset_empty_playlist_is_none(
    restore_shuffle_setting: None,
) -> None:
    assert Scheduler().peek_next_asset() is None


# ---------------------------------------------------------------------------
# current_occurrence_id: which slot is on screen, for the Playing tab.


X_ID = str(ASSET_X['asset_id'])
Y_ID = str(ASSET_Y['asset_id'])


def _default_slot(asset_id: str) -> str:
    """The occurrence id of the asset's one slot in the Default
    playlist: for a top-level slot, the PlaylistItem's own id."""
    from anthias_server.app.models import PlaylistItem

    return str(PlaylistItem.objects.get(asset_id=asset_id).id)


@pytest.mark.django_db
def test_scheduler_starts_with_no_current_occurrence(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    assert scheduler.current_asset_id is None
    assert scheduler.current_occurrence_id is None


@pytest.mark.django_db
def test_get_next_asset_sets_current_occurrence_id(
    restore_shuffle_setting: None,
) -> None:
    """Each asset played from the playlist records its slot next to
    its asset id, and the two move together."""
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()

    first = scheduler.get_next_asset()
    assert first is not None
    assert scheduler.current_asset_id == Y_ID
    assert scheduler.current_occurrence_id == first['occurrence_id']
    assert scheduler.current_occurrence_id == _default_slot(Y_ID)

    second = scheduler.get_next_asset()
    assert second is not None
    assert scheduler.current_asset_id == X_ID
    assert scheduler.current_occurrence_id == _default_slot(X_ID)


@pytest.mark.django_db
def test_current_occurrence_id_tells_two_slots_of_one_asset_apart(
    restore_shuffle_setting: None,
) -> None:
    """The reason the slot is tracked at all: with Y, X, Y in the
    sequence, current_asset_id is the same for the first and third
    item and only the occurrence id says which one is on screen."""
    from anthias_server.app.models import PlaylistItem, get_default_playlist

    _create_assets([ASSET_X, ASSET_Y])
    first = _default_slot(Y_ID)
    again = PlaylistItem.objects.create(
        playlist=get_default_playlist(),
        asset_id=Y_ID,
        position=5,
    )
    scheduler = Scheduler()

    played = []
    for _ in range(3):
        scheduler.get_next_asset()
        played.append(
            (scheduler.current_asset_id, scheduler.current_occurrence_id)
        )

    assert played == [
        (Y_ID, first),
        (X_ID, _default_slot(X_ID)),
        (Y_ID, str(again.id)),
    ]


@pytest.mark.django_db
def test_current_occurrence_id_is_the_path_through_nested_playlists(
    restore_shuffle_setting: None,
) -> None:
    """Inside a playlist the id is the chain of slots from the root
    down, which is what lets the Playing tab outline the playlist
    rows above the asset too."""
    from anthias_server.app.models import (
        Playlist,
        PlaylistItem,
        get_default_playlist,
    )

    _create_assets([ASSET_X])
    PlaylistItem.objects.filter(asset_id=X_ID).delete()
    playlist = Playlist.objects.create(name='Lunch')
    outer = PlaylistItem.objects.create(
        playlist=get_default_playlist(), child_playlist=playlist, position=0
    )
    inner = PlaylistItem.objects.create(
        playlist=playlist, asset_id=X_ID, position=0
    )
    scheduler = Scheduler()

    scheduler.get_next_asset()

    assert scheduler.current_asset_id == X_ID
    assert scheduler.current_occurrence_id == f'{outer.id}/{inner.id}'


@pytest.mark.django_db
def test_current_occurrence_id_is_none_after_an_operator_jump(
    restore_shuffle_setting: None,
) -> None:
    """An asset the operator jumped to is fetched by id, not played
    from a slot, so there is no slot to report — and the one from the
    item before must not linger. The playlist picks up again after."""
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.get_next_asset()
    assert scheduler.current_occurrence_id == _default_slot(Y_ID)

    scheduler.extra_asset = Y_ID
    jumped = scheduler.get_next_asset()

    assert jumped is not None
    assert scheduler.current_asset_id == Y_ID
    assert scheduler.current_occurrence_id is None
    assert scheduler.extra_asset is None

    scheduler.get_next_asset()
    assert scheduler.current_asset_id == X_ID
    assert scheduler.current_occurrence_id == _default_slot(X_ID)


@pytest.mark.django_db
def test_jump_queued_from_the_playlist_reports_its_slot(
    restore_shuffle_setting: None,
) -> None:
    """A jump the viewer queued itself (touch to start) is taken from
    the active playlist when it plays, so it does have a slot."""
    _create_assets([ASSET_X, ASSET_Y])
    scheduler = Scheduler()
    scheduler.extra_asset = X_ID
    scheduler.extra_asset_from_playlist = True

    shown = scheduler.get_next_asset()

    assert shown is not None
    assert scheduler.current_asset_id == X_ID
    assert scheduler.current_occurrence_id == _default_slot(X_ID)


@pytest.mark.django_db
def test_current_occurrence_id_clears_when_nothing_is_left_to_play(
    restore_shuffle_setting: None,
) -> None:
    _create_assets([ASSET_X])
    scheduler = Scheduler()
    scheduler.get_next_asset()
    assert scheduler.current_occurrence_id == _default_slot(X_ID)

    Asset.objects.filter(asset_id=X_ID).update(is_enabled=False)
    scheduler.update_playlist()

    assert scheduler.get_next_asset() is None
    assert scheduler.current_asset_id is None
    assert scheduler.current_occurrence_id is None
