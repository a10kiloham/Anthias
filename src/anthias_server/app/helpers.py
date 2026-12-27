import logging
import uuid
from os import getenv, path, remove
from typing import Any

import yaml
from django.conf import settings as django_settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils import timezone

from anthias_common.paths import is_within
from anthias_common.utils import get_video_duration
from anthias_server.app.models import (
    MAX_PLAYLIST_DEPTH,
    Asset,
    Playlist,
    PlaylistItem,
    get_default_playlist,
    playlist_is_self_or_ancestor,
)
from anthias_server.app.page_context import navbar as _navbar_context
from anthias_server.settings import ViewerPublisher, settings

logger = logging.getLogger(__name__)


def template(
    request: HttpRequest,
    template_name: str,
    context: dict[str, Any],
) -> HttpResponse:
    """
    This is a helper function that is used to render a template
    with some global context. This is used to avoid having to
    repeat code in other views.
    """

    context['date_format'] = settings['date_format']
    context['default_duration'] = settings['default_duration']
    context['default_streaming_duration'] = settings[
        'default_streaming_duration'
    ]
    context['template_settings'] = {
        'imports': [
            'from anthias_common.utils import template_handle_unicode'
        ],
        'default_filters': ['template_handle_unicode'],
    }
    context['use_24_hour_clock'] = settings['use_24_hour_clock']
    # Store-catalog index URL for the Add → Apps tab (read client-side
    # off a <meta> tag). Sourced from Django settings so it stays
    # env-overridable in one place.
    context['app_store_index_url'] = django_settings.APP_STORE_INDEX_URL
    # Chunk size for large uploads, read client-side off a <meta> tag.
    context['upload_chunk_size_mb'] = django_settings.UPLOAD_CHUNK_SIZE_MB
    # Navbar needs is_balena / up_to_date / player_name on every page.
    context.update(_navbar_context())

    return render(request, template_name, context)


def prepare_default_asset(**kwargs: Any) -> dict[str, Any] | None:
    if kwargs['mimetype'] not in ['image', 'video', 'webpage']:
        return None

    asset_id = f'default_{uuid.uuid4().hex}'
    if 'video' == kwargs['mimetype']:
        video_duration = get_video_duration(kwargs['uri'])
        if video_duration is None:
            raise ValueError(
                f'Could not determine duration of video {kwargs["uri"]!r}'
            )
        duration = int(video_duration.total_seconds())
    else:
        duration = kwargs['duration']

    return {
        'asset_id': asset_id,
        'duration': duration,
        'end_date': kwargs['end_date'],
        'is_enabled': True,
        'is_processing': 0,
        'mimetype': kwargs['mimetype'],
        'name': kwargs['name'],
        'nocache': 0,
        'play_order': 0,
        'skip_asset_check': 0,
        'start_date': kwargs['start_date'],
        'uri': kwargs['uri'],
    }


def add_default_assets() -> None:
    settings.load()

    datetime_now = timezone.now()
    default_asset_settings = {
        'start_date': datetime_now,
        'end_date': datetime_now.replace(year=datetime_now.year + 6),
        'duration': settings['default_duration'],
    }

    default_assets_yaml = path.join(
        getenv('HOME') or '',
        '.anthias/default_assets.yml',
    )

    with open(default_assets_yaml, 'r') as yaml_file:
        default_assets = yaml.safe_load(yaml_file).get('assets')

        for default_asset in default_assets:
            default_asset_settings.update(
                {
                    'name': default_asset.get('name'),
                    'uri': default_asset.get('uri'),
                    'mimetype': default_asset.get('mimetype'),
                }
            )
            asset = prepare_default_asset(**default_asset_settings)

            if asset:
                Asset.objects.create(**asset)


def remove_default_assets() -> None:
    settings.load()

    for asset in Asset.objects.all():
        if asset.asset_id.startswith('default_'):
            asset.delete()


class AssetDuplicationError(Exception):
    """Raised when an asset can't be scheduled again (still
    processing)."""


def schedule_asset_occurrence(asset: Asset) -> PlaylistItem:
    """Add another occurrence of ``asset`` to the Default playlist,
    directly after the asset's last occurrence there (appended at the
    end if it has none), and return the new item.

    Supersedes the pre-playlist ``duplicate_asset()`` row clone: back
    then the ``Asset`` row *was* the playlist slot, so scheduling the
    same media twice meant cloning the row and hardlinking its file.
    With first-class playlists the same asset can hold any number of
    slots, so "duplicate" is now just another ``PlaylistItem`` — zero
    file duplication, no hardlink/orphan-sweep machinery, and edits to
    the asset apply to every occurrence at once.

    Shared by the v2 API duplicate endpoint and the HTML row action.
    """
    if asset.is_processing:
        raise AssetDuplicationError('Asset is still processing')

    default = get_default_playlist()
    items = list(default.items.order_by('position', 'id'))
    last_occurrence_index = None
    for index, item in enumerate(items):
        if item.asset_id == asset.asset_id:
            last_occurrence_index = index
    insert_at = (
        last_occurrence_index + 1
        if last_occurrence_index is not None
        else len(items)
    )

    # Renumber around the insertion point rather than shifting with an
    # F() expression: mirror-seeded positions can carry ties, and a
    # blind +1 shift on a tie would leave the new item's ordering to
    # the id tiebreak instead of "directly after the source".
    new_item = PlaylistItem.objects.create(
        playlist=default, asset=asset, position=insert_at
    )
    changed = []
    for index, item in enumerate(items):
        target = index if index < insert_at else index + 1
        if item.position != target:
            item.position = target
            changed.append(item)
    if changed:
        PlaylistItem.objects.bulk_update(changed, ['position'])

    # Wake the viewer so the new occurrence joins the rotation now
    # rather than on the next DB-mtime poll.
    ViewerPublisher.get_instance().send_to_viewer('reload')

    return new_item


def delete_asset_with_file(asset: Asset, *, nudge_viewer: bool = True) -> None:
    """Delete an ``Asset`` row, remove its on-disk file (if owned), and
    nudge the viewer to advance past it.

    Shared by the v1/v1.1/v1.2/v2 API delete endpoint and the HTML form
    delete route on the home page. Both must behave identically — GH
    #2908 was the case where the UI form-post handler dropped the row
    but left the binary in ``settings['assetdir']`` indefinitely.

    File removal is gated on ``asset.uri`` starting with
    ``settings['assetdir']`` so rows whose URI is a remote URL
    (webpage, RTSP, streaming video) are left untouched. Failures are
    logged and swallowed: the row is the operator's source of truth,
    and a stray file is eventually cleaned up by the periodic
    ``cleanup()`` orphan sweep — letting an unlink error block the DB
    delete would leave the operator unable to remove the row at all.

    ``nudge_viewer=False`` skips the per-row viewer reload so a bulk
    delete can fire a single reload after the whole batch instead of
    spamming the pub/sub channel once per asset (#3046).

    **Row first, then the file.** The reverse order leaves a window
    where the row is still live and ``Asset.uri`` points at nothing,
    and an in-flight normalisation task landing in that window raises
    ``FileNotFoundError`` on an asset the operator has already deleted
    (Sentry ANTHIAS-1G). Dropping the row first means the task's
    ``processing._row_or_none`` guard — or, once the task is past it,
    ``processing._run_unless_deleted`` — sees the deletion and no-ops
    instead. It also matches
    what this function already documents: the row is the operator's
    source of truth, and a file left behind by a failed unlink is
    swept by the periodic ``cleanup()`` orphan pass.
    """
    asset.delete()

    # ``delete()`` clears only the pk; the instance keeps its field
    # values, so ``asset.uri`` still reads the path we just dropped the
    # row for.
    # Confined, not prefix-tested: a row restored from a backup could
    # carry `<assetdir>/../<anything>`, which starts with the asset dir
    # and names a file outside it.
    if asset.uri and is_within(settings['assetdir'], asset.uri):
        try:
            remove(asset.uri)
        except OSError as exc:
            logger.warning(
                'Failed to remove asset file %s: %s', asset.uri, exc
            )

    # Wake the viewer so it skips a now-deleted asset that's still on
    # screen instead of finishing its remaining ``duration`` (#2430).
    # The viewer's reload handler checks whether the currently-shown
    # asset is still active and advances if not.
    if nudge_viewer:
        ViewerPublisher.get_instance().send_to_viewer('reload')


def reorder_playlist_items(playlist: Playlist, ordered_ids: list[int]) -> None:
    """Persist an item ordering for one playlist.

    ``ordered_ids`` is the desired order; every id must belong to this
    playlist (ValueError otherwise). Items not listed keep their
    relative order after the listed ones — so a partial list (e.g. a
    tbody that only contains asset rows) can't silently drop slots.
    Shared by the v2 ``POST /v2/playlists/<id>/order`` endpoint and
    the /playlists drag-reorder form endpoint.
    """
    items = {item.id: item for item in playlist.items.all()}
    unknown = [i for i in ordered_ids if i not in items]
    if unknown:
        raise ValueError(f'Unknown item ids for this playlist: {unknown}')

    remainder = [item for item in items.values() if item.id not in ordered_ids]
    reordered = [items[i] for i in ordered_ids] + sorted(
        remainder, key=lambda item: (item.position, item.id)
    )
    changed = []
    for position, item in enumerate(reordered):
        if item.position != position:
            item.position = position
            changed.append(item)
    if changed:
        PlaylistItem.objects.bulk_update(changed, ['position'])


# How deep the Assets page lets playlists nest: Enabled (the Default
# playlist, level 1) holds playlists (level 2), a playlist holds
# sub-playlists (level 3), and a sub-playlist holds assets only: one
# level of playlist inside playlist, which an operator can still read
# on the page. The evaluator and the API accept more
# (MAX_PLAYLIST_DEPTH); a deeper tree made there still renders, plays
# and can be taken apart here.
SUB_PLAYLIST_LEVEL = 3


def _playlist_level(playlist: Playlist) -> int:
    """How many playlists deep ``playlist`` sits, the root being 1."""
    level = 1
    node = playlist
    for _ in range(MAX_PLAYLIST_DEPTH + 1):
        parent_item = getattr(node, 'parent_item', None)
        if parent_item is None:
            return level
        node = parent_item.playlist
        level += 1
    return level


def _playlist_height(
    playlist: Playlist, budget: int = MAX_PLAYLIST_DEPTH
) -> int:
    """Levels in the subtree under ``playlist``, itself included."""
    if budget <= 0:
        return 1
    children = [
        item.child_playlist
        for item in playlist.items.select_related('child_playlist')
        if item.child_playlist is not None
    ]
    return 1 + max(
        (_playlist_height(child, budget - 1) for child in children),
        default=0,
    )


def _sync_play_order_from_default() -> None:
    """Make ``Asset.play_order`` follow the Default playlist's item
    order. The mirror in ``models`` re-sorts Default's asset items by
    ``play_order`` on every asset save, so an order set on the
    Assets page has to be written back or the next save undoes it.
    ``update()`` on purpose: no signals, no re-entry into the mirror.
    """
    seen: set[str] = set()
    order = 0
    for asset_id in (
        get_default_playlist()
        .items.filter(asset__isnull=False)
        .order_by('position', 'id')
        .values_list('asset_id', flat=True)
    ):
        if asset_id in seen:
            continue
        seen.add(asset_id)
        Asset.objects.filter(asset_id=asset_id).update(play_order=order)
        order += 1


def _renumber(playlist: Playlist, sequence: list[PlaylistItem]) -> None:
    changed = []
    for position, item in enumerate(sequence):
        if item.position != position:
            item.position = position
            changed.append(item)
    if changed:
        PlaylistItem.objects.bulk_update(changed, ['position'])
    if playlist.is_default:
        _sync_play_order_from_default()


def set_shuffle(playlist: Playlist, on: bool) -> None:
    """Switch a list's shuffle on or off.

    A playlist keeps its own switch. The Default playlist (Enabled)
    has none of its own: its switch is the device's
    ``shuffle_playlist`` setting (``playlist_eval.shuffles``), so this
    and Settings and ``/api/v2/device_settings`` all move the same one.
    """
    if playlist.is_default:
        # Same order as the device-settings API: pick up a change made
        # to anthias.conf from outside before writing it back whole.
        settings.load()
        settings['shuffle_playlist'] = on
        settings.save()
    else:
        playlist.shuffle = on
        playlist.save(update_fields=['shuffle'])


def nesting_refusal(child: Playlist, target: Playlist) -> str | None:
    """Why ``child`` may not be put inside ``target``, or None.

    Playlists nest one level deep (``SUB_PLAYLIST_LEVEL``): a
    sub-playlist holds assets only, and a playlist that holds one
    cannot itself go inside another. Enabled takes any playlist.
    """
    level = _playlist_level(target)
    if level <= 1:
        return None
    if level >= SUB_PLAYLIST_LEVEL:
        return (
            f'“{target.name}” is inside a playlist, so it cannot hold '
            'another playlist'
        )
    if _playlist_height(child) > 1:
        return (
            f'“{child.name}” holds a playlist, so it cannot go inside '
            'another one'
        )
    return None


def place_playlist_items(
    item_ids: list[int],
    target: Playlist,
    *,
    before_item_id: int | None = None,
    copy: bool = False,
) -> tuple[int, list[str]]:
    """Move (or copy) playlist items into ``target``.

    The items land together, in the order given, before the item
    ``before_item_id`` of ``target`` or at its end. One call covers a
    reorder inside a playlist, a move between playlists and nesting a
    playlist, so drag and drop and the bulk actions share one path.

    A copy is another occurrence of the same asset: no file is cloned.
    Playlists have one parent, so a playlist row can be moved but not
    copied, and it is refused where it would sit inside itself or
    more than one level deep (``SUB_PLAYLIST_LEVEL``): not inside a
    sub-playlist, and not inside any playlist while it holds one
    itself. Reordering it where it is, and moving it up into Enabled,
    are always allowed. Returns how many items were placed and one
    sentence for each item that was skipped.
    """
    found = {
        item.id: item
        for item in PlaylistItem.objects.filter(
            id__in=item_ids
        ).select_related('asset', 'child_playlist', 'playlist')
    }
    skipped: list[str] = []
    accepted: list[PlaylistItem] = []
    for item_id in dict.fromkeys(item_ids):
        item = found.get(item_id)
        if item is None:
            continue
        child = item.child_playlist
        if child is not None:
            if copy:
                skipped.append(
                    f'“{child.name}” is a playlist: it can be moved, '
                    'not copied'
                )
                continue
            if playlist_is_self_or_ancestor(child, target):
                skipped.append(f'“{child.name}” cannot go inside itself')
                continue
            # Reordering a playlist where it already is never makes
            # the tree deeper, so it is not checked.
            refusal = (
                nesting_refusal(child, target)
                if item.playlist_id != target.playlist_id
                else None
            )
            if refusal:
                skipped.append(refusal)
                continue
        accepted.append(item)
    if not accepted:
        return 0, skipped

    with transaction.atomic():
        if copy:
            placed = [
                PlaylistItem(
                    playlist=target,
                    asset=item.asset,
                    position=0,
                    duration=item.duration,
                    loops=item.loops,
                )
                for item in accepted
            ]
            for new_item in placed:
                new_item.save()
            moving: set[int] = set()
        else:
            placed = accepted
            moving = {item.id for item in accepted}
            sources = {item.playlist_id: item.playlist for item in accepted}
            PlaylistItem.objects.filter(id__in=moving).update(playlist=target)
            for item in placed:
                item.playlist = target
            # A playlist dropped into Enabled, or into another
            # playlist, is one the operator wants played there.
            Playlist.objects.filter(
                playlist_id__in=[
                    item.child_playlist_id
                    for item in placed
                    if item.child_playlist_id is not None
                ],
                is_enabled=False,
            ).update(is_enabled=True)
        placed_ids = {item.id for item in placed}
        rest = [
            item
            for item in target.items.order_by('position', 'id')
            if item.id not in placed_ids
        ]
        index = next(
            (i for i, item in enumerate(rest) if item.id == before_item_id),
            len(rest),
        )
        _renumber(target, rest[:index] + placed + rest[index:])
        if not copy:
            for source in sources.values():
                if source.playlist_id != target.playlist_id:
                    _renumber(
                        source,
                        list(source.items.order_by('position', 'id')),
                    )
    return len(placed), skipped


def duplicate_playlist_items(item_ids: list[int]) -> tuple[int, list[str]]:
    """Give each asset item another occurrence directly after itself,
    in its own playlist. Playlist rows are skipped (one parent each).
    """
    items = list(
        PlaylistItem.objects.filter(id__in=item_ids).select_related(
            'asset', 'child_playlist', 'playlist'
        )
    )
    skipped = [
        f'“{item.child_playlist.name}” is a playlist: it cannot be duplicated'
        for item in items
        if item.child_playlist is not None
    ]
    wanted = {item.id for item in items if item.asset is not None}
    if not wanted:
        return 0, skipped
    with transaction.atomic():
        for playlist in {
            item.playlist_id: item.playlist for item in items
        }.values():
            sequence: list[PlaylistItem] = []
            for item in playlist.items.order_by('position', 'id'):
                sequence.append(item)
                if item.id in wanted:
                    sequence.append(
                        PlaylistItem.objects.create(
                            playlist=playlist,
                            asset=item.asset,
                            position=item.position,
                            duration=item.duration,
                            loops=item.loops,
                        )
                    )
            _renumber(playlist, sequence)
    return len(wanted), skipped


def _switch_on(asset_ids: list[str]) -> None:
    """The Assets page gave these assets a slot: they play.

    On that page an asset is enabled by holding a slot, in Enabled or
    in a playlist; there is no separate switch. ``is_enabled`` (which
    the evaluator and every API version still read) follows. Only the
    web UI's own paths call this: an API client that adds an item
    keeps the API's rule, where the flag is the client's to set.
    ``update()`` on purpose: no Asset signal, so no slot is added
    behind the caller's back.
    """
    Asset.objects.filter(asset_id__in=asset_ids, is_enabled=False).update(
        is_enabled=True
    )


def switch_off_unscheduled(asset_ids: list[str]) -> None:
    """The Assets page took slots away: an asset left with none is
    off. Without this it would stay ``is_enabled`` with nowhere to
    play, and the API would report it as enabled."""
    scheduled = set(
        PlaylistItem.objects.filter(asset_id__in=asset_ids).values_list(
            'asset_id', flat=True
        )
    )
    Asset.objects.filter(
        asset_id__in=[i for i in asset_ids if i not in scheduled],
        is_enabled=True,
    ).update(is_enabled=False)


def add_assets_to_playlist(
    asset_ids: list[str],
    target: Playlist,
    *,
    before_item_id: int | None = None,
) -> tuple[int, list[str]]:
    """Give each asset a new slot in ``target``.

    The slots land together, in the order given, before the item
    ``before_item_id`` or at the end. An asset already in ``target``
    simply gains another slot: that is how the same file plays twice.

    An asset that is still processing, or whose processing failed, is
    left out: a slot switches the asset on, and neither has a file the
    screen can play yet. Ids that match nothing are ignored. Returns
    how many slots were created and one sentence for each asset that
    was left out.
    """
    by_id = {
        asset.asset_id: asset
        for asset in Asset.objects.filter(asset_id__in=asset_ids)
    }
    wanted: list[Asset] = []
    skipped: list[str] = []
    for asset_id in asset_ids:
        asset = by_id.get(asset_id)
        if asset is None:
            continue
        name = asset.name or 'An asset'
        metadata = asset.metadata if isinstance(asset.metadata, dict) else {}
        if asset.is_processing:
            skipped.append(f'“{name}” is still processing')
        elif metadata.get('error_message'):
            skipped.append(f'“{name}” failed to process: open it to see why')
        else:
            wanted.append(asset)
    if not wanted:
        return 0, skipped
    with transaction.atomic():
        rest = list(target.items.order_by('position', 'id'))
        placed = [
            PlaylistItem.objects.create(
                playlist=target, asset=asset, position=0
            )
            for asset in wanted
        ]
        index = next(
            (i for i, item in enumerate(rest) if item.id == before_item_id),
            len(rest),
        )
        _renumber(target, rest[:index] + placed + rest[index:])
        _switch_on([asset.asset_id for asset in wanted])
    return len(placed), skipped


def park_playlist(playlist: Playlist) -> None:
    """Take a playlist out of play without losing it.

    A top-level playlist keeps its slot in the Default playlist and is
    switched off; one nested in another playlist first moves to the
    end of the Default playlist. Either way it stays listed under
    Playlists on the Assets page, with everything in it.
    """
    if playlist.is_default:
        return
    parent_item = getattr(playlist, 'parent_item', None)
    default = get_default_playlist()
    with transaction.atomic():
        if parent_item is None:
            last = default.items.order_by('-position').first()
            PlaylistItem.objects.create(
                playlist=default,
                child_playlist=playlist,
                position=last.position + 1 if last else 0,
            )
        elif parent_item.playlist_id != default.playlist_id:
            last = default.items.order_by('-position').first()
            parent_item.playlist = default
            parent_item.position = last.position + 1 if last else 0
            parent_item.save(update_fields=['playlist', 'position'])
        if playlist.is_enabled:
            playlist.is_enabled = False
            playlist.save(update_fields=['is_enabled'])


def remove_playlist_items(item_ids: list[int]) -> tuple[int, int]:
    """Remove slots. An asset slot is deleted (the file is kept, and
    the asset is switched off when that was its last slot); a playlist
    row is parked, never deleted. Returns ``(assets, playlists)``.
    """
    items = list(
        PlaylistItem.objects.filter(id__in=item_ids).select_related(
            'asset', 'child_playlist', 'playlist'
        )
    )
    assets = playlists = 0
    removed_assets: list[str] = []
    with transaction.atomic():
        for item in items:
            if item.child_playlist is not None:
                park_playlist(item.child_playlist)
                playlists += 1
            else:
                removed_assets.append(str(item.asset_id))
                item.delete()
                assets += 1
        switch_off_unscheduled(removed_assets)
    return assets, playlists


def save_library_order(asset_ids: list[str]) -> None:
    """Persist the order of the Assets page's "All assets" table.

    ``asset_ids`` is the wanted order. Assets it leaves out keep their
    relative order after the listed ones, so a list built from a
    filtered or stale page cannot drop rows. ``update()`` on purpose:
    this is not a playback change and must not wake the play-order
    mirror.
    """
    known = dict(
        Asset.objects.order_by('library_order', 'asset_id').values_list(
            'asset_id', 'library_order'
        )
    )
    listed = [i for i in dict.fromkeys(asset_ids) if i in known]
    listed_set = set(listed)
    sequence = listed + [i for i in known if i not in listed_set]
    for order, asset_id in enumerate(sequence):
        if known[asset_id] != order:
            Asset.objects.filter(asset_id=asset_id).update(library_order=order)


def save_schedule_ordering(refs: list[str]) -> None:
    """Persist the home Schedule drag order.

    ``refs`` is the on-screen row sequence: bare asset ids mixed with
    ``playlist:<playlist_id>`` entries (the Default playlist's child
    playlists render as reorderable rows alongside assets). Two writes:

    - ``Asset.play_order`` follows the asset subsequence, keeping the
      legacy v1/v1.1/v1.2/v2 wire field truthful.
    - The Default playlist's items are renumbered to the full mixed
      sequence — an asset with several occurrences moves as a group at
      its row's position — with unlisted items (inactive rows) kept in
      their prior relative order after the listed ones.
    """
    asset_ids = [r for r in refs if not r.startswith('playlist:')]
    for i, asset_id in enumerate(asset_ids):
        Asset.objects.filter(asset_id=asset_id).update(play_order=i)

    default = get_default_playlist()
    items = list(default.items.order_by('position', 'id'))
    items_by_asset: dict[str, list[PlaylistItem]] = {}
    child_by_playlist: dict[str, PlaylistItem] = {}
    for item in items:
        if item.asset_id is not None:
            items_by_asset.setdefault(str(item.asset_id), []).append(item)
        elif item.child_playlist_id is not None:
            child_by_playlist[str(item.child_playlist_id)] = item

    sequence: list[PlaylistItem] = []
    seen: set[int] = set()
    for ref in refs:
        if ref.startswith('playlist:'):
            child_item = child_by_playlist.get(ref.removeprefix('playlist:'))
            if child_item is not None and child_item.id not in seen:
                sequence.append(child_item)
                seen.add(child_item.id)
        else:
            for item in items_by_asset.get(ref, []):
                if item.id not in seen:
                    sequence.append(item)
                    seen.add(item.id)
    sequence.extend(item for item in items if item.id not in seen)

    changed = []
    for position, item in enumerate(sequence):
        if item.position != position:
            item.position = position
            changed.append(item)
    if changed:
        PlaylistItem.objects.bulk_update(changed, ['position'])
