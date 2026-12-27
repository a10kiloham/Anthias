"""Page-context helpers for server-rendered Django views.

Each function returns the dict a corresponding template needs.
The DRF API views in api/views/v2.py call the same primitives
(diagnostics, device_helper, settings) so the JSON and HTML
surfaces stay in lockstep without going through the HTTP API.
"""

import functools
import logging
import os
import time
import uuid
import zoneinfo
from datetime import timedelta
from os import getenv, statvfs
from typing import Any

import psutil
from django.template.defaultfilters import filesizeformat

from anthias_common import (
    board,
    device_helper,
    storage_health,
    undervoltage,
)
from anthias_common.board import LOW_RAM_THRESHOLD_KB
from anthias_common.utils import (
    clamp_screen_rotation,
    connect_to_redis,
    get_node_mac_address,
    is_balena_app,
    memory_cache_mib,
)
from anthias_server.lib import diagnostics, display_power
from anthias_server.lib.github import is_up_to_date
from anthias_server.lib.timezone import format_utc_offset
from anthias_server.settings import settings

_redis = connect_to_redis()
logger = logging.getLogger(__name__)

# One log line per process for a broken diagnostic, so a persistent
# failure is visible without repeating on every page render.
_logged_power_failure = False


def _parse_iso(value: Any) -> Any:
    """ISO string from the Redis latch → aware datetime, or ``None``.

    The latch stores ISO strings because it round-trips through JSON;
    templates want datetimes so they can use ``|naturaltime`` and
    render "8 minutes ago" instead of a UTC timestamp an operator
    would have to convert in their head.

    A naive value is forced to UTC rather than returned as-is. We only
    ever write offset-aware strings, but ``fromisoformat`` happily
    parses a naive one, and ``naturaltime`` then compares it against a
    naive *local* now instead of an aware UTC one. On a device in any
    non-UTC zone that renders the offset as elapsed time: a brown-out
    one minute ago on a US-Eastern player shows as "3 hours from now".
    Stamping UTC is correct rather than merely defensive, because UTC
    is what the writer emits.
    """
    from datetime import UTC, datetime

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _power_warning() -> dict[str, Any] | None:
    """Under-voltage banner state, or ``None`` when there's nothing
    to say.

    Returned from :func:`navbar` so the banner renders on every page
    rather than only on System Info. An operator whose screen is
    glitching goes to the Schedule page to look at their content, not
    to a diagnostics tab, so that is where the explanation has to
    meet them.

    A power supply that can't keep up corrupts the SD card over time,
    which is a much worse outcome than the visible glitching that
    usually prompts the support ticket, hence a persistent banner
    rather than a dismissible toast.
    """
    try:
        state = undervoltage.get_state(_redis)
    except Exception:
        # Never let a diagnostic break page rendering, but do not fail
        # silently either: this returns None, which renders no banner,
        # so a broken probe is indistinguishable from a healthy supply
        # and would hide a real under-voltage from the operator.
        global _logged_power_failure
        if not _logged_power_failure:
            _logged_power_failure = True
            logger.warning(
                'Could not read under-voltage state for the banner; '
                'power warnings are not being shown.',
                exc_info=True,
            )
        return None

    if not undervoltage.should_warn(state):
        return None

    return {
        'active': state['active'],
        'seen_since_boot': state['seen_since_boot'],
        'count': state['count'],
        'first_seen': _parse_iso(state['first_seen']),
        'last_seen': _parse_iso(state['last_seen']),
    }


def _power_state() -> dict[str, Any]:
    """Full under-voltage state for the System Info card.

    Unlike :func:`_power_warning` this always returns a dict: the
    card reports "no problems detected" and "not supported on this
    device" as well as the alert.
    """
    try:
        state = undervoltage.get_state(_redis)
    except Exception:
        state = {
            'supported': False,
            'active': False,
            'seen_since_boot': False,
            'first_seen': None,
            'last_seen': None,
            'count': 0,
        }
    state['warn'] = undervoltage.should_warn(state)
    state['first_seen'] = _parse_iso(state['first_seen'])
    state['last_seen'] = _parse_iso(state['last_seen'])
    return state


def _blank_storage_state() -> dict[str, Any]:
    """What the storage helpers report when the probe itself failed.

    ``supported`` false rather than a healthy-looking zero: the card
    might be fine or might be on fire, and the UI says which of those
    it knows.
    """
    return {
        'supported': False,
        'status': storage_health.STATUS_UNKNOWN,
        'media': {'kind': 'unknown'},
    }


def _storage_state() -> dict[str, Any]:
    try:
        return storage_health.get_state(_redis, settings.get_configdir())
    except Exception:
        # Never let a diagnostic break page rendering.
        return _blank_storage_state()


# Verdict → the shape of thing that has gone wrong, which is what
# picks the copy. Deliberately finer-grained than the API's ``status``:
# "the card went read-only" and "the card is returning corrupt data"
# are the same severity and the same fix, but an operator recognises
# their own symptom in one of them and not the other, and being
# recognised is what gets the banner read instead of dismissed.
_STORAGE_CRITICAL_KINDS = ('full', 'read_only', 'write_failing', 'errors_now')

# What to call the thing on screen. Anthias runs from an SD card on
# most of the fleet, from soldered eMMC on the compute modules, and
# from an SSD on x86, so a hardcoded "memory card" would be plainly
# wrong on two of the three and would cost the warning its
# credibility with the operator reading it.
_STORAGE_NOUNS = {
    'sd': 'memory card',
    'emmc': 'built-in storage',
    'disk': 'drive',
}


def _bad_blocks(media: dict[str, Any] | None) -> int:
    """Blocks the drive has found bad, across both SMART dialects.

    ``reallocated``/``pending`` are ATA-only fields and NVMe reports
    the same class of fault as ``media_errors``. Counting only the ATA
    pair meant an NVMe drive with media errors fell through to the
    wear copy and was told it had "used N% of the writes it was built
    for" -- the mismatched story :func:`_storage_kind` exists to
    prevent, just on the other bus.
    """
    smart = (media or {}).get('smart') or {}
    return (
        (smart.get('reallocated_sectors') or 0)
        + (smart.get('pending_sectors') or 0)
        + (smart.get('media_errors') or 0)
    )


def _storage_kind(state: dict[str, Any]) -> str | None:
    status = state.get('status')

    if status == storage_health.STATUS_FULL:
        return 'full'
    if status == storage_health.STATUS_FAILING:
        # Ordered by how directly the operator feels it. A read-only
        # filesystem is the one they will already have noticed
        # (nothing they change sticks), so it wins over the reasons
        # that produced it.
        if state.get('read_only'):
            return 'read_only'
        if state.get('write_ok') is False or state.get(
            'write_failed_since_boot'
        ):
            return 'write_failing'
        return 'errors_now'
    if status == storage_health.STATUS_ERRORS:
        return 'errors_past'
    if status == storage_health.STATUS_WEAR:
        # Wear and bad blocks are the same severity and reach the same
        # verdict, but they are not the same story and they do not
        # have the same fix. Measured on the x86 testbed: an SSD with
        # zero wear (Wear_Leveling_Count at 100) and a PASSED overall
        # self-assessment, but 4 reallocated and 4 pending sectors.
        # Telling that operator their drive is "worn out" sends them
        # looking at write volume when the drive is actually failing
        # to read blocks it already wrote.
        if _bad_blocks(state.get('media')):
            return 'bad_sectors'
        return 'wear'
    return None


def _storage_warning() -> dict[str, Any] | None:
    """Memory-card banner state, or ``None`` when there's nothing to
    say.

    Returned from :func:`navbar` alongside the under-voltage banner,
    for the same reason: the two failures a Raspberry Pi actually dies
    of are a bad power supply and a worn-out card, and neither is
    something an operator goes looking for on a diagnostics page.

    The pair is also causally linked, which is why the copy for one
    mentions the other. Under-voltage is one of the main things that
    corrupts cards, so a device showing both banners has one problem,
    not two.
    """
    state = _storage_state()
    if not storage_health.should_warn(state):
        return None

    kind = _storage_kind(state)
    if kind is None:
        return None

    media = state.get('media') or {}
    media_kind = str(media.get('kind') or 'unknown')
    return {
        'kind': kind,
        'severity': 'critical'
        if kind in _STORAGE_CRITICAL_KINDS
        else 'warning',
        # eMMC is soldered to the board, so "replace the card" is
        # advice the operator physically cannot follow. The template
        # swaps it for the module swap instead.
        'replaceable': media_kind != 'emmc',
        'media_kind': media_kind,
        'media_noun': _STORAGE_NOUNS.get(media_kind, 'storage'),
        'errors_count': state.get('errors_count'),
        # Errors seen during THIS boot. errors_count is ext4's
        # superblock counter and is cumulative over the filesystem's
        # life, so copy that says "since it last restarted" has to
        # use this one or it reports a five-year-old total as today's
        # news.
        'errors_new': state.get('errors_new') or 0,
        'last_error': _parse_iso(state.get('last_error')),
        'write_reason': state.get('write_reason'),
        'wear_pct': media.get('wear_pct'),
        'wear_is_exact': bool(media.get('wear_is_exact')),
        'pre_eol': media.get('pre_eol'),
        # Counted here rather than in the template so the copy can
        # state a number instead of hedging.
        'bad_sectors': _bad_blocks(media),
    }


def _storage_card() -> dict[str, Any]:
    """Full storage detail for the System Info card.

    Unlike :func:`_storage_warning` this always returns a dict: the
    card reports "no problems detected" and "we couldn't check" as
    well as the alert.
    """
    # Copied before mutating: get_state builds a fresh dict per call
    # in production, but this function has no way to know that, and
    # _parse_iso is destructive on a second application -- it returns
    # None for an already-parsed datetime, so re-decorating the same
    # dict would silently blank every timestamp. Not mutating a value
    # we did not create removes the whole question.
    state = dict(_storage_state())
    state['warn'] = storage_health.should_warn(state)
    state['kind'] = _storage_kind(state)
    state['first_error'] = _parse_iso(state.get('first_error'))
    state['last_error'] = _parse_iso(state.get('last_error'))
    state['last_check'] = _parse_iso(state.get('last_check'))

    # Lifetime writes are the closest thing a plain SD card gives to a
    # wear figure, and the raw kilobyte count means nothing to anyone.
    written_kb = state.get('lifetime_written_kb')
    state['lifetime_written'] = (
        filesizeformat(written_kb * 1024) if written_kb else None
    )

    state['bad_sectors'] = _bad_blocks(state.get('media'))
    return state


def navbar() -> dict[str, Any]:
    """Shared by every page; merged into context by helpers.template()."""
    return {
        'is_balena': is_balena_app(),
        'controller_mode': bool(settings['controller_mode']),
        'up_to_date': is_up_to_date(),
        'player_name': settings['player_name'],
        'power_warning': _power_warning(),
        'storage_warning': _storage_warning(),
        'managed_by': _managed_by(),
        # Drives the warning banner, so it is also false when the
        # operator switched the banner off (settings['auth_warning']).
        'auth_off': (
            not settings['auth_backend'] and bool(settings['auth_warning'])
        ),
        'pending_joins': _pending_joins(),
    }


def _pending_joins() -> int:
    """Join requests waiting for approval, for the Screens tab badge."""
    if not settings['controller_mode']:
        return 0
    from django.utils import timezone

    from anthias_server.controller.models import JoinRequest

    try:
        return JoinRequest.objects.filter(
            expires_at__gte=timezone.now()
        ).count()
    except Exception:
        logger.exception('Could not count join requests')
        return 0


def _managed_by() -> str | None:
    """Name of the controller managing this screen, for the banner."""
    from anthias_server.lib import management

    try:
        controller = management.current_controller()
    except Exception:
        logger.exception('Could not read the management state')
        return None
    return controller.name if controller else None


def _resolved_resolution() -> dict[str, Any]:
    """Active display resolution (reported by the viewer) with a
    fallback to the operator-configured value from settings.

    The viewer publishes 'viewer:display_resolution' to Redis every
    minute with a 3-minute TTL. When the key is present we trust it
    over the configured value — that's the actual screen the player
    is rendering to. When it's absent (key expired, viewer never
    detected an output, single-process dev runs), we surface the
    configured value with a 'configured' label so the operator knows
    it's the requested mode rather than the live one.
    """
    live = _redis.get('viewer:display_resolution')
    if live:
        return {'value': live, 'source': 'live'}
    return {'value': settings['resolution'], 'source': 'configured'}


def system_info() -> dict[str, Any]:
    from django.utils import timezone
    from django.utils.timesince import timesince

    slash = statvfs('/')
    virtual_memory = psutil.virtual_memory()
    disk_total = slash.f_blocks * slash.f_frsize
    disk_free = slash.f_bavail * slash.f_frsize
    disk_used = max(0, disk_total - disk_free)
    uptime = timedelta(seconds=diagnostics.get_uptime())
    # Resolved through anthias_common.board, not device_helper directly:
    # this runs in an unprivileged container that can't read the host's
    # device tree, so the board name arrives via Redis (host_agent).
    device_model, device_model_detail = board.get_device_model_parts()

    anthias_version = diagnostics.get_anthias_version()
    anthias_version_head = diagnostics.get_anthias_version_head()
    anthias_version_meta = diagnostics.get_anthias_version_meta()

    # Pie-friendly breakdown — three slices that sum to total.
    # `available` is what new processes can claim before swapping.
    # The cache slice is shared with /api/v2/info via memory_cache_mib
    # so the two surfaces report the same quantity.
    mem_total = virtual_memory.total >> 20
    mem_used = virtual_memory.used >> 20
    mem_free = virtual_memory.free >> 20
    mem_cache = memory_cache_mib(virtual_memory)

    def _pct(n: int, total: int) -> float:
        return round((n / total) * 100, 1) if total else 0.0

    # Surface all three load-average windows so the System Info card
    # can render trend (1m vs 15m) instead of just a single number.
    # Bars are sized as a fraction of the CPU count — load == nproc
    # means the system is exactly saturated. Cap the headroom at
    # 1.5×nproc so a single runaway process doesn't drown out the
    # baseline. trend ∈ {'up', 'down', 'stable'} drives the arrow.
    cpu_count = os.cpu_count() or 1
    load_raw = diagnostics.get_load_avg()
    load_1m = load_raw['1 min']
    load_5m = load_raw['5 min']
    load_15m = load_raw['15 min']
    load_scale = max(cpu_count * 1.5, max(load_1m, load_5m, load_15m, 0.5))
    if load_15m == 0:
        load_trend = 'stable'
    elif load_1m > load_15m * 1.1:
        load_trend = 'up'
    elif load_1m < load_15m * 0.9:
        load_trend = 'down'
    else:
        load_trend = 'stable'

    def _load_bar(value: float) -> dict[str, float | str]:
        pct = round((value / load_scale) * 100, 1) if load_scale else 0.0
        if value >= cpu_count:
            severity = 'high'
        elif value >= cpu_count * 0.7:
            severity = 'warn'
        else:
            severity = 'ok'
        return {'value': value, 'pct': pct, 'severity': severity}

    # Snapshot the local instant once so iso/offset can't straddle a
    # second boundary, and resolve the active zone name a single time.
    now_local = timezone.localtime(timezone.now())
    tz_name = timezone.get_current_timezone_name()

    return {
        'loadavg': load_15m,
        'load': {
            'cpu_count': cpu_count,
            'trend': load_trend,
            'windows': [
                (_load_bar(load_1m), '1 min'),
                (_load_bar(load_5m), '5 min'),
                (_load_bar(load_15m), '15 min'),
            ],
        },
        'free_space': filesizeformat(disk_free),
        'disk': {
            'total_human': filesizeformat(disk_total),
            'used_human': filesizeformat(disk_used),
            'free_human': filesizeformat(disk_free),
            'used_pct': _pct(disk_used, disk_total),
            'free_pct': _pct(disk_free, disk_total),
        },
        'memory': {
            'total': mem_total,
            'used': mem_used,
            'free': mem_free,
            'shared': virtual_memory.shared >> 20,
            'buff': virtual_memory.buffers >> 20,
            'available': virtual_memory.available >> 20,
            'cache': mem_cache,
            'used_pct': _pct(mem_used, mem_total),
            'cache_pct': _pct(mem_cache, mem_total),
            'free_pct': _pct(mem_free, mem_total),
        },
        # Surface the low-RAM gate alongside Memory so an operator
        # whose 4K HEVC upload was rejected (or who notices an asset
        # crossfade has degraded into a hard cut) can see *why* on
        # the same screen. ``threshold_mib`` is the same cutoff
        # ``is_low_ram_device`` consults — exposing it keeps the
        # operator from having to spelunk the codebase to learn what
        # qualifies. Compares against psutil's measurement (same
        # /proc/meminfo source host_agent reads) so the page is
        # accurate even if host_agent hasn't published yet.
        'low_ram': {
            'active': virtual_memory.total < LOW_RAM_THRESHOLD_KB * 1024,
            'threshold_mib': LOW_RAM_THRESHOLD_KB >> 10,
        },
        # Full under-voltage detail for the System Info card. The
        # banner (see _power_warning) only carries enough to render
        # the alert; this adds the "power supply is fine" and
        # "this device can't report it" cases, which are worth
        # stating explicitly on a diagnostics page. An operator
        # chasing a glitch needs to know whether we checked and
        # found nothing, or never checked at all.
        'power': _power_state(),
        # Full storage detail, next to Disk usage on purpose: "83% of
        # 32 GB used" and "this card has recorded 6 filesystem errors"
        # are the two halves of one question an operator asks about
        # storage, and splitting them across the page would make the
        # second one findable only by someone who already suspected
        # it.
        'storage': _storage_card(),
        # Uptime as "2 days, 3 hours" via Django's timesince — pass the
        # boot-time so timesince computes against now(). Pass depth=2 so
        # 'X year, Y month' style formats stay readable on long-lived
        # devices instead of the 6-segment default.
        'uptime': {
            'days': uptime.days,
            'hours': round(uptime.seconds / 3600, 2),
            'human': timesince(timezone.now() - uptime, depth=2),
        },
        # The device's own wall clock + active timezone, so an operator
        # can confirm what "now" the scheduler is using (issue #1755).
        # Seeded from the server instant (``iso``) rather than the
        # browser's clock — the whole point is to reveal a *wrong*
        # device clock, which trusting the browser would mask. The
        # offset is formatted +HH:MM for readability.
        'device_time': {
            # Seconds precision: microseconds from isoformat() aren't
            # parsed by every JS Date.parse() engine, and a NaN seed
            # would leave the live clock never starting.
            'iso': now_local.isoformat(timespec='seconds'),
            # Raw IANA id for the JS Intl formatter (data-timezone)...
            'timezone': tz_name,
            # ...and a humanised version for the visible sub-label.
            'timezone_label': tz_name.replace('_', ' '),
            'offset': format_utc_offset(now_local),
        },
        'display_power': _redis.get('display_power'),
        'resolution': _resolved_resolution(),
        'device_model': device_model,
        'device_model_detail': device_model_detail,
        'anthias_version': anthias_version,
        'anthias_version_head': anthias_version_head,
        'anthias_version_meta': anthias_version_meta,
        'mac_address': get_node_mac_address(),
        'host_user': getenv('HOST_USER'),
    }


_DATE_FORMAT_OPTIONS = (
    ('mm/dd/yyyy', 'month/day/year'),
    ('dd/mm/yyyy', 'day/month/year'),
    ('yyyy/mm/dd', 'year/month/day'),
    ('mm-dd-yyyy', 'month-day-year'),
    ('dd-mm-yyyy', 'day-month-year'),
    ('yyyy-mm-dd', 'year-month-day'),
    ('mm.dd.yyyy', 'month.day.year'),
    ('dd.mm.yyyy', 'day.month.year'),
    ('yyyy.mm.dd', 'year.month.day'),
)

# Python weekday numbering (Monday=0 ... Sunday=6), matching what
# lib/display_power.py parses and what datetime.weekday() returns.
_WEEKDAY_OPTIONS = (
    (0, 'Mon'),
    (1, 'Tue'),
    (2, 'Wed'),
    (3, 'Thu'),
    (4, 'Fri'),
    (5, 'Sat'),
    (6, 'Sun'),
)


@functools.lru_cache(maxsize=1)
def _timezone_options() -> tuple[tuple[str, str], ...]:
    """(value, label) pairs for the Settings timezone dropdown.

    Leading blank entry ("System default") defers to
    resolve_time_zone() — TZ env, then /etc/timezone, then UTC. The
    rest is the sorted IANA zone list; on balena the host is always
    UTC, so this dropdown is the only way to schedule/display in local
    time there. Cached — the set is fixed for the life of the process.
    """
    # Value stays the real IANA id (what Django/Intl need); the label
    # humanises the underscore so options read "America/New York".
    zones = sorted(zoneinfo.available_timezones())
    return (('', 'System default'),) + tuple(
        (z, z.replace('_', ' ')) for z in zones
    )


def device_settings() -> dict[str, Any]:
    """Form values + dropdown choices for /settings.

    Pulls from the live settings object (no API hop). Adds the
    page-only state the React component used to track:
    `has_saved_basic_auth` (whether to show the Current Password
    field), `is_pi5` (whether to hide the 3.5mm jack option), and
    the choice tuples for the auth_backend / date_format dropdowns.
    """
    from anthias_server.lib.auth import _persisted_operator, operator_username

    settings.load()
    # parse_cpu_info() returns Mapping[str, int | str] per its stub, so
    # cast to str before substring-checking against the Pi 5 model name —
    # mypy refuses `'X' in (int|str)` even though str-len-check works.
    device_model = str(device_helper.parse_cpu_info().get('model') or '')

    # ``has_saved_basic_auth`` keys the "Current password" field on the
    # settings page. It needs to be true any time the device has a
    # persisted operator User row — whether or not auth is currently
    # enabled — because re-enabling auth requires proving knowledge
    # of the existing password (see the ``apply_auth_settings``
    # privilege-escalation guard). Hiding the field when auth is
    # disabled but a User exists would mask the field the operator is
    # required to fill in to make the form succeed.
    has_persisted_operator = _persisted_operator() is not None

    return {
        'player_name': settings['player_name'],
        'default_duration': settings['default_duration'],
        'default_streaming_duration': settings['default_streaming_duration'],
        'audio_output': settings['audio_output'],
        'date_format': settings['date_format'],
        'timezone': settings['timezone'],
        'auth_backend': settings['auth_backend'],
        'auth_warning': bool(settings['auth_warning']),
        'username': operator_username(),
        'show_splash': settings['show_splash'],
        'default_assets': settings['default_assets'],
        'shuffle_playlist': settings['shuffle_playlist'],
        'skip_deactivated_asset': settings['skip_deactivated_asset'],
        'use_24_hour_clock': settings['use_24_hour_clock'],
        'debug_logging': settings['debug_logging'],
        'prefer_dark_mode': settings['prefer_dark_mode'],
        'verify_ssl': settings['verify_ssl'],
        'controller_mode': settings['controller_mode'],
        # Clamp on the read side so a stale conf value (e.g. an
        # old 45 from a hand-edit) doesn't leave the dropdown with no
        # ``selected`` option — the template's {% if screen_rotation
        # == 0 %} ladder picks 0° in that case, matching the
        # viewer's runtime clamp (Copilot review of #2882).
        'screen_rotation': clamp_screen_rotation(settings['screen_rotation']),
        # Auth-form chrome
        'has_saved_basic_auth': has_persisted_operator
        or settings['auth_backend'] == 'auth_basic',
        # Hide the 3.5mm jack option on Pi 5 — the jack moved off-board
        # on that revision (matches the React audio-output dropdown).
        'is_pi5': 'Raspberry Pi 5' in device_model,
        'date_format_options': _DATE_FORMAT_OPTIONS,
        'timezone_options': _timezone_options(),
        # Render-time gate for the experimental CEC display-power
        # buttons. cec_available() reads a single Redis key the viewer
        # publishes at startup — not a device probe and not a round trip
        # to the viewer — so it stays cheap enough to call on every
        # settings render.
        'cec_available': diagnostics.cec_available(),
        # The schedule is NOT gated on cec_available(): when no CEC
        # display answers it falls back to the viewer's local blanking,
        # so it is useful on boards with a plain monitor too.
        'display_power_schedule_enabled': settings[
            'display_power_schedule_enabled'
        ],
        'display_power_on_time': settings['display_power_on_time'],
        'display_power_off_time': settings['display_power_off_time'],
        # Parsed with the same helper the beat uses. An inline
        # comprehension here had the opposite empty-input behaviour —
        # it rendered *zero* days checked where parse_days reads the
        # same value as *every* day, so the settings page would show a
        # schedule running on no days while it actually ran daily.
        'display_power_days': sorted(
            display_power.parse_days(settings['display_power_days'])
        ),
        'weekday_options': _WEEKDAY_OPTIONS,
    }


# After a viewer timeout, skip the now-playing query for this long so
# a dead/absent viewer costs one 1 s stall per window, not one per 5 s
# table poll.
_NOW_PLAYING_RETRY_S = 15
_now_playing_muted_until = 0.0


def _now_playing() -> dict[str, Any]:
    """Best-effort "what's on screen right now" for the Playing tab.

    Asks the viewer over the ``playback_state`` Redis request-reply
    wire (the ``current_asset_id`` wire plus what the Scheduler would
    play next). Any failure - viewer down, Redis down, malformed
    reply - degrades to "nothing known" rather than an error.

    Returns a dict: ``asset`` (the Asset on screen or None),
    ``occurrence_id`` / ``next_occurrence_id`` (the slash-joined
    PlaylistItem ids of the slot on screen and of the next one, ``''``
    when the viewer did not say) and ``up_next_name`` (``''`` when
    unknown).
    """
    global _now_playing_muted_until

    from anthias_server.app.models import Asset
    from anthias_server.settings import ReplyCollector, ViewerPublisher

    nothing: dict[str, Any] = {
        'asset': None,
        'occurrence_id': '',
        'next_occurrence_id': '',
        'up_next_name': '',
    }
    if time.monotonic() < _now_playing_muted_until:
        return nothing

    try:
        correlation_id = uuid.uuid4().hex
        collector = ReplyCollector.get_instance()
        ViewerPublisher.get_instance().send_to_viewer(
            f'playback_state&{correlation_id}'
        )
        reply = collector.recv_json(correlation_id, 1000)
    except Exception:
        _now_playing_muted_until = time.monotonic() + _NOW_PLAYING_RETRY_S
        return nothing

    if not isinstance(reply, dict):
        return nothing

    def text(key: str) -> str:
        value = reply.get(key)
        return value if isinstance(value, str) else ''

    state = dict(nothing)
    state['up_next_name'] = text('next_asset_name')
    state['next_occurrence_id'] = text('next_occurrence_id')
    asset_id = text('current_asset_id')
    if not asset_id:
        return state
    state['asset'] = Asset.objects.filter(asset_id=asset_id).first()
    if state['asset'] is not None:
        state['occurrence_id'] = text('current_occurrence_id')
    return state


def _occurrence_items(occurrence_id: str) -> list[int]:
    """``"12/7/3"`` -> ``[12, 7, 3]``; anything malformed -> ``[]``."""
    try:
        return [int(part) for part in occurrence_id.split('/') if part]
    except ValueError:
        return []


class _Forest:
    """Every playlist and item, read once, for one page render.

    Two queries (all playlists, all items with their assets), then
    pure Python: both tabs draw the same tree, and neither may run a
    query per row.
    """

    def __init__(self) -> None:
        from anthias_server.app.models import (
            MAX_PLAYLIST_DEPTH,
            Playlist,
            PlaylistItem,
            get_default_playlist,
        )

        self.max_depth = MAX_PLAYLIST_DEPTH
        self.default = get_default_playlist()
        self.playlists: dict[str, Any] = {
            p.playlist_id: p for p in Playlist.objects.all()
        }
        self.items: dict[str, list[Any]] = {}
        for item in PlaylistItem.objects.select_related('asset').order_by(
            'position', 'id'
        ):
            self.items.setdefault(item.playlist_id, []).append(item)

    def node(
        self, playlist: Any, depth: int = 0, seen: frozenset[str] = frozenset()
    ) -> dict[str, Any]:
        """``playlist`` and everything in it, as nested dicts.

        ``entries`` holds one dict per slot: ``{'item', 'asset',
        'child'}`` with exactly one of ``asset`` / ``child`` set
        (``child`` is another node). ``total_seconds`` is the runtime
        of one pass, loops and sub-playlists included. A cycle or an
        over-deep chain in a hand-edited database is cut off here, the
        same way the evaluator cuts it.
        """
        entries: list[dict[str, Any]] = []
        total_seconds = 0
        asset_count = 0
        seen = seen | {playlist.playlist_id}
        for item in self.items.get(playlist.playlist_id, []):
            if item.asset is not None:
                entries.append(
                    {'item': item, 'asset': item.asset, 'child': None}
                )
                # A slot whose asset is off is listed but skipped, so
                # it adds nothing to the runtime.
                if item.asset.is_enabled:
                    total_seconds += (
                        item.effective_duration() * item.effective_loops()
                    )
                asset_count += 1
            elif (
                item.child_playlist_id in self.playlists
                and item.child_playlist_id not in seen
                and depth + 1 < self.max_depth
            ):
                child = self.node(
                    self.playlists[item.child_playlist_id], depth + 1, seen
                )
                entries.append({'item': item, 'asset': None, 'child': child})
                if child['playlist'].is_enabled:
                    total_seconds += child['total_seconds']
                asset_count += child['asset_count']
        return {
            'playlist': playlist,
            'entries': entries,
            'depth': depth,
            'total_seconds': total_seconds,
            'asset_count': asset_count,
            # Holds a playlist itself, so it cannot go inside another
            # one: playlists nest one level deep on the Assets page.
            'has_playlists': any(
                entry['child'] is not None for entry in entries
            ),
        }


def assets() -> dict[str, Any]:
    """The Assets tab: Enabled, Playlists and All assets.

    - ``enabled_entries``: the Default playlist's slots, in play
      order. An asset slot, or a top-level playlist that is switched
      on (a reference row: its content is edited under Playlists).
    - ``playlist_cards``: every top-level playlist, in or out of
      Enabled, by name, each with its whole content.
    - ``library``: every asset once, in library order, with where it
      is used.

    A top-level playlist is a child of the Default playlist; it is "in
    Enabled" when ``is_enabled`` is set. That keeps the evaluator and
    the v2 API exactly as they were: a parked playlist is simply a
    disabled one.
    """
    from anthias_server.app.models import (
        IDLE_TIMEOUT_S_DEFAULT,
        IDLE_TIMEOUT_S_MAX,
        IDLE_TIMEOUT_S_MIN,
        LOOPS_MAX,
        REFRESH_INTERVAL_S_MAX,
        Asset,
        append_playlist_to_default,
    )

    forest = _Forest()
    default = forest.default

    # A playlist with no parent plays (it is a root for the evaluator)
    # but has no row anywhere on this page. Give it one. Creation and
    # un-nesting already do; this covers a restored or hand-edited
    # database.
    parented = {
        item.child_playlist_id
        for items in forest.items.values()
        for item in items
        if item.child_playlist_id is not None
    }
    strays = [
        playlist
        for playlist in forest.playlists.values()
        if not playlist.is_default and playlist.playlist_id not in parented
    ]
    if strays:
        for playlist in strays:
            append_playlist_to_default(playlist)
        forest = _Forest()
        default = forest.default

    enabled_entries: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    enabled_seconds = 0
    for entry in forest.node(default)['entries']:
        child = entry['child']
        if child is None:
            enabled_entries.append(entry)
            if entry['asset'].is_enabled:
                enabled_seconds += (
                    entry['item'].effective_duration()
                    * entry['item'].effective_loops()
                )
            continue
        child['item'] = entry['item']
        cards.append(child)
        if child['playlist'].is_enabled:
            enabled_entries.append(entry)
            enabled_seconds += child['total_seconds']
    cards.sort(
        key=lambda node: (
            (node['playlist'].name or '').lower(),
            node['playlist'].playlist_id,
        )
    )

    # Where each asset is used: "Enabled" first, then playlists by name.
    uses: dict[str, dict[str, int]] = {}
    for playlist_id, items in forest.items.items():
        for item in items:
            if item.asset_id is not None:
                counts = uses.setdefault(str(item.asset_id), {})
                counts[playlist_id] = counts.get(playlist_id, 0) + 1

    # Playlists that play: Enabled itself, and every playlist reached
    # from it through playlists that are all switched on. A slot in
    # any other playlist is kept but not on screen.
    playing: set[str] = set()

    def reach(playlist_id: str) -> None:
        if playlist_id in playing:
            return
        playing.add(playlist_id)
        for item in forest.items.get(playlist_id, []):
            child = forest.playlists.get(item.child_playlist_id or '')
            if child is not None and child.is_enabled:
                reach(child.playlist_id)

    reach(default.playlist_id)

    def use_rows(asset_id: str) -> list[dict[str, Any]]:
        rows = []
        for playlist_id, count in uses.get(asset_id, {}).items():
            playlist = forest.playlists.get(playlist_id)
            if playlist is None:
                continue
            rows.append(
                {
                    'label': 'Enabled'
                    if playlist.is_default
                    else playlist.name,
                    'count': count,
                    'is_enabled_list': playlist.is_default,
                    'plays': playlist_id in playing,
                }
            )
        rows.sort(
            key=lambda row: (not row['is_enabled_list'], row['label'].lower())
        )
        return rows

    library = []
    for asset in Asset.objects.order_by('library_order', 'name', 'asset_id'):
        rows = use_rows(asset.asset_id)
        library.append(
            {
                'asset': asset,
                'uses': rows,
                'use_summary': ', '.join(
                    row['label']
                    + (f' ×{row["count"]}' if row['count'] > 1 else '')
                    for row in rows
                ),
            }
        )

    def options(node: dict[str, Any], depth: int) -> list[dict[str, Any]]:
        rows = [
            {
                'playlist_id': node['playlist'].playlist_id,
                'label': node['playlist'].name,
                'depth': depth,
            }
        ]
        for entry in node['entries']:
            if entry['child'] is not None:
                rows.extend(options(entry['child'], depth + 1))
        return rows

    return {
        'default_playlist': default,
        'enabled_entries': enabled_entries,
        'enabled_seconds': enabled_seconds,
        # Enabled's shuffle switch is the device setting; a playlist's
        # is its own column (playlist_eval.shuffles).
        'enabled_shuffle': bool(settings['shuffle_playlist']),
        'playlist_cards': cards,
        'library': library,
        # Every list a slot can go to, for the bulk bar: Enabled first,
        # then the playlists in tree order.
        'playlist_options': [
            {
                'playlist_id': default.playlist_id,
                'label': 'Enabled',
                'depth': 0,
            }
        ]
        + [row for card in cards for row in options(card, 0)],
        # ISO weekday numbering (1=Mon..7=Sun), matching
        # Asset/Playlist.play_days semantics.
        'week_days': [
            (1, 'Mon'),
            (2, 'Tue'),
            (3, 'Wed'),
            (4, 'Thu'),
            (5, 'Fri'),
            (6, 'Sat'),
            (7, 'Sun'),
        ],
        # Render the auto-refresh input's ``max`` attribute from the
        # same constant the v2 serializer / form handler use, so the
        # client-side and server-side caps can't drift.
        'refresh_interval_s_max': REFRESH_INTERVAL_S_MAX,
        # Same single-source-of-truth posture for the Loops inputs in
        # the rows and in the edit + bulk-edit modals.
        'loops_max': LOOPS_MAX,
        'idle_timeout_s_min': IDLE_TIMEOUT_S_MIN,
        'idle_timeout_s_max': IDLE_TIMEOUT_S_MAX,
        'idle_timeout_s_default': IDLE_TIMEOUT_S_DEFAULT,
    }


def playing() -> dict[str, Any]:
    """The Playing tab: what is on screen and the sequence it is in.

    ``sequence`` is the Enabled list as read-only rows. A playlist row
    carries its content as ``children`` (same shape, any depth) for
    the chevron to open. ``is_playing`` marks the slot on screen and
    every playlist row above it; ``is_next`` marks the slot the viewer
    says comes next. Rows that are listed but will not play right now
    carry a short ``note`` and are dimmed.
    """
    forest = _Forest()
    state = _now_playing()
    now_asset = state['asset']
    playing_path = _occurrence_items(state['occurrence_id'])
    next_path = _occurrence_items(state['next_occurrence_id'])

    def rows_of(node: dict[str, Any], live: bool) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in node['entries']:
            item = entry['item']
            if entry['asset'] is not None:
                asset = entry['asset']
                note = ''
                if asset.is_processing:
                    note = 'Processing'
                elif not asset.is_enabled:
                    note = 'Off'
                elif not asset.is_active():
                    note = 'Outside its hours'
                rows.append(
                    {
                        'kind': 'asset',
                        'item': item,
                        'asset': asset,
                        'seconds': (
                            item.effective_duration() * item.effective_loops()
                        ),
                        'loops': item.effective_loops(),
                        'note': note,
                        'dimmed': bool(note) or not live,
                        'children': [],
                    }
                )
                continue
            child = entry['child']
            playlist = child['playlist']
            note = ''
            if not playlist.is_enabled:
                note = 'Off'
            elif not playlist.admits():
                note = 'Outside its hours'
            child_live = live and not note
            rows.append(
                {
                    'kind': 'playlist',
                    'item': item,
                    'playlist': playlist,
                    'seconds': child['total_seconds'],
                    'count': len(child['entries']),
                    'note': note,
                    'dimmed': not child_live,
                    'children': rows_of(child, child_live),
                }
            )
        return rows

    top = forest.node(forest.default)
    # A top-level playlist that is switched off is not in Enabled at
    # all, so it is not part of the sequence.
    top['entries'] = [
        entry
        for entry in top['entries']
        if entry['child'] is None or entry['child']['playlist'].is_enabled
    ]
    sequence = rows_of(top, True)

    def mark(rows: list[dict[str, Any]], path: list[int], key: str) -> bool:
        """Flag the rows along ``path`` (item ids, root first)."""
        if not path:
            return False
        for row in rows:
            if row['item'].id != path[0]:
                continue
            if len(path) == 1 or mark(row['children'], path[1:], key):
                row[key] = True
                return True
        return False

    def mark_first(rows: list[dict[str, Any]], asset_id: str) -> bool:
        """No slot known (an older viewer, or an asset the operator
        jumped to): flag the first slot of the asset that can play."""
        for row in rows:
            if row['kind'] == 'asset':
                if row['asset'].asset_id == asset_id and not row['dimmed']:
                    row['is_playing'] = True
                    return True
            elif mark_first(row['children'], asset_id):
                row['is_playing'] = True
                return True
        return False

    if now_asset is not None and not mark(
        sequence, playing_path, 'is_playing'
    ):
        mark_first(sequence, now_asset.asset_id)
    mark(sequence, next_path, 'is_next')

    return {
        'now_playing': now_asset,
        'up_next_name': state['up_next_name'],
        'sequence': sequence,
        'sequence_seconds': sum(
            row['seconds'] for row in sequence if not row['dimmed']
        ),
        'shuffle': bool(settings['shuffle_playlist']),
    }


def integrations() -> dict[str, Any]:
    data: dict[str, Any] = {'is_balena': is_balena_app()}
    if data['is_balena']:
        data.update(
            {
                'balena_device_id': getenv('BALENA_DEVICE_UUID'),
                'balena_app_id': getenv('BALENA_APP_ID'),
                'balena_app_name': getenv('BALENA_APP_NAME'),
                'balena_supervisor_version': getenv(
                    'BALENA_SUPERVISOR_VERSION'
                ),
                'balena_host_os_version': getenv('BALENA_HOST_OS_VERSION'),
                'balena_device_name_at_init': getenv(
                    'BALENA_DEVICE_NAME_AT_INIT'
                ),
            }
        )
    return data
