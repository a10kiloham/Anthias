"""Row thumbnails: generation (lib.thumbnails), the celery task that
stamps ``metadata['thumb_at']``, the sweep, the internal refresh
endpoint the viewer calls at stream start, and the serve view."""

import asyncio
import shutil
import subprocess
from collections.abc import Iterator
from os import path
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from PIL import Image

import anthias_server.api.views.v2 as v2_module
from anthias_common.internal_auth import (
    INTERNAL_AUTH_HEADER,
    internal_auth_token,
)
from anthias_server.app.models import Asset
from anthias_server.celery_tasks import (
    asset_thumbnail_attempt_key,
    asset_thumbnail_queue_key,
    generate_asset_thumbnail,
    sweep_missing_thumbnails,
)
from anthias_server.lib import thumbnails
from anthias_server.settings import settings as anthias_settings

HAVE_FFMPEG = shutil.which('ffmpeg') is not None


def _make(**kwargs: object) -> Asset:
    defaults: dict[str, object] = {
        'asset_id': 'thumb1',
        'name': 'thumb1',
        'uri': 'https://example.com/x.png',
        'mimetype': 'image',
        'duration': 10,
        'is_enabled': True,
    }
    defaults.update(kwargs)
    return Asset.objects.create(**defaults)


def _write_local_image(name: str = 'pic.png') -> str:
    local = path.join(anthias_settings['assetdir'], name)
    Image.new('RGB', (1600, 900), (200, 40, 40)).save(local)
    return local


# --- lib.thumbnails ---------------------------------------------------


@pytest.mark.django_db
def test_generate_downscales_a_local_image() -> None:
    asset = _make(uri=_write_local_image())
    assert thumbnails.generate(asset) is True
    with Image.open(thumbnails.thumbnail_path(asset.asset_id)) as thumb:
        assert thumb.width == thumbnails.THUMBNAIL_MAX_WIDTH
        assert thumb.format == 'JPEG'


@pytest.mark.django_db
def test_generate_skips_webpages_and_unsafe_sources(tmp_path: object) -> None:
    webpage = _make(asset_id='w1', mimetype='webpage')
    assert thumbnails.generate(webpage) is False
    # A local path outside the assets dir must never reach a decoder.
    outside = _make(asset_id='w2', uri='/etc/hostname')
    assert thumbnails.generate(outside) is False
    weird = _make(asset_id='w3', uri='ftp://example.com/x.mp4')
    assert thumbnails.generate(weird) is False
    assert not thumbnails.has_thumbnail('w1')
    assert not thumbnails.has_thumbnail('w2')
    assert not thumbnails.has_thumbnail('w3')


@pytest.mark.django_db
@pytest.mark.skipif(not HAVE_FFMPEG, reason='ffmpeg not installed')
def test_generate_grabs_a_frame_from_a_local_video() -> None:
    local = path.join(anthias_settings['assetdir'], 'clip.mp4')
    subprocess.run(
        [
            'ffmpeg',
            '-loglevel',
            'error',
            '-f',
            'lavfi',
            '-i',
            'testsrc=size=640x360:rate=10:duration=2',
            '-pix_fmt',
            'yuv420p',
            local,
        ],
        check=True,
        timeout=60,
    )
    asset = _make(asset_id='v1', uri=local, mimetype='video')
    assert thumbnails.generate(asset) is True
    with Image.open(thumbnails.thumbnail_path('v1')) as thumb:
        assert thumb.width == thumbnails.THUMBNAIL_MAX_WIDTH


@pytest.mark.django_db
def test_generate_failure_leaves_no_file() -> None:
    """An unreachable stream (here: the grab helper failing) is quiet —
    False back, no file, old thumbnail (none) untouched."""
    asset = _make(
        asset_id='s1', uri='rtsp://127.0.0.1:1/none', mimetype='streaming'
    )
    with mock.patch.object(thumbnails, 'grab_video_frame', return_value=None):
        assert thumbnails.generate(asset) is False
    assert not thumbnails.has_thumbnail('s1')


# --- the celery task --------------------------------------------------


@pytest.mark.django_db
def test_task_stamps_thumb_at_and_notifies() -> None:
    asset = _make(uri=_write_local_image())
    with mock.patch(
        'anthias_server.app.consumers.notify_asset_update'
    ) as notify:
        generate_asset_thumbnail(asset.asset_id)
    asset.refresh_from_db()
    assert isinstance(asset.metadata.get('thumb_at'), int)
    assert thumbnails.has_thumbnail(asset.asset_id)
    notify.assert_called_once_with(asset.asset_id)


@pytest.mark.django_db
def test_task_backfills_natural_length_for_local_videos() -> None:
    """A pre-thumbnail-era local video gets ``duration_seconds``
    stamped by the task, so the 1× duration cap starts applying to it
    (Asset.natural_duration_s / clamp_duration_for)."""
    from datetime import timedelta

    local = path.join(anthias_settings['assetdir'], 'old.mp4')
    with open(local, 'wb') as handle:
        handle.write(b'not really a video')
    asset = _make(asset_id='v2', uri=local, mimetype='video', duration=42)
    with (
        mock.patch(
            'anthias_server.celery_tasks.get_video_duration',
            return_value=timedelta(seconds=42),
        ),
        mock.patch.object(thumbnails, 'generate', return_value=False),
    ):
        generate_asset_thumbnail('v2')
    asset.refresh_from_db()
    assert asset.metadata['duration_seconds'] == 42
    assert asset.natural_duration_s() == 42
    assert asset.clamp_duration_for(500) == 42
    assert asset.clamp_duration_for(7) == 7
    assert asset.clamp_duration_for(0) == 1


@pytest.mark.django_db
def test_task_missing_asset_is_a_noop() -> None:
    generate_asset_thumbnail('gone')  # must not raise


# --- the sweep --------------------------------------------------------


@pytest.mark.django_db
def test_sweep_enqueues_only_assets_without_thumbnails() -> None:
    done = _make(asset_id='done', uri=_write_local_image('done.png'))
    assert thumbnails.generate(done) is True
    _make(asset_id='todo', uri=_write_local_image('todo.png'))
    _make(asset_id='web', mimetype='webpage')
    _make(asset_id='busy', uri='https://example.com', is_processing=True)
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        sweep_missing_thumbnails()
    assert [call.args[0] for call in delay.call_args_list] == ['todo']
    # The attempt gate holds: a second sweep inside the retry window
    # enqueues nothing even though the thumbnail still doesn't exist.
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        sweep_missing_thumbnails()
    delay.assert_not_called()


@pytest.mark.django_db
def test_sweep_picks_up_video_missing_natural_length() -> None:
    """A video that already has its thumbnail but no recorded natural
    length still gets one task, so the 1× cap can be backfilled."""
    local = path.join(anthias_settings['assetdir'], 'nat.mp4')
    with open(local, 'wb') as handle:
        handle.write(b'x')
    asset = _make(asset_id='nat', uri=local, mimetype='video')
    # Fake an existing thumbnail file.
    thumbnails_dir = thumbnails.thumbnail_dir()
    import os

    os.makedirs(thumbnails_dir, exist_ok=True)
    with open(thumbnails.thumbnail_path('nat'), 'wb') as handle:
        handle.write(b'jpg')
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        sweep_missing_thumbnails()
    delay.assert_called_once_with('nat')
    assert asset.natural_duration_s() is None


# --- the internal refresh endpoint ------------------------------------


@pytest.fixture(autouse=True)
def internal_auth_secret() -> Iterator[None]:
    original_secret = anthias_settings.get('django_secret_key', '')
    anthias_settings['django_secret_key'] = 'test-internal-secret'
    try:
        yield
    finally:
        anthias_settings['django_secret_key'] = original_secret


def _auth_headers() -> dict[str, str]:
    return {INTERNAL_AUTH_HEADER: internal_auth_token(anthias_settings)}


@pytest.mark.django_db
def test_refresh_endpoint_requires_internal_token() -> None:
    _make()
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        response = Client().post('/api/v2/assets/thumb1/thumbnail')
    assert response.status_code == 403
    delay.assert_not_called()


@pytest.mark.django_db
def test_refresh_endpoint_404_for_unknown_asset() -> None:
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        response = Client().post(
            '/api/v2/assets/nope/thumbnail', headers=_auth_headers()
        )
    assert response.status_code == 404
    delay.assert_not_called()


@pytest.mark.django_db
def test_refresh_endpoint_enqueues_and_debounces() -> None:
    """Two play-starts of the same stream inside the debounce window
    enqueue exactly one grab — a short-slotted stream looping quickly
    can't hammer the camera."""
    _make()
    with mock.patch(
        'anthias_server.celery_tasks.generate_asset_thumbnail.delay'
    ) as delay:
        first = Client().post(
            '/api/v2/assets/thumb1/thumbnail', headers=_auth_headers()
        )
        second = Client().post(
            '/api/v2/assets/thumb1/thumbnail', headers=_auth_headers()
        )
    assert first.status_code == 202
    assert second.status_code == 202
    assert delay.call_count == 1
    assert v2_module.r.get(asset_thumbnail_queue_key('thumb1')) is not None


# --- the serve view ---------------------------------------------------


@pytest.mark.django_db
def test_serve_view_404_until_generated_then_cached(client: Client) -> None:
    # Unique id: the isolated assetdir (and so the thumbnail dir) is
    # shared across this file's tests, and 'thumb1' already has one.
    asset = _make(asset_id='serve1', uri=_write_local_image('serve1.png'))
    url = reverse(
        'anthias_app:assets_thumbnail', kwargs={'asset_id': asset.asset_id}
    )
    assert client.get(url).status_code == 404
    assert thumbnails.generate(asset) is True
    response = client.get(url)
    assert response.status_code == 200
    assert response['Cache-Control'] == 'private, max-age=31536000, immutable'

    async def drain() -> bytes:
        return b''.join(
            [part async for part in response.streaming_content]  # type: ignore[attr-defined]
        )

    body = asyncio.run(drain())
    assert body[:3] == b'\xff\xd8\xff'  # JPEG magic


@pytest.mark.django_db
def test_sweep_attempt_key_name_is_distinct() -> None:
    """The sweep gate and the endpoint debounce are different keys with
    different jobs; a play-start refresh must not be blocked by the
    sweep having tried recently."""
    assert asset_thumbnail_attempt_key('x') != asset_thumbnail_queue_key('x')
