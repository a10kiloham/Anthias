import logging
from datetime import datetime
from os import path
from typing import Any

from django.utils import timezone

from anthias_server.app.models import Asset, touch_home_expired
from anthias_server.app.playlist_eval import (
    WINDOWED_DEADLINE_CAP_SECONDS,
    Occurrence,
    evaluate_playlist,
    new_shuffle_seed,
    play_order,
)
from anthias_server.settings import settings

# The windowed-cap constant now lives in playlist_eval (single copy for
# both evaluators) but stays importable from here for its existing
# consumers (tests, and any operator tooling poking the viewer).
__all__ = [
    'WINDOWED_DEADLINE_CAP_SECONDS',
    'Scheduler',
    'generate_asset_list',
    'get_specific_asset',
]

logger = logging.getLogger(__name__)

# A new random order is drawn this many times at most, to find one
# that does not open with the asset that just played.
_RESHUFFLE_TRIES = 8


def get_specific_asset(asset_id: str) -> dict[str, Any] | None:
    logger.info('Getting specific asset')
    try:
        result: dict[str, Any] = Asset.objects.get(asset_id=asset_id).__dict__
        return result
    except Asset.DoesNotExist:
        logger.debug('Asset %s not found in database', asset_id)
        return None


# Asset attributes that are not playback data: Django's row state, the
# file hash, where the row sits in the Assets page's library, and the
# save-time flag ``Asset.save`` leaves on an instance.
_NOT_PLAYBACK = frozenset({'_state', 'md5', 'library_order', '_switched_on'})


def _asset_to_dict(asset: Asset) -> dict[str, Any]:
    return {k: v for k, v in asset.__dict__.items() if k not in _NOT_PLAYBACK}


def _occurrence_to_dict(occurrence: Occurrence) -> dict[str, Any]:
    """The plain dict the viewer consumes: the asset's fields plus the
    occurrence identity and the repeat-once bookkeeping keys.

    ``occurrence_id`` (not ``asset_id``) is the playlist-slot identity:
    the same asset can appear several times in the flattened list, and
    the Scheduler's cursor needs to tell those slots apart.
    """
    result = _asset_to_dict(occurrence.asset)
    result['occurrence_id'] = occurrence.occurrence_id
    result['no_repeat_playlist_ids'] = occurrence.no_repeat_playlist_ids
    # True when a list this slot sits in shuffles: the Scheduler draws
    # a new order after each play-through that has one of these.
    result['shuffled'] = occurrence.shuffled
    # Per-slot duration/loops overrides (null = inherit). ``metadata``
    # is copied first: the dict comes straight off the shared Asset row,
    # and two occurrences of one asset must not cross-contaminate.
    metadata = dict(result.get('metadata') or {})
    if occurrence.loops is not None:
        metadata['loops'] = occurrence.loops
    result['metadata'] = metadata
    if occurrence.duration is not None:
        result['duration'] = occurrence.duration
    # The 1× rule, enforced at the last gate before playback: a video
    # never holds the screen longer than its own length, whatever a
    # hand-edited row or an old API write stored.
    result['duration'] = occurrence.asset.clamp_duration_for(
        result.get('duration')
    )
    return result


def _in_play_order(
    occurrences: list[Occurrence], seed: str
) -> list[dict[str, Any]]:
    return [_occurrence_to_dict(o) for o in play_order(occurrences, seed)]


def generate_asset_list(
    seed: str | None = None,
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Build the playlist plus a deadline for the next re-evaluation.

    Expansion, filtering, shuffling and deadline computation live in
    the shared ``anthias_server.app.playlist_eval`` module (one copy
    for this live path and the ``GET /api/v2/viewer/playlist`` shim);
    this wrapper converts the occurrences to the plain dicts the
    viewer consumes.

    ``seed`` fixes the order of every list that shuffles: the same
    seed gives the same order. Without one the order is new on every
    call.
    """
    logger.info('Generating asset-list...')

    occurrences, deadline = evaluate_playlist(timezone.now())
    playlist = _in_play_order(occurrences, seed or new_shuffle_seed())

    logger.debug(
        'generate_asset_list: %d occurrences, deadline %s',
        len(playlist),
        deadline,
    )
    return playlist, deadline


class Scheduler:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        logger.debug('Scheduler init')
        self.assets: list[dict[str, Any]] = []
        self.counter: int = 0
        self.current_asset_id: str | None = None
        # The playlist slot on screen (see ``Occurrence``): the same
        # asset can hold several slots, so the dashboard needs this
        # to outline the right row. None for an asset the operator
        # jumped to, which is not played from a slot.
        self.current_occurrence_id: str | None = None
        self.deadline: datetime | None = None
        self.extra_asset: str | None = None
        self.extra_asset_from_playlist: bool = False
        self.index: int = 0
        self.reverse: bool = False
        self.last_update_db_mtime: float = 0
        # Shuffle. One seed lasts a play-through, so the random order
        # holds still while the list is rebuilt in the middle of it.
        # ``_shuffled``: some list in the rotation shuffles.
        # ``_device_shuffle``: the device setting (Enabled's switch) as
        # of the last build; it lives in anthias.conf, so changing it
        # does not move the database's mtime.
        self._shuffle_seed: str = new_shuffle_seed()
        self._shuffled: bool = False
        self._device_shuffle: bool = False
        # Play-once bookkeeping for repeat=False playlists. Runtime
        # state, deliberately not persisted: a viewer restart starts a
        # fresh play-through, matching how shuffle order and playlist
        # position already reset. Keyed by playlist_id; values are
        # occurrence_ids already shown (``_played``) and the full
        # occurrence membership of that playlist in the current
        # evaluated list (``_members`` — the reset detector).
        self._played: dict[str, set[str]] = {}
        self._members: dict[str, set[str]] = {}
        self.update_playlist()

    def _occurrence_played_out(self, asset: dict[str, Any]) -> bool:
        """True if this occurrence sits under a repeat=False playlist
        and has already been shown in the current play-through."""
        return any(
            asset.get('occurrence_id') in self._played.get(playlist_id, ())
            for playlist_id in asset.get('no_repeat_playlist_ids') or ()
        )

    def _mark_played(self, asset: dict[str, Any]) -> None:
        occurrence_id = asset.get('occurrence_id')
        if occurrence_id is None:
            return
        for playlist_id in asset.get('no_repeat_playlist_ids') or ():
            self._played.setdefault(playlist_id, set()).add(occurrence_id)

    def get_next_asset(self) -> dict[str, Any] | None:
        logger.debug('get_next_asset')

        if self.extra_asset is not None and self.extra_asset_from_playlist:
            # A jump the viewer queued itself (touch to start) must obey
            # the schedule at the moment it plays, not only when it was
            # queued: rebuild the active playlist and take the asset
            # from it, or drop the jump if it has left it.
            self.extra_asset_from_playlist = False
            requested, self.extra_asset = self.extra_asset, None
            self.update_playlist()
            for candidate in self.assets:
                if (
                    candidate.get('asset_id') == requested
                    and not candidate.get('is_processing')
                    and not touch_home_expired(candidate.get('end_date'))
                ):
                    self.current_asset_id = requested
                    self.current_occurrence_id = candidate.get('occurrence_id')
                    return candidate
            logger.info(
                'Queued asset %s left the active playlist before it '
                'played; continuing the playlist',
                requested,
            )

        if self.extra_asset is not None:
            asset = get_specific_asset(self.extra_asset)
            if asset and not asset['is_processing']:
                self.current_asset_id = self.extra_asset
                self.current_occurrence_id = None
                self.extra_asset = None
                return asset
            # An operator asked to jump to a specific asset that has
            # since been deleted or is still processing — a benign race
            # between their action and the asset's state, not a bug.
            # Warning (not error) so it doesn't page Sentry (ANTHIAS-3V).
            logger.warning(
                'Requested asset %s not found or still processing; '
                'falling back to the playlist',
                self.extra_asset,
            )
            self.extra_asset = None

        self.refresh_playlist()
        logger.debug('get_next_asset after refresh')
        if not self.assets:
            self.current_asset_id = None
            self.current_occurrence_id = None
            return None

        # Walk at most one full cycle looking for an occurrence that
        # hasn't played out its repeat=False budget. Everything played
        # out -> blank screen until an activation flip or a DB edit
        # resets the play-once state — that IS the semantics of a
        # non-repeating playlist with nothing else scheduled.
        current_asset: dict[str, Any] | None = None
        went_back = False
        for _ in range(len(self.assets)):
            if self.reverse:
                idx = (self.index - 2) % len(self.assets)
                self.index = (self.index - 1) % len(self.assets)
                self.reverse = False
                went_back = True
            else:
                idx = self.index
                self.index = (self.index + 1) % len(self.assets)

            if self._shuffled and self.index == 0:
                self.counter += 1

            candidate = self.assets[idx]
            if not self._occurrence_played_out(candidate):
                current_asset = candidate
                break

        if current_asset is None:
            logger.debug(
                'get_next_asset: all occurrences played out '
                '(repeat=False playlists exhausted)'
            )
            self.current_asset_id = None
            self.current_occurrence_id = None
            return None

        logger.debug(
            'get_next_asset counter %s returning asset %s of %s',
            self.counter,
            idx + 1,
            len(self.assets),
        )

        self._mark_played(current_asset)
        self.current_asset_id = current_asset.get('asset_id')
        self.current_occurrence_id = current_asset.get('occurrence_id')

        if (
            self._shuffled
            and self.index == 0
            and not went_back
            and len(self.assets) > 1
        ):
            # That was the last slot of the play-through. Draw the next
            # order now and not when the next slot is asked for, so
            # the dashboard's "Next:" is right while this one plays.
            self.update_playlist(allow_reshuffle=True)
        return current_asset

    def peek_next_asset(self) -> dict[str, Any] | None:
        """What ``get_next_asset`` would return, without advancing.

        Best-effort for the dashboard's "Next:" legend. Called from
        the Redis subscriber thread, so it only *reads* — no playlist
        refresh, no index mutation, no played-out bookkeeping. Honours
        an operator jump (``extra_asset``) and skips played-out
        occurrences; an edit or deadline refresh landing between this
        peek and the real call can still change the answer, and the
        legend simply repaints on the next poll.
        """
        if self.extra_asset is not None:
            asset = get_specific_asset(self.extra_asset)
            if asset and not asset['is_processing']:
                return asset
        assets = self.assets
        if not assets:
            return None
        count = len(assets)
        start = (self.index - 2) % count if self.reverse else self.index
        for step in range(count):
            candidate = assets[(start + step) % count]
            if not self._occurrence_played_out(candidate):
                return candidate
        return None

    def refresh_playlist(self) -> None:
        logger.debug('refresh_playlist')
        time_cur = timezone.now()

        logger.debug(
            'refresh: counter: (%s) deadline (%s) timecur (%s)',
            self.counter,
            self.deadline,
            time_cur,
        )

        if self.get_db_mtime() > self.last_update_db_mtime:
            logger.debug('updating playlist due to database modification')
            self.update_playlist()
        elif bool(settings['shuffle_playlist']) != self._device_shuffle:
            logger.debug('updating playlist: Enabled shuffle switched')
            self.update_playlist()
        elif self.deadline and self.deadline <= time_cur:
            self.update_playlist()

    def _draw_new_order(
        self,
    ) -> tuple[list[dict[str, Any]], datetime | None]:
        """The rotation under a new seed: the order for the next
        play-through. Seeds are drawn until the order does not open
        with the asset that just played (it closed the last one), so
        shuffle does not show the same thing twice in a row."""
        occurrences, deadline = evaluate_playlist(timezone.now())
        assets: list[dict[str, Any]] = []
        for _ in range(_RESHUFFLE_TRIES):
            self._shuffle_seed = new_shuffle_seed()
            assets = _in_play_order(occurrences, self._shuffle_seed)
            if (
                len(assets) < 2
                or assets[0].get('asset_id') != self.current_asset_id
            ):
                break
        return assets, deadline

    def update_playlist(self, *, allow_reshuffle: bool = False) -> None:
        """Rebuild the rotation from the database.

        Lists that shuffle keep their order (it follows the seed), so
        this is safe in the middle of a play-through. With
        ``allow_reshuffle`` a new order is drawn and played from the
        top: ``get_next_asset`` asks for that after the last slot of a
        play-through.
        """
        logger.debug('update_playlist')
        self.last_update_db_mtime = self.get_db_mtime()
        self._device_shuffle = bool(settings['shuffle_playlist'])
        if allow_reshuffle:
            (new_assets, new_deadline) = self._draw_new_order()
        else:
            (new_assets, new_deadline) = generate_asset_list(
                self._shuffle_seed
            )
        self._sync_play_once_state(new_assets)
        self._shuffled = any(a.get('shuffled') for a in new_assets)

        if allow_reshuffle:
            self.assets, self.deadline = new_assets, new_deadline
            self.index = 0
            return
        if new_assets == self.assets:
            # Nothing about the rotation changed, so the play-through
            # goes on undisturbed; only the deadline can have moved.
            self.deadline = new_deadline
            return

        # ``self.index`` points at the slot due to play *next*. Remember
        # which one that is before the list is swapped so the cursor can
        # be re-anchored by identity below. The occurrence id names the
        # exact slot (the same asset can hold several slots in the
        # expanded playlist tree); the asset id is the fallback for a
        # rebuild that re-minted occurrence ids for the same content.
        next_up = (
            self.assets[self.index] if self.index < len(self.assets) else None
        )
        next_occurrence_id = (
            next_up.get('occurrence_id') if next_up is not None else None
        )
        next_asset_id = (
            next_up.get('asset_id') if next_up is not None else None
        )

        self.assets, self.deadline = new_assets, new_deadline
        self.counter = 0
        # Try to keep the same position in the play list. E.g., if a new asset
        # is added to the end of the list, we don't want to start over from
        # the beginning.
        self.index = self._reanchor_index(next_occurrence_id, next_asset_id)
        logger.debug(
            'update_playlist done, count %s, counter %s, index %s, deadline %s',
            len(self.assets),
            self.counter,
            self.index,
            self.deadline,
        )

    def _sync_play_once_state(self, new_assets: list[dict[str, Any]]) -> None:
        """Reset play-once bookkeeping where it no longer applies.

        A repeat=False playlist's ``_played`` set survives ordinary
        refreshes (a 60s cap tick must not restart a finished
        play-through) and resets when:

          - its occurrence membership changes (operator edited the
            playlist — a new play-through with the new content), or
          - it leaves the evaluated list entirely (its activation
            window closed — the next window starts a fresh
            play-through).
        """
        new_members: dict[str, set[str]] = {}
        for asset in new_assets:
            occurrence_id = asset.get('occurrence_id')
            if occurrence_id is None:
                continue
            for playlist_id in asset.get('no_repeat_playlist_ids') or ():
                new_members.setdefault(playlist_id, set()).add(occurrence_id)

        for playlist_id in list(self._played):
            if new_members.get(playlist_id) != self._members.get(playlist_id):
                del self._played[playlist_id]
        self._members = new_members

    def _reanchor_index(
        self,
        next_occurrence_id: str | None,
        next_asset_id: str | None,
    ) -> int:
        """Where the cursor should sit in the freshly-built playlist.

        Follow the slot that was due to play next by identity rather
        than by numeric position. A bare ``index % len`` is only correct
        when the list changes *at or after* the cursor; when it shrinks
        ahead of the cursor the whole tail slides back one slot and the
        stale index lands past the asset that was up next, silently
        skipping it. The common way to hit that is removing the asset
        currently on screen — the operator drops one asset and two come
        off the rotation.

        The occurrence id pins the exact slot even when the same asset
        appears several times across the playlist tree; the asset id
        catches a rebuild that re-minted occurrence ids for unchanged
        content. Falls back to the historical modulo when the up-next
        slot is itself gone (or there wasn't one), which still keeps an
        append at the end of the list from restarting the play-through.
        """
        if not self.assets:
            return 0
        if next_occurrence_id is not None:
            for position, asset in enumerate(self.assets):
                if asset.get('occurrence_id') == next_occurrence_id:
                    return position
        if next_asset_id is not None:
            for position, asset in enumerate(self.assets):
                if asset.get('asset_id') == next_asset_id:
                    return position
        return self.index % len(self.assets)

    def get_db_mtime(self) -> float:
        # Newest mtime across the SQLite database and its WAL sidecars.
        #
        # Since the DB is opened with journal_mode=WAL (#3015), commits
        # are written to ``anthias.db-wal`` and ``anthias.db-shm``; the
        # main ``anthias.db`` file's mtime stays frozen until a (rare)
        # checkpoint. Stat'ing only the main file therefore never sees
        # an asset add/edit, so refresh_playlist() never reloads — most
        # visibly, the first asset on a fresh install never displays
        # (its empty playlist has no deadline fallback either). Take the
        # max over all three so a write bumps the value regardless of
        # journal mode: WAL commits move ``-wal``/``-shm``, and a
        # checkpoint moves the main file.
        database = settings['database']
        if not database:
            return 0

        newest = 0.0
        for suffix in ('', '-wal', '-shm'):
            try:
                mtime = path.getmtime(database + suffix)
            except OSError:
                continue
            newest = max(newest, mtime)
        return newest
