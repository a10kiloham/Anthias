"""Click-to-edit endpoints: single-field asset edits (name / duration /
loops) and per-slot playlist-item overrides, with the video 1× cap."""

from typing import Any
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from anthias_server.app.models import (
    DURATION_S_MAX,
    Asset,
    Playlist,
    PlaylistItem,
)


def _hx(client: Client, url: str, data: dict[str, Any]) -> Any:
    return client.post(url, data, headers={'HX-Request': 'true'})


def _make_asset(asset_id: str, **overrides: Any) -> Asset:
    now = timezone.now()
    payload: dict[str, Any] = {
        'asset_id': asset_id,
        'name': asset_id,
        'uri': f'https://example.com/{asset_id}.png',
        'mimetype': 'image',
        'duration': 10,
        'is_enabled': True,
        'start_date': now,
        'end_date': now,
    }
    payload.update(overrides)
    return Asset.objects.create(**payload)


def _inline_url(asset_id: str) -> str:
    return reverse(
        'anthias_app:assets_inline_update', kwargs={'asset_id': asset_id}
    )


@pytest.fixture(autouse=True)
def _mute_viewer_publish() -> Any:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.get_instance'
    ) as publisher:
        yield publisher


@pytest.mark.django_db
def test_inline_rename_from_the_schedule_table(client: Client) -> None:
    """Renaming edits the shared Asset, so every slot that schedules it
    shows the new name — the home form posts return=schedule and gets
    the asset-table partial back."""
    asset = _make_asset('a1')
    playlist = Playlist.objects.create(name='Lobby')
    PlaylistItem.objects.create(playlist=playlist, asset=asset, position=0)

    response = _hx(
        client,
        _inline_url('a1'),
        {'name': 'Lobby welcome', 'return': 'schedule'},
    )
    assert response.status_code == 200
    assert 'id="asset-table"' in response.content.decode()
    asset.refresh_from_db()
    assert asset.name == 'Lobby welcome'


@pytest.mark.django_db
def test_inline_rename_rejects_empty(client: Client) -> None:
    asset = _make_asset('a2')
    response = _hx(
        client, _inline_url('a2'), {'name': '  ', 'return': 'schedule'}
    )
    assert response.status_code == 200
    assert 'cannot be empty' in response.headers.get('HX-Trigger', '')
    asset.refresh_from_db()
    assert asset.name == 'a2'


@pytest.mark.django_db
def test_inline_video_duration_snaps_back_to_natural_length(
    client: Client,
) -> None:
    asset = _make_asset(
        'v1',
        mimetype='video',
        duration=30,
        metadata={'duration_seconds': 30},
    )
    response = _hx(
        client, _inline_url('v1'), {'duration': '999', 'return': 'schedule'}
    )
    assert response.status_code == 200
    assert 'own length' in response.headers.get('HX-Trigger', '')
    asset.refresh_from_db()
    assert asset.duration == 30

    # Shorter than natural is allowed.
    _hx(client, _inline_url('v1'), {'duration': '12', 'return': 'schedule'})
    asset.refresh_from_db()
    assert asset.duration == 12


@pytest.mark.django_db
def test_inline_duration_clamps_non_video_to_global_ceiling(
    client: Client,
) -> None:
    asset = _make_asset('i1')
    _hx(
        client,
        _inline_url('i1'),
        {'duration': str(DURATION_S_MAX * 10), 'return': 'schedule'},
    )
    asset.refresh_from_db()
    assert asset.duration == DURATION_S_MAX


@pytest.mark.django_db
def test_inline_loops_write_and_reset(client: Client) -> None:
    asset = _make_asset('l1')
    _hx(client, _inline_url('l1'), {'loops': '4', 'return': 'schedule'})
    asset.refresh_from_db()
    assert asset.metadata['loops'] == 4
    # Reset to 1 stores as an absent key, like the v2 serializer.
    _hx(client, _inline_url('l1'), {'loops': '1', 'return': 'schedule'})
    asset.refresh_from_db()
    assert 'loops' not in asset.metadata


@pytest.mark.django_db
def test_playlist_item_override_set_cap_and_clear(client: Client) -> None:
    asset = _make_asset(
        'v2',
        mimetype='video',
        duration=20,
        metadata={'duration_seconds': 20},
    )
    playlist = Playlist.objects.create(name='P')
    item = PlaylistItem.objects.create(
        playlist=playlist, asset=asset, position=0
    )
    url = reverse(
        'anthias_app:playlist_item_update',
        kwargs={'playlist_id': playlist.playlist_id, 'item_id': item.id},
    )

    # Set an override; the video cap applies to the slot too.
    response = _hx(client, url, {'duration': '999', 'loops': '5'})
    assert response.status_code == 200
    item.refresh_from_db()
    assert item.duration == 20
    assert item.loops == 5

    # Empty values clear back to "inherit from the asset".
    _hx(client, url, {'duration': '', 'loops': ''})
    item.refresh_from_db()
    assert item.duration is None
    assert item.loops is None


@pytest.mark.django_db
def test_playlist_item_update_unknown_slot(client: Client) -> None:
    playlist = Playlist.objects.create(name='P')
    url = reverse(
        'anthias_app:playlist_item_update',
        kwargs={'playlist_id': playlist.playlist_id, 'item_id': 424242},
    )
    response = _hx(client, url, {'duration': '5'})
    assert response.status_code == 200
    assert 'no longer exists' in response.headers.get('HX-Trigger', '')


@pytest.mark.django_db
def test_inline_empty_values_keep_current(client: Client) -> None:
    """A cleared number input saved by blur must not floor a video to
    1s or silently reset loops — empty means "keep what was there"."""
    asset = _make_asset(
        'v3',
        mimetype='video',
        duration=25,
        metadata={'duration_seconds': 25, 'loops': 3},
    )
    _hx(
        client,
        _inline_url('v3'),
        {'duration': '', 'loops': '', 'return': 'schedule'},
    )
    asset.refresh_from_db()
    assert asset.duration == 25
    assert asset.metadata['loops'] == 3
