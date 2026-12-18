import json
import logging
from typing import Any

from dateutil import parser as date_parser
from rest_framework import status
from rest_framework.exceptions import ParseError
from rest_framework.response import Response
from rest_framework.views import exception_handler

from anthias_common.remote_video import dispatch_remote_video_download
from anthias_common.youtube import dispatch_download
from anthias_server.app.models import (
    Asset,
    mirror_play_order_to_default_playlist,
)
from anthias_server.processing import dispatch_pending_normalize
from anthias_server.settings import ViewerPublisher

logger = logging.getLogger(__name__)


def update_asset(asset: dict[str, Any], data: dict[str, Any]) -> None:
    for key, value in list(data.items()):
        if (
            key in ['asset_id', 'is_processing', 'mimetype', 'uri']
            or key not in asset
        ):
            continue

        if key in ['start_date', 'end_date']:
            value = date_parser.parse(value).replace(tzinfo=None)

        if key in [
            'play_order',
            'skip_asset_check',
            'is_enabled',
            'is_active',
            'nocache',
        ]:
            value = int(value)

        if key == 'duration':
            if 'video' not in asset['mimetype']:
                continue
            value = int(value)

        asset.update({key: value})


def custom_exception_handler(
    exc: Exception, context: dict[str, Any]
) -> Response:
    response = exception_handler(exc, context)
    if response is not None:
        # Use DRF's default response (correct 4xx status, structured body)
        # for known exception types like ValidationError / NotFound / etc.
        return response

    return Response(
        {'error': str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
    )


def persist_new_asset(serializer: Any) -> Asset:
    """Persist a validated Create*Serializer into an ``Asset`` and fire
    the deferred pipelines it flagged, then splice the row into the
    active play ordering.

    Extracted from ``AssetListViewV2.post`` so the v2 create endpoint and
    the content importer (``lib.integrations``) create assets through one
    code path: the YouTube / remote-video download hand-off, the
    image/video normalise dispatch, the post-create ``metadata`` apply
    and the active-ordering insert must stay identical for both, or an
    imported asset would behave subtly differently from an uploaded one.

    Expects an already-validated serializer (``is_valid()`` called) that
    mixes in ``CreateAssetSerializerMixin`` — the ``_pending_*`` hand-off
    attributes are read here.
    """
    active_asset_ids = get_active_asset_ids()
    asset = Asset.objects.create(**serializer.data)

    # Apply ``metadata`` (set by the create serializer's validate() when
    # the operator passes ``refresh_interval_s``). It lives in
    # ``validated_data`` rather than ``serializer.data`` because
    # ``metadata`` isn't a declared field on the create serializer —
    # surfacing it as one would open the upload-pipeline-owned bag
    # (original_ext, transcoded, error_message) for arbitrary writes.
    post_create_metadata = serializer.validated_data.get('metadata')
    if post_create_metadata:
        existing = dict(asset.metadata or {})
        existing.update(post_create_metadata)
        asset.metadata = existing
        asset.save(update_fields=['metadata'])
    if serializer.validated_data.get('touch_home'):
        # Touch to start: through the helper, which clears any other
        # home asset first (the DB allows only one).
        from anthias_server.app.models import set_touch_home

        set_touch_home(asset, True)
    asset.refresh_from_db()

    # Kick off any out-of-band work the serializer flagged. The row is
    # already persisted with is_processing=True where relevant; the task
    # fills in the file/duration and clears the flag.
    if serializer._pending_youtube_uri:
        dispatch_download(asset.asset_id, serializer._pending_youtube_uri)
    if serializer._pending_remote_video_uri:
        dispatch_remote_video_download(
            asset.asset_id, serializer._pending_remote_video_uri
        )
    dispatch_pending_normalize(serializer, asset.asset_id)

    if asset.is_active():
        active_asset_ids.insert(asset.play_order, asset.asset_id)
    save_active_assets_ordering(active_asset_ids)
    asset.refresh_from_db()
    if not asset.is_processing:
        # Rows that skip the normalize pipeline (streams, remote
        # images/videos, webpages — the latter a cheap no-op) get their
        # row thumbnail queued here; processing rows get it when the
        # pipeline finishes. Best-effort: the hourly sweep backfills.
        try:
            from anthias_server.celery_tasks import generate_asset_thumbnail

            generate_asset_thumbnail.delay(asset.asset_id)
        except Exception:
            logger.exception(
                'thumbnail dispatch failed for %s', asset.asset_id
            )
    return asset


def get_active_asset_ids() -> list[str]:
    enabled_assets = Asset.objects.filter(is_enabled=True).order_by(
        'play_order'
    )
    return [asset.asset_id for asset in enabled_assets if asset.is_active()]


def save_active_assets_ordering(active_asset_ids: list[str]) -> None:
    """Persist a flat active-asset ordering.

    Two writes, kept in lockstep:

    - ``Asset.play_order`` — the legacy per-asset column every
      v1/v1.1/v1.2/v2 serializer still reports, and the tiebreak for
      assets outside any playlist.
    - The **Default playlist's** item positions — where the playlist
      evaluators actually read order from. The flat reorder surfaces
      (home-page drag, ``POST /assets/order``) predate playlists and
      carry bare asset ids, so their scope is pinned to the Default
      playlist: items whose asset is listed are permuted among their
      existing position slots, and everything else (disabled assets'
      items, nested-playlist items, other playlists) stays where it
      is. Reordering a named playlist goes through the v2 playlist
      endpoints instead.
    """
    for i, asset_id in enumerate(active_asset_ids):
        Asset.objects.filter(asset_id=asset_id).update(play_order=i)

    mirror_play_order_to_default_playlist()


def finalize_asset_update(asset: Asset) -> None:
    """Post-save housekeeping shared by v1_2/v2 ``AssetView.update``.

    Reorders the active-asset list around the just-saved row's new
    activeness (an edit can flip is_enabled, push the row out of its
    date range, or trip its play_days / play_time window) and wakes
    the viewer so it can skip past the asset if it's still on screen
    but no longer active (issue #2430).
    """
    active_asset_ids = get_active_asset_ids()
    asset.refresh_from_db()

    try:
        active_asset_ids.remove(asset.asset_id)
    except ValueError:
        pass

    if asset.is_active():
        active_asset_ids.insert(asset.play_order, asset.asset_id)

    save_active_assets_ordering(active_asset_ids)
    asset.refresh_from_db()

    ViewerPublisher.get_instance().send_to_viewer('reload')


def parse_request(request: Any) -> Any:
    """The asset JSON from a v1 / v1.1 request.

    Either the raw body is the JSON, or (the historical form) a ``model``
    form field holds it. A body that is neither is the client's mistake
    and answers a 400 via DRF's ``ParseError``, not a 500 from the
    ``KeyError`` / ``JSONDecodeError`` underneath.
    """
    # For backward compatibility
    try:
        return json.loads(request.data)
    except (TypeError, ValueError):
        pass
    try:
        return json.loads(request.data['model'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ParseError(
            'Expected the asset as JSON, or in a "model" form field.'
        ) from exc
