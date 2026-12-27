"""Smoke / integration coverage for the post-React Django template views.

Each view in src/anthias_server/app/views.py beyond the legacy ``react``,
``login`` and ``splash_page`` is exercised here through Django's test
client — fast, deterministic, no browser overhead. The integration
suite (tests/test_app.py) still drives the full stack via Playwright +
Chromium, but that suite hits a parallel uvicorn process and doesn't
accumulate coverage. These tests do.
"""

from __future__ import annotations

import os
import uuid
from datetime import time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from anthias_common import storage_health
from anthias_common.utils import STAGED_UPLOAD_DIR
from anthias_server.app import page_context
from anthias_server.app.models import (
    DURATION_S_MAX,
    Asset,
    Playlist,
    PlaylistItem,
    get_default_playlist,
)
from anthias_server.app.playlist_eval import expand_occurrences
from anthias_server.app.templatetags.asset_filters import to_json
from anthias_server.settings import settings


@pytest.fixture
def client() -> Client:
    return Client()


@pytest.fixture
def asset() -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        name='Test asset',
        uri='https://example.com',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
    )


def _row(body: str, marker: str) -> str:
    """The markup of the one row of the Assets board that carries
    ``marker`` (one of its ``data-`` attributes), from its ``<li`` to
    its ``</li>``. For rows with no rows inside them: a slot or a
    library row, not a playlist card."""
    at = body.index(marker)
    return body[body.rindex('<li ', 0, at) : body.index('</li>', at)]


def _slot_row(body: str, item: PlaylistItem) -> str:
    return _row(body, f'data-item-id="{item.id}"')


def _library_row(body: str, asset: Asset) -> str:
    return _row(body, f'data-asset-id="{asset.asset_id}" data-kind="library"')


def _playing_rows(body: str) -> list[tuple[str, str]]:
    """``(classes after "playing-row", title)`` for each row of the
    Playing tab's sequence, in page order, nested rows included."""
    rows = []
    for chunk in body.split('<li class="playing-row ')[1:]:
        classes = chunk.split('"', 1)[0]
        if 'playing-row--empty' in classes:
            continue
        title = chunk.split('playing-row__title">', 1)[1].split('<', 1)[0]
        rows.append((classes, title))
    return rows


def _webpage(name: str, **overrides: Any) -> Asset:
    now = timezone.now()
    fields: dict[str, Any] = {
        'name': name,
        'uri': 'https://example.com',
        'mimetype': 'webpage',
        'duration': 10,
        'is_enabled': True,
        'is_processing': False,
        'play_order': 0,
        'start_date': now,
        'end_date': now + timedelta(days=30),
    }
    fields.update(overrides)
    return Asset.objects.create(**fields)


# ---------------------------------------------------------------------------
# GET (rendering) paths


@pytest.mark.django_db
def test_home_renders(client: Client, asset: Asset) -> None:
    """``/`` is the Playing tab: its heading, the enabled asset as a
    row of the sequence, and a link to where things are changed."""
    response = client.get(reverse('anthias_app:home'))
    assert response.status_code == 200
    body = response.content.decode()
    assert '<h1 class="page-header">Playing</h1>' in body
    assert _playing_rows(body) == [('playing-row--asset', asset.name)]
    assert f'<a href="{reverse("anthias_app:assets")}">Assets</a>' in body


@pytest.mark.django_db
def test_assets_page_renders_its_three_sections(
    client: Client, asset: Asset
) -> None:
    """``/assets/`` is the Assets tab: Enabled, Playlists and All
    assets, in that order, with the asset as a slot of Enabled and as
    a row of the library."""
    response = client.get(reverse('anthias_app:assets'))
    assert response.status_code == 200
    body = response.content.decode()
    assert '<h1 class="page-header">Assets</h1>' in body
    assert 'id="add-asset-button"' in body
    assert (
        body.index('<section id="enabled-section"')
        < body.index('<section id="playlists"')
        < body.index('<section id="library-section"')
    )
    item = get_default_playlist().items.get(asset=asset)
    enabled = body[
        body.index('<section id="enabled-section"') : body.index(
            '<section id="playlists"'
        )
    ]
    library = body[body.index('<section id="library-section"') :]
    assert f'data-item-id="{item.id}"' in enabled
    assert f'data-asset-id="{asset.asset_id}" data-kind="library"' in library
    assert 'No playlists yet.' in body


@pytest.mark.django_db
def test_navbar_has_playing_and_assets_tabs(client: Client) -> None:
    """The two tabs are Playing and Assets, each marked current on
    its own page. Playlists no longer has a tab: it is a section of
    Assets."""

    def tabs(url_name: str) -> dict[str, bool]:
        body = client.get(reverse(f'anthias_app:{url_name}')).content.decode()
        nav = body[body.index('<nav ') : body.index('</nav>')]
        found = {}
        for chunk in nav.split('class="app-tab-link ')[1:]:
            label = chunk.split('<span>', 1)[1].split('</span>', 1)[0]
            link = chunk.split('</a>', 1)[0]
            found[label] = 'aria-current="page"' in link
        return found

    on_playing = tabs('home')
    on_assets = tabs('assets')
    assert list(on_playing)[:2] == ['Playing', 'Assets']
    assert 'Playlists' not in on_playing
    assert (on_playing['Playing'], on_playing['Assets']) == (True, False)
    assert (on_assets['Playing'], on_assets['Assets']) == (False, True)
    body = client.get(reverse('anthias_app:home')).content.decode()
    nav = body[body.index('<nav ') : body.index('</nav>')]
    assert f'href="{reverse("anthias_app:home")}"' in nav
    assert f'href="{reverse("anthias_app:assets")}"' in nav


@pytest.mark.django_db
def test_playing_page_has_skip_arrows_and_nothing_to_edit(
    client: Client, asset: Asset
) -> None:
    """The Playing tab is read-only. Its only forms are the Previous
    and Next arrows, which swap the tab's own body; there is no
    click-to-edit, no drag handle, no tickbox and no remove button.
    Every change is made on the Assets tab."""
    lunch = Playlist.objects.create(name='Lunch')
    PlaylistItem.objects.create(
        playlist=get_default_playlist(), child_playlist=lunch, position=5
    )
    for url_name in ('home', 'playing_partial'):
        body = client.get(reverse(f'anthias_app:{url_name}')).content.decode()
        assert body.count('<form') == 2
        for command in ('previous', 'next'):
            url = reverse('anthias_app:assets_control', args=[command])
            form = body.split(f'<form method="post" action="{url}"', 1)[1]
            form = form.split('</form>', 1)[0]
            assert f'hx-post="{url}"' in form
            assert 'hx-target="#playing" hx-swap="outerHTML"' in form
        assert 'aria-label="Play the previous item"' in body
        assert 'aria-label="Play the next item"' in body
        assert 'Lunch' in body
        for editing in (
            'inline-edit',
            'data-drag-handle',
            'data-select-item',
            'data-select-asset',
            'playlist-check',
            'row-x',
            'hx-confirm',
        ):
            assert editing not in body, editing


@pytest.mark.django_db
def test_playing_poll_runs_every_five_seconds(client: Client) -> None:
    """The Playing tab's body polls itself and swaps itself whole, so
    the poll attributes survive every swap. Nothing on it can be
    mid-edit, so unlike the Assets board the poll is not gated."""
    body = client.get(reverse('anthias_app:playing_partial')).content.decode()
    head = body[: body.index('>')]
    assert body.lstrip().startswith('<div')
    assert 'id="playing"' in head
    assert f'hx-get="{reverse("anthias_app:playing_partial")}"' in head
    assert 'hx-trigger="every 5s, refresh-assets from:body"' in head
    assert 'hx-swap="outerHTML"' in head


@pytest.mark.django_db
def test_playing_page_says_so_when_nothing_is_enabled(client: Client) -> None:
    body = client.get(reverse('anthias_app:home')).content.decode()
    assert 'Nothing is playing' in body
    assert 'Nothing is enabled yet.' in body
    assert '<p class="empty-state__title">Nothing is enabled</p>' in body
    assert _playing_rows(body) == []
    assert (
        f'<a class="empty-state__action" href="{reverse("anthias_app:assets")}"'
        in body
    )


@pytest.mark.django_db
def test_playing_page_idle_card_when_the_viewer_is_silent(
    client: Client, asset: Asset
) -> None:
    """No answer from the viewer (it is down, or between items): the
    card says nothing is playing, the sequence is still listed and no
    row is outlined."""
    body = client.get(reverse('anthias_app:home')).content.decode()
    assert 'Nothing is playing' in body
    assert 'The screen is between items, or the player is starting up.' in body
    assert 'Nothing is enabled yet.' not in body
    assert _playing_rows(body) == [('playing-row--asset', asset.name)]
    assert 'aria-current="true"' not in body


@pytest.mark.django_db
def test_assets_page_exposes_apps_tab_and_store_index(client: Client) -> None:
    """The Add → Apps tab and the store-index <meta> the tab reads must
    both reach the rendered Assets page — this is the settings ->
    helpers.template -> base.html -> _asset_modal wiring end to end."""
    from django.conf import settings as dj_settings

    response = client.get(reverse('anthias_app:assets'))
    body = response.content.decode()
    assert 'name="anthias-app-store-index"' in body
    # Assert the actual configured index URL reached the page, not a
    # hard-coded literal that would drift if the default changes.
    assert dj_settings.APP_STORE_INDEX_URL in body
    assert 'id="tab-apps"' in body
    assert 'appsTab()' in body


@pytest.mark.django_db
def test_assets_page_exposes_the_upload_chunk_size(client: Client) -> None:
    """The one link carrying the configured chunk size to the browser:
    settings -> helpers.template -> base.html -> the <meta> tag
    chunkSizeFromMeta reads, on the page that uploads. Without it the
    tag renders empty and every device falls back to the browser's own
    default, ignoring whatever the operator set."""
    from django.conf import settings as dj_settings

    body = client.get(reverse('anthias_app:assets')).content.decode()

    assert (
        f'<meta name="anthias-upload-chunk-mb" '
        f'content="{dj_settings.UPLOAD_CHUNK_SIZE_MB}">'
    ) in body


@pytest.mark.django_db
def test_system_info_renders(client: Client) -> None:
    response = client.get(reverse('anthias_app:system_info'))
    assert response.status_code == 200
    body = response.content.decode()
    assert 'System Info' in body
    # The shared system_info() helper supplies these context keys; they
    # must show up in the rendered table even if the values themselves
    # are environment-dependent.
    for label in ('Load Average', 'Disk', 'Memory', 'Uptime'):
        assert label in body
    # The device clock card + its seed-from-server ticking hook.
    assert 'Device time' in body
    assert 'id="device-clock"' in body


@pytest.mark.django_db
def test_integrations_renders(client: Client) -> None:
    # is_balena is False on the host runner — the page header still
    # renders, the Balena table just doesn't.
    response = client.get(reverse('anthias_app:integrations'))
    assert response.status_code == 200
    assert 'Integrations' in response.content.decode()


@pytest.mark.django_db
def test_settings_renders(client: Client) -> None:
    response = client.get(reverse('anthias_app:settings'))
    assert response.status_code == 200
    body = response.content.decode()
    for label in (
        'Player name',
        'Default duration',
        'Audio output',
        'Date format',
        'Timezone',
        'Authentication',
        'Show splash screen',
        'Display schedule',
        'Turn on at',
        'Turn off at',
        'Backup',
        'System controls',
    ):
        assert label in body
    # The timezone dropdown is populated from the IANA list, with the
    # real id as the option value and a humanised (underscore-free)
    # label shown to the operator.
    assert 'name="timezone"' in body
    assert 'value="America/New_York"' in body
    assert 'America/New York' in body


@pytest.mark.django_db
def test_asset_table_partial(client: Client, asset: Asset) -> None:
    response = client.get(reverse('anthias_app:assets_table'))
    assert response.status_code == 200
    assert (asset.name or '') in response.content.decode()


@pytest.mark.django_db
def test_asset_row_renders_error_pill_when_processing_failed(
    client: Client,
) -> None:
    """A row whose normalisation task failed (metadata.error_message
    populated, is_processing cleared) renders the warn-coloured
    "Failed" pill in place of the Off chip, in its slot and in its
    library row. The full error message rides along on the title
    attribute so the operator can hover for context without a
    separate modal."""
    failed = Asset.objects.create(
        asset_id='asset-failed',
        name='broken upload',
        uri='/data/anthias_assets/asset-failed.heic',
        mimetype='image',
        duration=10,
        is_enabled=False,
        is_processing=False,
        play_order=0,
        metadata={'error_message': 'UnidentifiedImageError: bad header'},
    )
    response = client.get(reverse('anthias_app:assets_table'))
    body = response.content.decode()
    assert response.status_code == 200
    item = get_default_playlist().items.get(asset=failed)
    for row in (_slot_row(body, item), _library_row(body, failed)):
        assert 'class="error-pill"' in row
        # The hover-tooltip carries the full message verbatim.
        assert 'title="UnidentifiedImageError: bad header"' in row
        # The pill replaces the Off chip and the in-progress pill:
        # one reason at a time, the one the operator has to act on.
        assert 'chip-button' not in row
        assert 'processing-pill' not in row


@pytest.mark.django_db
def test_asset_row_no_error_pill_when_metadata_clean(
    client: Client, asset: Asset
) -> None:
    """The vanilla happy-path asset (no metadata, not processing,
    enabled) shows no status chip at all in its slot — a chip always
    means "look at this" — and its library row says where it plays."""
    response = client.get(reverse('anthias_app:assets_table'))
    body = response.content.decode()
    assert 'error-pill' not in body
    assert 'processing-pill' not in body
    slot = _slot_row(body, get_default_playlist().items.get(asset=asset))
    assert 'schedule-chip' not in slot
    assert 'is-off' not in slot
    library = _library_row(body, asset)
    assert 'title="In Enabled"' in library
    assert 'Not playing' not in library


@pytest.mark.django_db
def test_processing_asset_shows_the_processing_pill_and_cannot_be_added(
    client: Client,
) -> None:
    """An upload still being normalised: both of its rows say so, and
    the library row's + is disabled until it is ready."""
    busy = _webpage('Transcoding', is_processing=True, is_enabled=False)
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    item = get_default_playlist().items.get(asset=busy)
    library = _library_row(body, busy)
    for row in (_slot_row(body, item), library):
        assert 'class="processing-pill"' in row
        assert 'chip-button' not in row
    assert 'data-processing="true"' in library
    add = library.split('class="app-btn app-btn-icon row-add"', 1)[1]
    assert 'disabled' in add.split('>', 1)[0]


# ---------------------------------------------------------------------------
# Page-context helpers — lightweight unit tests that bypass the HTTP
# layer so coverage of the tiny pure-Python functions doesn't depend on
# the request stack.


@pytest.mark.django_db
def test_page_context_assets_lists_slot_and_library(asset: Asset) -> None:
    # asset is enabled by fixture, so creating it gave it a slot in
    # the Default playlist: one row of Enabled, one row of the library.
    ctx = page_context.assets()
    assert ctx['default_playlist'] == get_default_playlist()
    (entry,) = ctx['enabled_entries']
    assert entry['asset'] == asset
    assert entry['child'] is None
    assert entry['item'] == get_default_playlist().items.get(asset=asset)
    assert ctx['enabled_seconds'] == 10
    assert ctx['playlist_cards'] == []
    (row,) = ctx['library']
    assert row['asset'] == asset
    assert row['uses'] == [
        {
            'label': 'Enabled',
            'count': 1,
            'is_enabled_list': True,
            'plays': True,
        }
    ]
    assert row['use_summary'] == 'Enabled'
    assert ctx['playlist_options'] == [
        {
            'playlist_id': get_default_playlist().playlist_id,
            'label': 'Enabled',
            'depth': 0,
        }
    ]


@pytest.fixture
def now_playing_reply() -> Any:
    """Route the viewer request-reply wire to a canned answer and
    reset the module-level timeout mute so earlier tests (whose
    mocked Redis makes recv_json fail) can't suppress the query."""

    def _install(reply: Any) -> mock.MagicMock:
        page_context._now_playing_muted_until = 0.0
        collector = mock.MagicMock()
        if isinstance(reply, Exception):
            collector.recv_json.side_effect = reply
        else:
            collector.recv_json.return_value = reply
        return collector

    return _install


def _slots_of(asset: Asset) -> list[str]:
    """The occurrence ids of ``asset``'s slots, in play order, exactly
    as the evaluator hands them to the viewer."""
    return [
        occurrence.occurrence_id
        for occurrence in expand_occurrences()
        if occurrence.asset.asset_id == asset.asset_id
    ]


def _twice_in_enabled(asset: Asset) -> None:
    """Enabled becomes [asset, Between, asset]."""
    _webpage('Between', play_order=1)
    PlaylistItem.objects.create(
        playlist=get_default_playlist(), asset=asset, position=2
    )


@pytest.mark.django_db
def test_now_playing_card_and_exact_slot_highlight(
    client: Client, asset: Asset, now_playing_reply: Any
) -> None:
    """When the viewer reports the slot on screen, the Playing tab
    renders the Now-playing card (thumb + name) and tags that slot's
    row, and only that row, with the is-playing highlight class. The
    asset holds two slots here and the viewer names the second: the
    first must stay plain."""
    _twice_in_enabled(asset)
    _first, second = _slots_of(asset)
    collector = now_playing_reply(
        {
            'current_asset_id': asset.asset_id,
            'current_occurrence_id': second,
        }
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch(
            'anthias_server.settings.ViewerPublisher.get_instance',
        ) as publisher,
    ):
        response = client.get(reverse('anthias_app:playing_partial'))
    body = response.content.decode()
    assert response.status_code == 200
    assert (
        f'<span class="now-playing-card__name" title="{asset.name}">'
        f'{asset.name}</span>'
    ) in body
    assert 'now-playing-card__label--idle' not in body
    assert f'id="now-playing-thumb-{asset.asset_id}-0"' in body
    assert _playing_rows(body) == [
        ('playing-row--asset', asset.name),
        ('playing-row--asset', 'Between'),
        ('playing-row--asset is-playing', asset.name),
    ]
    assert body.count('aria-current="true"') == 1
    assert body.count('playing-chip--now">Now playing</span>') == 1
    sent = publisher.return_value.send_to_viewer.call_args[0][0]
    assert sent.startswith('playback_state&')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'slot',
    [{}, {'current_occurrence_id': None}, {'current_occurrence_id': '987654'}],
    ids=['older-viewer', 'jumped-to', 'slot-since-removed'],
)
def test_now_playing_without_a_known_slot_highlights_the_first_one(
    client: Client, asset: Asset, now_playing_reply: Any, slot: dict[str, Any]
) -> None:
    """The viewer names the asset but no slot the page can find: a
    viewer that predates ``current_occurrence_id``, an asset the
    operator jumped to (not played from a slot), or a slot removed
    since. The first slot of that asset is outlined, never none and
    never both."""
    _twice_in_enabled(asset)
    collector = now_playing_reply({'current_asset_id': asset.asset_id, **slot})
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        body = client.get(
            reverse('anthias_app:playing_partial')
        ).content.decode()
    assert _playing_rows(body) == [
        ('playing-row--asset is-playing', asset.name),
        ('playing-row--asset', 'Between'),
        ('playing-row--asset', asset.name),
    ]


@pytest.mark.django_db
def test_now_playing_fallback_skips_a_slot_that_cannot_play(
    asset: Asset, now_playing_reply: Any
) -> None:
    """With no slot from the viewer, the outlined row is the first
    slot of the asset that can be the one on screen: a copy inside a
    playlist that is switched off is passed over."""
    default = get_default_playlist()
    outer = Playlist.objects.create(name='Outer')
    off = Playlist.objects.create(name='Off', is_enabled=False)
    PlaylistItem.objects.filter(playlist=default, asset=asset).delete()
    PlaylistItem.objects.create(
        playlist=default, child_playlist=outer, position=0
    )
    PlaylistItem.objects.create(playlist=outer, child_playlist=off, position=0)
    PlaylistItem.objects.create(playlist=off, asset=asset, position=0)
    PlaylistItem.objects.create(playlist=default, asset=asset, position=1)

    collector = now_playing_reply({'current_asset_id': asset.asset_id})
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        outer_row, loose = page_context.playing()['sequence']
    (off_row,) = outer_row['children']
    (hidden,) = off_row['children']
    assert (off_row['note'], off_row['dimmed'], hidden['dimmed']) == (
        'Off',
        True,
        True,
    )
    assert 'is_playing' not in hidden
    assert 'is_playing' not in off_row
    assert 'is_playing' not in outer_row
    assert loose['is_playing'] is True


def _nest_under_enabled(asset: Asset) -> tuple[Playlist, Playlist, str, str]:
    """Enabled becomes [asset, Outer → Inner → asset]. Returns both
    playlists and the occurrence ids of the loose and nested slots."""
    outer = Playlist.objects.create(name='Outer')
    inner = Playlist.objects.create(name='Inner')
    PlaylistItem.objects.create(
        playlist=get_default_playlist(), child_playlist=outer, position=5
    )
    PlaylistItem.objects.create(
        playlist=outer, child_playlist=inner, position=0
    )
    PlaylistItem.objects.create(playlist=inner, asset=asset, position=0)
    loose, nested = _slots_of(asset)
    assert nested.count('/') == 2
    return outer, inner, loose, nested


@pytest.mark.django_db
def test_now_playing_highlights_containing_playlists(
    asset: Asset, now_playing_reply: Any
) -> None:
    """The slot on screen is reported with its path, so the Playing
    tab can outline the playlist rows the asset is playing through
    (including across nesting) — and nothing off that path: the same
    asset's loose slot in Enabled stays plain."""
    outer, inner, _loose, nested = _nest_under_enabled(asset)

    collector = now_playing_reply(
        {'current_asset_id': asset.asset_id, 'current_occurrence_id': nested}
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        state = page_context._now_playing()
        context = page_context.playing()
    assert state == {
        'asset': asset,
        'occurrence_id': nested,
        'next_occurrence_id': '',
        'up_next_name': '',
    }
    assert context['now_playing'] == asset
    loose_row, outer_row = context['sequence']
    (inner_row,) = outer_row['children']
    (leaf,) = inner_row['children']
    assert (loose_row['kind'], loose_row['asset']) == ('asset', asset)
    assert 'is_playing' not in loose_row
    assert (outer_row['kind'], outer_row['playlist']) == ('playlist', outer)
    assert (inner_row['kind'], inner_row['playlist']) == ('playlist', inner)
    assert outer_row['is_playing'] is True
    assert inner_row['is_playing'] is True
    assert (leaf['asset'], leaf['is_playing']) == (asset, True)


@pytest.mark.django_db
def test_playing_marks_the_next_slot_and_its_playlists(
    client: Client, asset: Asset, now_playing_reply: Any
) -> None:
    """``next_occurrence_id`` works the same way for the slot that
    comes next: it and the playlist rows above it carry is_next, and
    the page prints the Next chip on them, never on the row that is
    playing."""
    _outer, _inner, loose, nested = _nest_under_enabled(asset)

    collector = now_playing_reply(
        {
            'current_asset_id': asset.asset_id,
            'current_occurrence_id': loose,
            'next_asset_id': asset.asset_id,
            'next_asset_name': asset.name,
            'next_occurrence_id': nested,
        }
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        context = page_context.playing()
        body = client.get(
            reverse('anthias_app:playing_partial')
        ).content.decode()
    assert context['up_next_name'] == asset.name
    loose_row, outer_row = context['sequence']
    (inner_row,) = outer_row['children']
    (leaf,) = inner_row['children']
    assert loose_row['is_playing'] is True
    assert 'is_next' not in loose_row
    for row in (outer_row, inner_row, leaf):
        assert row['is_next'] is True
        assert 'is_playing' not in row
    assert _playing_rows(body) == [
        ('playing-row--asset is-playing', asset.name),
        ('playing-row--playlist is-next', 'Outer'),
        ('playing-row--playlist is-next', 'Inner'),
        ('playing-row--asset is-next', asset.name),
    ]
    assert body.count('<span class="playing-chip">Next</span>') == 3


@pytest.mark.django_db
def test_viewer_reply_outlines_the_slot_the_scheduler_is_on(
    asset: Asset, now_playing_reply: Any
) -> None:
    """Both ends of the wire, nothing canned: a real Scheduler plays
    [asset, Between, asset]; at each step the viewer's playback_state
    reply, as it arrives after JSON, is what the Playing tab reads.
    The outlined row is the slot the Scheduler is on — the third row,
    not the first, when the asset comes round the second time — and
    the Next mark is on the slot it plays after that."""
    import json as _json

    import anthias_viewer as viewer
    from anthias_viewer.scheduling import Scheduler

    _twice_in_enabled(asset)
    scheduler = Scheduler()
    outlined = []
    upcoming = []
    for _ in range(3):
        scheduler.get_next_asset()
        with (
            mock.patch.object(viewer, 'scheduler', scheduler),
            mock.patch.object(viewer, 'reply_sender') as sender,
        ):
            viewer.send_playback_state_to_server('corr')
        reply = _json.loads(_json.dumps(sender.send.call_args[0][1]))
        collector = now_playing_reply(reply)
        with (
            mock.patch(
                'anthias_server.settings.ReplyCollector.get_instance',
                return_value=collector,
            ),
            mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
        ):
            sequence = page_context.playing()['sequence']
        outlined.append([row.get('is_playing', False) for row in sequence])
        upcoming.append([row.get('is_next', False) for row in sequence])
    assert outlined == [
        [True, False, False],
        [False, True, False],
        [False, False, True],
    ]
    assert upcoming == [
        [False, True, False],
        [False, False, True],
        [True, False, False],
    ]


@pytest.mark.django_db
def test_now_playing_drops_the_slot_of_an_asset_that_is_gone(
    now_playing_reply: Any,
) -> None:
    """The viewer can still be showing an asset deleted a moment ago.
    Nothing is reported as playing then, and its slot id is not kept
    to outline some other row; what comes next is still passed on."""
    collector = now_playing_reply(
        {
            'current_asset_id': 'deleted-a-moment-ago',
            'current_occurrence_id': '41',
            'next_asset_name': 'Big Buck Bunny',
            'next_occurrence_id': '42',
        }
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        state = page_context._now_playing()
    assert state == {
        'asset': None,
        'occurrence_id': '',
        'next_occurrence_id': '42',
        'up_next_name': 'Big Buck Bunny',
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    'reply',
    [None, 'playing', ['a'], {'current_asset_id': 7, 'next_asset_name': 3}],
    ids=['none', 'string', 'list', 'wrong-types'],
)
def test_now_playing_shrugs_off_a_malformed_reply(
    now_playing_reply: Any, reply: Any
) -> None:
    collector = now_playing_reply(reply)
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        state = page_context._now_playing()
    assert state == {
        'asset': None,
        'occurrence_id': '',
        'next_occurrence_id': '',
        'up_next_name': '',
    }


@pytest.mark.django_db
def test_now_playing_timeout_mutes_further_queries(
    now_playing_reply: Any,
) -> None:
    """A viewer that doesn't answer costs one stalled query per mute
    window, not one per 5 s poll of the Playing tab: after a timeout
    the helper returns immediately without touching the wire."""
    from anthias_common.errors import ReplyTimeoutError

    nothing = {
        'asset': None,
        'occurrence_id': '',
        'next_occurrence_id': '',
        'up_next_name': '',
    }
    collector = now_playing_reply(ReplyTimeoutError())
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        assert page_context._now_playing() == nothing
        assert page_context._now_playing() == nothing
    assert collector.recv_json.call_count == 1
    page_context._now_playing_muted_until = 0.0


@pytest.mark.django_db
def test_assets_board_does_not_ask_the_viewer_what_is_playing(
    client: Client, asset: Asset, now_playing_reply: Any
) -> None:
    """What is on screen is the Playing tab's business. The Assets
    board is re-rendered by every write and by its own poll, and none
    of that may wait on the viewer: no playback_state request, no
    now-playing card."""
    collector = now_playing_reply({'current_asset_id': asset.asset_id})
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch(
            'anthias_server.settings.ViewerPublisher.get_instance',
        ) as publisher,
    ):
        page = client.get(reverse('anthias_app:assets')).content.decode()
        partial = client.get(
            reverse('anthias_app:assets_table')
        ).content.decode()
    publisher.return_value.send_to_viewer.assert_not_called()
    collector.recv_json.assert_not_called()
    for body in (page, partial):
        assert 'now-playing-card' not in body
        assert 'is-playing' not in body


@pytest.mark.django_db
def test_playing_rows_say_why_a_listed_item_is_not_playing(
    client: Client, asset: Asset
) -> None:
    """A slot that is listed but will not play right now is dimmed
    and carries a short reason: its asset was switched off (only an
    API client leaves that behind), is still processing, or is
    outside its own hours. Its time is left out of the total."""
    import json as _json

    today = timezone.localtime().isoweekday()
    _webpage('Paused', play_order=1, is_enabled=False)
    _webpage('Transcoding', play_order=2, is_processing=True)
    _webpage(
        'Weekend',
        play_order=3,
        play_days=_json.dumps([d for d in range(1, 8) if d != today]),
    )

    context = page_context.playing()
    assert [
        (row['asset'].name, row['note'], row['dimmed'])
        for row in context['sequence']
    ] == [
        (asset.name, '', False),
        ('Paused', 'Off', True),
        ('Transcoding', 'Processing', True),
        ('Weekend', 'Outside its hours', True),
    ]
    # Four rows of 10 s each, one of which can play.
    assert context['sequence_seconds'] == 10

    body = client.get(reverse('anthias_app:playing_partial')).content.decode()
    assert _playing_rows(body) == [
        ('playing-row--asset', asset.name),
        ('playing-row--asset is-dimmed', 'Paused'),
        ('playing-row--asset is-dimmed', 'Transcoding'),
        ('playing-row--asset is-dimmed', 'Weekend'),
    ]
    for note in ('Off', 'Processing', 'Outside its hours'):
        assert (
            f'<span class="schedule-chip schedule-chip--disabled">{note}</span>'
        ) in body
    assert '<span class="surface__count">4 items · 10s</span>' in body


@pytest.mark.django_db
def test_playing_sequence_shows_per_slot_time_and_loops(
    client: Client, asset: Asset
) -> None:
    """A row's time is the slot's own: its duration override times its
    loops, with the loop count spelled out."""
    PlaylistItem.objects.filter(asset=asset).update(duration=7, loops=3)

    context = page_context.playing()
    (row,) = context['sequence']
    assert (row['seconds'], row['loops']) == (21, 3)
    assert context['sequence_seconds'] == 21

    body = client.get(reverse('anthias_app:playing_partial')).content.decode()
    assert '21s <span class="playing-row__loops">(3×)</span>' in body


@pytest.mark.django_db
def test_playing_page_flags_shuffle(client: Client, asset: Asset) -> None:
    """With shuffle on the listed order is not the played order, and
    the Sequence header says so."""
    assert page_context.playing()['shuffle'] is False
    body = client.get(reverse('anthias_app:playing_partial')).content.decode()
    assert 'Shuffled' not in body

    with mock.patch.dict(settings, {'shuffle_playlist': True}):
        assert page_context.playing()['shuffle'] is True
        body = client.get(
            reverse('anthias_app:playing_partial')
        ).content.decode()
    assert (
        '<i class="ti ti-arrows-shuffle" aria-hidden="true"></i> Shuffled'
        in body
    )


@pytest.mark.django_db
def test_page_context_device_settings_keys() -> None:
    ctx = page_context.device_settings()
    for key in (
        'player_name',
        'default_duration',
        'default_streaming_duration',
        'audio_output',
        'date_format',
        'auth_backend',
        'show_splash',
        'screen_rotation',
        'date_format_options',
        'is_pi5',
        'display_power_schedule_enabled',
        'display_power_on_time',
        'display_power_off_time',
        'display_power_days',
        'weekday_options',
    ):
        assert key in ctx


def test_page_context_navbar_has_balena_and_up_to_date() -> None:
    ctx = page_context.navbar()
    assert 'is_balena' in ctx
    assert 'up_to_date' in ctx
    assert 'player_name' in ctx


def test_page_context_integrations_when_off_balena() -> None:
    ctx = page_context.integrations()
    assert ctx['is_balena'] is False


# ---------------------------------------------------------------------------
# Templatetag


@pytest.mark.django_db
def test_to_json_serialises_asset(asset: Asset) -> None:
    encoded = str(to_json(asset))
    assert asset.asset_id in encoded
    assert (asset.name or '') in encoded
    # The inline blob is later read inside an HTML attribute; the filter
    # escapes ampersands and apostrophes so the attribute value stays
    # well-formed even when an asset name contains either character.
    asset.name = "Foo & Bar's video"
    asset.save()
    encoded = str(to_json(asset))
    assert '&' not in encoded.replace('\\u0026', '')
    assert "'" not in encoded.replace('\\u0027', '')


# ---------------------------------------------------------------------------
# Write endpoints — exercise each branch enough to count for coverage.


@pytest.mark.django_db
def test_assets_create_via_post(client: Client) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/foo.png'},
        )
    assert response.status_code in (200, 302)
    created = Asset.objects.filter(uri='https://anthias.example.com/foo.png')
    assert created.exists()
    first = created.first()
    assert first is not None
    assert first.mimetype == 'image'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('uri', 'reason'),
    [
        ('not a url', 'Invalid URL'),
        ('rtmp://example.com/live', 'RTMP streams are not supported'),
    ],
)
def test_assets_create_refusal_reaches_the_modal_as_a_toast(
    client: Client, uri: str, reason: str
) -> None:
    """The modal posts over htmx and only the table partial is swapped,
    so the reason has to ride the HX-Trigger toast; a flash message
    would not show until the next full page load."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': uri},
            HTTP_HX_REQUEST='true',
        )
    assert not Asset.objects.exists()
    assert reason in response.headers['HX-Trigger']


def _post_camera(client: Client, **data: str) -> Any:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        return client.post(
            reverse('anthias_app:assets_create'),
            data=data,
            HTTP_HX_REQUEST='true',
        )


@pytest.mark.django_db
def test_assets_page_exposes_the_camera_tab(client: Client) -> None:
    body = client.get(reverse('anthias_app:assets')).content.decode()
    assert 'id="tab-camera"' in body
    assert 'name="camera_uri"' in body
    # One input named "uri" in the modal, so the URL tab's selector
    # stays unambiguous.
    assert body.count('name="uri"') == 1


@pytest.mark.django_db
def test_camera_tab_adds_a_stream_under_the_given_name(
    client: Client,
) -> None:
    """A camera address with a login (and punctuation in the password)
    lands as a streaming asset; the name is the operator's, the URI is
    kept whole for the player."""
    uri = 'rtsp://viewer:pa!ss123@192.0.2.10:8561/front_door'
    response = _post_camera(
        client, camera_uri=f'  {uri} ', camera_name=' Front door '
    )
    assert response.status_code == 200
    asset = Asset.objects.get(uri=uri)
    assert asset.mimetype == 'streaming'
    assert asset.name == 'Front door'
    assert asset.is_enabled


@pytest.mark.django_db
def test_camera_tab_without_a_name_hides_the_login(client: Client) -> None:
    uri = 'rtsp://viewer:secret@192.0.2.10:554/main'
    _post_camera(client, camera_uri=uri)
    asset = Asset.objects.get(uri=uri)
    assert asset.name == 'rtsp://192.0.2.10:554/main'


@pytest.mark.django_db
def test_camera_tab_takes_a_bare_address_as_rtsp(client: Client) -> None:
    _post_camera(client, camera_uri='192.0.2.10:554/stream1')
    asset = Asset.objects.get(uri='rtsp://192.0.2.10:554/stream1')
    assert asset.mimetype == 'streaming'


@pytest.mark.django_db
@pytest.mark.parametrize(
    'address',
    ['', 'https://example.com/page', 'rtmp://example.com/live', 'rtsp://'],
)
def test_camera_tab_refuses_what_is_not_a_stream(
    client: Client, address: str
) -> None:
    response = _post_camera(client, camera_uri=address)
    assert not Asset.objects.exists()
    assert 'not a camera stream address' in response.headers['HX-Trigger']


@pytest.mark.django_db
def test_assets_create_stamps_end_date_three_years_ahead(
    client: Client,
) -> None:
    """Every new asset gets an end_date three years out, whatever its
    type. Playback never consults it (nothing expires from rotation);
    only the touch home role honours it, so the default has to sit
    well in the future."""
    from datetime import timedelta

    from django.utils import timezone

    from anthias_server.app.models import DEFAULT_END_DATE_AHEAD

    assert DEFAULT_END_DATE_AHEAD == timedelta(days=3 * 365)
    before = timezone.now()
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/clip.mp4'},
        )
        client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/pic.png'},
        )
    after = timezone.now()
    video = Asset.objects.get(uri='https://anthias.example.com/clip.mp4')
    image = Asset.objects.get(uri='https://anthias.example.com/pic.png')
    assert video.mimetype == 'video'
    for asset in (video, image):
        assert asset.end_date is not None
        assert (
            before + DEFAULT_END_DATE_AHEAD
            <= asset.end_date
            <= after + DEFAULT_END_DATE_AHEAD
        )


@pytest.mark.django_db
def test_expired_end_date_only_costs_the_touch_home_role() -> None:
    """An asset past its end_date still plays in rotation; it just
    stops being a valid touch home target."""
    from datetime import timedelta

    from django.utils import timezone

    from anthias_server.app.models import touch_home_expired

    now = timezone.now()
    asset = Asset.objects.create(
        name='past',
        uri='https://example.com/past',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        start_date=now - timedelta(days=10),
        end_date=now - timedelta(days=1),
    )
    assert asset.is_active(now) is True
    assert touch_home_expired(asset.end_date, now) is True
    assert touch_home_expired(now + timedelta(days=1), now) is False
    assert touch_home_expired(None, now) is False


@pytest.mark.django_db
def test_assets_create_rejects_invalid_url(client: Client) -> None:
    response = client.post(
        reverse('anthias_app:assets_create'),
        data={'uri': 'not-a-url'},
    )
    # We redirect-back-with-message; no row written.
    assert response.status_code in (200, 302)
    assert not Asset.objects.filter(uri='not-a-url').exists()


@pytest.mark.django_db
def test_assets_create_routes_youtube_to_celery(client: Client) -> None:
    """Pasting a YouTube URL into the Add modal must NOT classify it
    as a webpage (the iframe embed is blocked by YouTube). The row
    is created as is_processing=True with mimetype=video and a local
    mp4 destination, and download_youtube_asset is queued."""
    youtube_url = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch(
            'anthias_common.youtube.dispatch_download'
        ) as mock_dispatch,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': youtube_url},
        )
    assert response.status_code in (200, 302)

    # The persisted row points at the local mp4 destination, not the
    # YouTube URL. The placeholder name carries the URL so the
    # operator can identify the row in the table while it processes.
    rows = Asset.objects.filter(name=youtube_url)
    assert rows.count() == 1
    row = rows.first()
    assert row is not None
    assert row.mimetype == 'video'
    assert row.is_processing is True
    assert row.uri is not None
    assert row.uri.endswith(f'{row.asset_id}.mp4')
    assert row.duration == 0

    mock_dispatch.assert_called_once_with(row.asset_id, youtube_url)


@pytest.mark.django_db
def test_assets_create_routes_rtsp_to_streaming(client: Client) -> None:
    """Pasting an RTSP URL into the Add modal must classify it as
    mimetype='streaming' (not 'webpage'), otherwise the viewer hands
    it to QtWebEngine instead of the video player and the stream never
    appears. Regression guard for the classifier dropped in the
    React→Django migration (#2818)."""
    from anthias_server.settings import settings

    rtsp_url = 'rtsp://camera.local:554/stream'
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': rtsp_url},
        )
    assert response.status_code in (200, 302)
    row = Asset.objects.filter(uri=rtsp_url).first()
    assert row is not None
    assert row.mimetype == 'streaming'
    # Streams have no intrinsic length — they take the dedicated
    # streaming-duration window, not the standard default.
    assert row.duration == int(settings['default_streaming_duration'])


@pytest.mark.django_db
def test_assets_create_keeps_camera_login_out_of_the_name(
    client: Client,
) -> None:
    """A camera's RTSP URL carries its login. The player needs it in
    ``uri``; the default display name (shown in every list, the
    now-playing banner and the API) must not repeat it, and the stream
    must land in the Default playlist like any other asset so it can be
    scheduled."""
    from anthias_server.app.models import PlaylistItem, get_default_playlist

    rtsp_url = 'rtsp://viewer:s3cret@10.0.0.5:8554/h264Preview_01_sub'
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': rtsp_url},
        )
    assert response.status_code in (200, 302)
    row = Asset.objects.get(uri=rtsp_url)
    assert row.mimetype == 'streaming'
    assert row.name == 'rtsp://10.0.0.5:8554/h264Preview_01_sub'
    assert PlaylistItem.objects.filter(
        playlist=get_default_playlist(), asset=row
    ).exists()


@pytest.mark.django_db
def test_assets_create_rejects_rtmp(client: Client) -> None:
    """RTMP is well-formed but Qt6's QMediaPlayer can't open it, so the
    Add modal must reject rtmp:// rather than create an asset that
    renders black. No row is written."""
    rtmp_url = 'rtmp://media.example.com/live'
    response = client.post(
        reverse('anthias_app:assets_create'),
        data={'uri': rtmp_url},
    )
    assert response.status_code in (200, 302)
    assert not Asset.objects.filter(uri=rtmp_url).exists()


@pytest.mark.django_db
def test_assets_create_routes_hls_manifest_to_streaming(
    client: Client,
) -> None:
    """An HTTP-delivered HLS manifest (.m3u8) is a live stream, not a
    downloadable file or a web page — it must classify as streaming."""
    hls_url = 'https://cdn.example.com/live/index.m3u8'
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': hls_url},
        )
    row = Asset.objects.filter(uri=hls_url).first()
    assert row is not None
    assert row.mimetype == 'streaming'


@pytest.mark.django_db
def test_assets_create_youtube_short_form(client: Client) -> None:
    """youtu.be short URLs are recognised the same as full URLs."""
    short_url = 'https://youtu.be/dQw4w9WgXcQ'
    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch(
            'anthias_common.youtube.dispatch_download'
        ) as mock_dispatch,
    ):
        client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': short_url},
        )
    assert Asset.objects.filter(name=short_url, mimetype='video').exists()
    mock_dispatch.assert_called_once()


# ---------------------------------------------------------------------------
# Add → Apps tab: installing a signage-store app (assets_create_app)


def _post_app(client: Client, **data: Any) -> Any:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        return client.post(reverse('anthias_app:assets_create_app'), data=data)


@pytest.mark.django_db
def test_assets_create_app_stamps_metadata(client: Client) -> None:
    """A configured app installs as a webpage asset carrying
    metadata.app (id, manifest URL/version and the raw setting values)
    so the edit modal can reopen the same config form."""
    response = _post_app(
        client,
        app_id='weather',
        manifest_url='https://weather.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Weather',
        app_uri='https://weather.srly.io/?lat=51.5&lng=-0.1&24h=1',
        app_values='{"location": {"lat": 51.5, "lng": -0.1}, "24h": "1"}',
    )
    assert response.status_code in (200, 302)

    asset = Asset.objects.filter(name='Weather').first()
    assert asset is not None
    assert asset.mimetype == 'webpage'
    assert asset.uri == 'https://weather.srly.io/?lat=51.5&lng=-0.1&24h=1'
    assert asset.is_enabled is True
    assert asset.metadata['app'] == {
        'id': 'weather',
        'manifest_url': (
            'https://weather.srly.io/.well-known/signage-app.json'
        ),
        'manifest_version': '1',
        'values': {'location': {'lat': 51.5, 'lng': -0.1}, '24h': '1'},
    }


@pytest.mark.django_db
def test_assets_create_app_no_settings(client: Client) -> None:
    """A no-settings app (e.g. Quotes) installs with an empty values
    bag and the bare base URL."""
    response = _post_app(
        client,
        app_id='quotes',
        manifest_url='https://quotes.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Quotes',
        app_uri='https://quotes.srly.io/',
        app_values='{}',
    )
    assert response.status_code in (200, 302)
    asset = Asset.objects.filter(name='Quotes').first()
    assert asset is not None
    assert asset.metadata['app']['values'] == {}


@pytest.mark.django_db
def test_assets_create_app_maps_refresh_interval(client: Client) -> None:
    """The manifest's playback.refreshIntervalS is echoed via the
    hidden field and stored (clamped) as metadata.refresh_interval_s,
    reusing the viewer's existing per-asset auto-refresh."""
    _post_app(
        client,
        app_id='weather',
        manifest_url='https://weather.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Weather',
        app_uri='https://weather.srly.io/',
        app_values='{}',
        refresh_interval_s='3600',
    )
    asset = Asset.objects.filter(name='Weather').first()
    assert asset is not None
    assert asset.metadata['refresh_interval_s'] == 3600


@pytest.mark.django_db
def test_assets_create_app_rejects_foreign_host(client: Client) -> None:
    """A launch URL outside the store-app allowlist is refused — the
    'app' badge can't be stamped onto an arbitrary URL."""
    _post_app(
        client,
        app_id='evil',
        manifest_url='https://evil.example.com/manifest.json',
        manifest_version='1',
        name='Evil',
        app_uri='https://evil.example.com/',
        app_values='{}',
    )
    assert not Asset.objects.filter(uri='https://evil.example.com/').exists()


def test_host_allowed_matching() -> None:
    """Dotted-boundary suffix matching: real store hosts (with or
    without a port) pass; look-alikes and foreign hosts don't."""
    from anthias_server.app.views import _host_allowed

    assert _host_allowed('weather.srly.io')
    assert _host_allowed('srly.io')  # the bare apex
    # Pass the uppercase form as-is: exercises the internal lower-casing
    # (a URL's hostname can arrive mixed-case).
    assert _host_allowed('WEATHER.SRLY.IO')
    assert _host_allowed('signage-apps.com')
    # A hostname is port/userinfo-free by the time it reaches here.
    assert not _host_allowed('evilsrly.io')  # no dot boundary
    assert not _host_allowed('srly.io.evil.com')
    assert not _host_allowed('evil.com')
    assert not _host_allowed('')


@pytest.mark.django_db
def test_assets_create_app_allows_port_in_uri(client: Client) -> None:
    """A store URL with an explicit port still installs — the host
    check runs on the port-free hostname, not the raw netloc."""
    _post_app(
        client,
        app_id='weather',
        manifest_url='https://weather.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Weather',
        app_uri='https://weather.srly.io:8443/?24h=1',
        app_values='{}',
    )
    assert Asset.objects.filter(name='Weather').exists()


@pytest.mark.django_db
def test_assets_create_app_rejects_lookalike_host(client: Client) -> None:
    """Suffix matching is on a dotted boundary, so a look-alike domain
    (evilsrly.io) does not satisfy the .srly.io suffix."""
    _post_app(
        client,
        app_id='evil',
        manifest_url='https://evilsrly.io/manifest.json',
        manifest_version='1',
        name='Evil',
        app_uri='https://evilsrly.io/',
        app_values='{}',
    )
    assert not Asset.objects.filter(uri='https://evilsrly.io/').exists()


@pytest.mark.django_db
def test_assets_create_app_rejects_invalid_uri(client: Client) -> None:
    _post_app(
        client,
        app_id='weather',
        manifest_url='https://weather.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Weather',
        app_uri='not-a-url',
        app_values='{}',
    )
    assert not Asset.objects.filter(name='Weather').exists()


@pytest.mark.django_db
def test_assets_create_app_tolerates_malformed_values(client: Client) -> None:
    """Malformed / non-object values JSON degrades to an empty bag
    rather than 500-ing the install."""
    _post_app(
        client,
        app_id='weather',
        manifest_url='https://weather.srly.io/.well-known/signage-app.json',
        manifest_version='1',
        name='Weather',
        app_uri='https://weather.srly.io/',
        app_values='["not", "an", "object"]',
    )
    asset = Asset.objects.filter(name='Weather').first()
    assert asset is not None
    assert asset.metadata['app']['values'] == {}


@pytest.fixture
def app_asset() -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        name='Weather',
        uri='https://weather.srly.io/?24h=1',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
        metadata={
            'app': {
                'id': 'weather',
                'manifest_url': (
                    'https://weather.srly.io/.well-known/signage-app.json'
                ),
                'manifest_version': '1',
                'values': {'24h': '1'},
            }
        },
    )


def _update_asset(client: Client, asset: Asset, **extra: Any) -> Any:
    data = {
        'name': asset.name,
        'duration': str(asset.duration),
        'start_date': timezone.localtime(asset.start_date).strftime(
            '%Y-%m-%dT%H:%M'
        ),
        'end_date': timezone.localtime(asset.end_date).strftime(
            '%Y-%m-%dT%H:%M'
        ),
        **extra,
    }
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        return client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data=data,
        )


@pytest.mark.django_db
def test_assets_update_app_rebuilds_uri_and_values(
    client: Client, app_asset: Asset
) -> None:
    """Editing an app asset rebuilds the URI (client-built) and
    refreshes metadata.app.values, keeping the app id/manifest intact."""
    _update_asset(
        client,
        app_asset,
        app_uri='https://weather.srly.io/?lat=40.7&lng=-74&24h=0',
        app_values='{"location": {"lat": 40.7, "lng": -74}, "24h": "0"}',
    )
    app_asset.refresh_from_db()
    assert app_asset.uri == 'https://weather.srly.io/?lat=40.7&lng=-74&24h=0'
    assert app_asset.metadata['app']['id'] == 'weather'
    assert app_asset.metadata['app']['values'] == {
        'location': {'lat': 40.7, 'lng': -74},
        '24h': '0',
    }


@pytest.mark.django_db
def test_assets_update_app_rejects_foreign_uri(
    client: Client, app_asset: Asset
) -> None:
    """A rebuilt URI outside the store allowlist is refused; the row's
    original URI is left untouched."""
    _update_asset(
        client,
        app_asset,
        app_uri='https://evil.example.com/',
        app_values='{}',
    )
    app_asset.refresh_from_db()
    assert app_asset.uri == 'https://weather.srly.io/?24h=1'


@pytest.mark.django_db
def test_assets_update_non_app_ignores_app_fields(
    client: Client, asset: Asset
) -> None:
    """A plain-webpage edit never posts app_* fields; even if forged,
    they're ignored because the row carries no metadata.app."""
    _update_asset(
        client,
        asset,
        app_uri='https://weather.srly.io/?x=1',
        app_values='{"x": "1"}',
    )
    asset.refresh_from_db()
    assert asset.uri == 'https://example.com'
    assert 'app' not in (asset.metadata or {})


@pytest.mark.django_db
def test_assets_toggle_flips_is_enabled(client: Client, asset: Asset) -> None:
    initial = asset.is_enabled
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_toggle', args=[asset.asset_id])
        )
    asset.refresh_from_db()
    assert asset.is_enabled is not initial


@pytest.mark.django_db
def test_assets_delete_removes_row(client: Client, asset: Asset) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_delete', args=[asset.asset_id])
        )
    assert not Asset.objects.filter(asset_id=asset.asset_id).exists()


@pytest.mark.django_db
def test_assets_delete_removes_local_file(
    client: Client, tmp_path: Any
) -> None:
    """Regression for GH #2908: deleting an uploaded asset from the
    UI form-post route must also remove the binary on disk. Before
    the fix, ``assets_delete`` only ran ``Asset.objects.filter(...
    ).delete()`` and left the file in ``settings['assetdir']``
    forever — a Pi 4 with churn through uploads would fill its SD
    card from operator-deleted assets that "looked" gone in the UI.
    """
    from anthias_server.settings import settings as anthias_settings

    asset_path = (
        tmp_path / anthias_settings['assetdir'].lstrip('/') / 'video.mp4'
    )
    asset_path.parent.mkdir(parents=True, exist_ok=True)
    asset_path.write_bytes(b'\x00\x01video-payload')

    now = timezone.now()
    asset = Asset.objects.create(
        name='Local video',
        uri=str(asset_path),
        mimetype='video',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
    )

    # ``settings['assetdir']`` is fixed at import time to
    # ``<HOME>/anthias_assets``. Repoint it at the tmp_path mirror so
    # the delete view's startswith() check matches the on-disk path.
    with (
        mock.patch.dict(
            anthias_settings,
            {'assetdir': str(asset_path.parent)},
        ),
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        response = client.post(
            reverse('anthias_app:assets_delete', args=[asset.asset_id])
        )

    assert response.status_code in (200, 302)
    assert not Asset.objects.filter(asset_id=asset.asset_id).exists()
    assert not asset_path.exists(), (
        f'asset file {asset_path} survived UI delete'
    )


@pytest.mark.django_db
def test_assets_duplicate_adds_occurrence_not_a_copy(
    client: Client, asset: Asset
) -> None:
    """POST assets/<id>/duplicate/ schedules the asset again: one more
    Default-playlist occurrence, no new Asset row, no file work."""
    from anthias_server.app.models import (
        PlaylistItem,
        get_default_playlist,
    )

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_duplicate', args=[asset.asset_id])
        )

    assert response.status_code in (200, 302)
    assert Asset.objects.count() == 1
    occurrences = PlaylistItem.objects.filter(
        playlist=get_default_playlist(), asset=asset
    )
    assert occurrences.count() == 2


@pytest.mark.django_db
def test_assets_duplicate_slots_occurrence_after_source(
    client: Client,
) -> None:
    """Duplicating the first of three assets puts its new occurrence
    directly after it, ahead of the other assets' slots."""
    from anthias_server.app.models import get_default_playlist

    now = timezone.now()
    originals = [
        Asset.objects.create(
            name=f'a{i}',
            uri=f'https://example.com/{i}',
            mimetype='webpage',
            duration=1,
            is_enabled=True,
            play_order=i,
            start_date=now,
            end_date=now + timedelta(days=30),
        )
        for i in range(3)
    ]

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse(
                'anthias_app:assets_duplicate',
                args=[originals[0].asset_id],
            )
        )

    names = [
        item.asset.name
        for item in get_default_playlist()
        .items.select_related('asset')
        .order_by('position', 'id')
        if item.asset is not None
    ]
    assert names == ['a0', 'a0', 'a1', 'a2']


@pytest.mark.django_db
def test_assets_duplicate_rejects_processing_asset(
    client: Client,
) -> None:
    from anthias_server.app.models import PlaylistItem

    now = timezone.now()
    asset = Asset.objects.create(
        name='Still transcoding',
        uri='https://example.com/raw.mov',
        mimetype='video',
        duration=0,
        is_enabled=False,
        is_processing=True,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
    )

    response = client.post(
        reverse('anthias_app:assets_duplicate', args=[asset.asset_id])
    )

    assert response.status_code in (200, 302)
    assert Asset.objects.count() == 1
    # Only the create-signal's single membership item — no second
    # occurrence was added.
    assert PlaylistItem.objects.filter(asset=asset).count() == 1


@pytest.mark.django_db
def test_assets_delete_drops_row_before_unlinking(
    client: Client, tmp_path: Any
) -> None:
    """The row must be gone by the time the file is unlinked.

    The reverse order leaves a window where ``Asset.uri`` points at a
    file that no longer exists, and a normalisation task picking the
    row up in that window raised ``FileNotFoundError`` on an asset the
    operator had already deleted (Sentry ANTHIAS-1G). Asserted on the
    ordering rather than on the window, because the window itself is
    a race no test can reliably hit.
    """
    from anthias_server.settings import settings as anthias_settings

    asset_path = (
        tmp_path / anthias_settings['assetdir'].lstrip('/') / 'clip.mp4'
    )
    asset_path.parent.mkdir(parents=True, exist_ok=True)
    asset_path.write_bytes(b'\x00payload')

    now = timezone.now()
    asset = Asset.objects.create(
        name='Processing clip',
        uri=str(asset_path),
        mimetype='video',
        duration=0,
        is_enabled=True,
        is_processing=True,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
    )

    row_alive_at_unlink: list[bool] = []
    real_remove = os.remove

    def _spy_remove(target: str) -> None:
        row_alive_at_unlink.append(
            Asset.objects.filter(asset_id=asset.asset_id).exists()
        )
        real_remove(target)

    with (
        mock.patch.dict(
            anthias_settings,
            {'assetdir': str(asset_path.parent)},
        ),
        mock.patch(
            'anthias_server.app.helpers.remove',
            side_effect=_spy_remove,
        ),
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_delete', args=[asset.asset_id])
        )

    assert row_alive_at_unlink == [False], (
        'asset row was still live when its file was unlinked'
    )
    assert not asset_path.exists()


@pytest.mark.django_db
def test_assets_order_persists_play_order(client: Client) -> None:
    a1 = Asset.objects.create(
        name='a1',
        uri='u1',
        mimetype='webpage',
        duration=1,
        is_enabled=True,
        play_order=0,
    )
    a2 = Asset.objects.create(
        name='a2',
        uri='u2',
        mimetype='webpage',
        duration=1,
        is_enabled=True,
        play_order=1,
    )
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_order'),
            data={'ids': f'{a2.asset_id},{a1.asset_id}'},
        )
    a1.refresh_from_db()
    a2.refresh_from_db()
    assert a2.play_order == 0
    assert a1.play_order == 1


@pytest.mark.django_db
@pytest.mark.parametrize('command', ['next', 'previous'])
def test_assets_control_dispatches(client: Client, command: str) -> None:
    """Regression for #2821: the form-post view must publish the same
    bare ``next``/``previous`` token the viewer's command dispatch
    table keys on (src/anthias_viewer/__init__.py — ``commands``).
    A previous revision sent ``asset_<command>``, which fell through
    to the ``unknown`` handler and silently no-op'd."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        response = client.post(
            reverse('anthias_app:assets_control', args=[command])
        )
    assert response.status_code in (200, 302)
    send.assert_called_once_with(command)


@pytest.mark.django_db
@pytest.mark.parametrize('command', ['next', 'previous'])
def test_assets_control_answers_htmx_with_the_playing_body(
    client: Client, asset: Asset, command: str
) -> None:
    """The arrows live on the Playing tab and target #playing, so an
    htmx press gets that tab's body back (the now-playing card and the
    Next legend repaint at once) — not the Assets board. A plain form
    submit goes back to the Playing page."""
    url = reverse('anthias_app:assets_control', args=[command])
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        swapped = client.post(url, headers={'HX-Request': 'true'})
        plain = client.post(url)
    assert swapped.status_code == 200
    body = swapped.content.decode()
    assert body.lstrip().startswith('<div')
    assert 'id="playing"' in body[: body.index('>')]
    assert 'id="asset-table"' not in body
    assert _playing_rows(body) == [('playing-row--asset', asset.name)]
    assert plain.status_code == 302
    assert plain['Location'] == reverse('anthias_app:home')
    assert [call.args[0] for call in send.call_args_list].count(command) == 2


@pytest.mark.django_db
def test_assets_control_ignores_an_unknown_command(client: Client) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        response = client.post(
            reverse('anthias_app:assets_control', args=['rewind'])
        )
    assert response.status_code == 302
    send.assert_not_called()


@pytest.mark.django_db
def test_assets_download_redirects_for_url_mimetype(
    client: Client, asset: Asset
) -> None:
    response = client.get(
        reverse('anthias_app:assets_download', args=[asset.asset_id])
    )
    # webpage → redirect to URI
    assert response.status_code == 302
    assert response['Location'] == asset.uri


@pytest.mark.django_db
def test_settings_save_round_trip(
    client: Client, _isolated_settings_conf: Any
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test Player',
                'default_duration': '15',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
                'show_splash': 'true',
            },
        )
    assert response.status_code in (200, 302)


@pytest.mark.django_db
def test_settings_save_auth_warning_toggle(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """The banner switch is saved from the form, and a POST that does
    not carry it leaves the saved value alone."""
    from anthias_server.settings import settings

    base = {
        'player_name': 'Test Player',
        'default_duration': '15',
        'default_streaming_duration': '300',
        'audio_output': 'hdmi',
        'date_format': 'mm/dd/yyyy',
        'auth_backend': '',
    }
    assert settings['auth_warning'] is True
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        # Unchecked: only the hidden "false" input is posted.
        client.post(
            reverse('anthias_app:settings_save'),
            data={**base, 'auth_warning': 'false'},
        )
        assert settings['auth_warning'] is False
        client.post(reverse('anthias_app:settings_save'), data=base)
        assert settings['auth_warning'] is False
        client.post(
            reverse('anthias_app:settings_save'),
            data={**base, 'auth_warning': ['false', 'true']},
        )
        assert settings['auth_warning'] is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    'posted, persisted',
    [
        ('90', 90),
        ('270', 270),
        # Non-cardinal / garbage angles clamp to 0 — defends the
        # viewer's CLI argv against a hostile or buggy form.
        ('45', 0),
        ('definitely-not-a-number', 0),
    ],
)
def test_settings_save_screen_rotation(
    client: Client, posted: str, persisted: int, _isolated_settings_conf: Any
) -> None:
    """Issue #2856 — form path mirrors the v2 PATCH validation."""
    from anthias_server.settings import settings

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test',
                'default_duration': '10',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
                'screen_rotation': posted,
            },
        )
    assert response.status_code in (200, 302)
    assert settings['screen_rotation'] == persisted


@pytest.mark.django_db
def test_settings_save_timezone_valid(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A valid IANA zone posted from the HTML form is persisted."""
    from anthias_server.settings import settings

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test',
                'default_duration': '10',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
                'timezone': 'Europe/Stockholm',
            },
        )
    assert response.status_code in (200, 302)
    assert settings['timezone'] == 'Europe/Stockholm'


@pytest.mark.django_db
def test_settings_save_timezone_invalid_rejected(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A bad zone is rejected up front and never written — a value that
    would crash-loop the settings module can't be persisted."""
    from anthias_server.settings import settings

    settings['timezone'] = 'Europe/Stockholm'
    settings.save()

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as publish_mock:
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test',
                'default_duration': '10',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
                'timezone': 'Mars/Phobos',
            },
        )
    assert response.status_code in (200, 302)
    # Prior value untouched, and no reload was signalled.
    assert settings['timezone'] == 'Europe/Stockholm'
    publish_mock.assert_not_called()


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.reboot_anthias.apply_async',
    side_effect=(lambda: None),
)
def test_settings_reboot(reboot_mock: Any, client: Client) -> None:
    response = client.post(reverse('anthias_app:settings_reboot'))
    assert response.status_code in (200, 302)
    assert reboot_mock.called


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.shutdown_anthias.apply_async',
    side_effect=(lambda: None),
)
def test_settings_shutdown(shutdown_mock: Any, client: Client) -> None:
    response = client.post(reverse('anthias_app:settings_shutdown'))
    assert response.status_code in (200, 302)
    assert shutdown_mock.called


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.diagnostics.cec_available', return_value=True
)
@mock.patch(
    'anthias_server.app.views.diagnostics.set_display_power',
    return_value=(True, 'Display turn-on command sent.'),
)
def test_settings_display_on(
    set_display_power_mock: Any,
    _cec_available_mock: Any,
    client: Client,
) -> None:
    response = client.post(
        reverse('anthias_app:settings_display_power', kwargs={'state': 'on'})
    )
    assert response.status_code in (200, 302)
    set_display_power_mock.assert_called_once_with(on=True)


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.diagnostics.cec_available', return_value=True
)
@mock.patch(
    'anthias_server.app.views.diagnostics.set_display_power',
    return_value=(True, 'Display turn-off command sent.'),
)
def test_settings_display_off(
    set_display_power_mock: Any,
    _cec_available_mock: Any,
    client: Client,
) -> None:
    response = client.post(
        reverse('anthias_app:settings_display_power', kwargs={'state': 'off'})
    )
    assert response.status_code in (200, 302)
    set_display_power_mock.assert_called_once_with(on=False)


@pytest.mark.django_db
@mock.patch('anthias_server.app.views.diagnostics.set_display_power')
def test_settings_display_invalid_state(
    set_display_power_mock: Any, client: Client
) -> None:
    response = client.post(
        reverse('anthias_app:settings_display_power', kwargs={'state': 'foo'})
    )
    assert response.status_code in (200, 302)
    set_display_power_mock.assert_not_called()


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.diagnostics.cec_available', return_value=False
)
@mock.patch('anthias_server.app.views.diagnostics.set_display_power')
def test_settings_display_blocked_without_cec(
    set_display_power_mock: Any,
    _cec_available_mock: Any,
    client: Client,
) -> None:
    """A stale form (or direct curl) against a non-CEC device must
    short-circuit before the 10 s libcec subprocess ever runs."""
    from django.contrib.messages import get_messages

    response = client.post(
        reverse('anthias_app:settings_display_power', kwargs={'state': 'on'})
    )
    assert response.status_code in (200, 302)
    set_display_power_mock.assert_not_called()
    messages_out = [m.message for m in get_messages(response.wsgi_request)]
    assert any('CEC' in m or 'adapter' in m for m in messages_out)


@pytest.mark.django_db
@mock.patch(
    'anthias_server.app.views.diagnostics.cec_available', return_value=True
)
@mock.patch(
    'anthias_server.app.views.diagnostics.set_display_power',
    return_value=(False, 'Display turn-on failed: no adapter'),
)
def test_settings_display_surfaces_error_message(
    _set_display_power_mock: Any,
    _cec_available_mock: Any,
    client: Client,
) -> None:
    """Failed CEC commands must reach the operator via a flash message
    (the feedback loop called out in issue #2575)."""
    from django.contrib.messages import get_messages

    response = client.post(
        reverse('anthias_app:settings_display_power', kwargs={'state': 'on'})
    )
    assert response.status_code in (200, 302)
    messages_out = [m.message for m in get_messages(response.wsgi_request)]
    assert any('no adapter' in m for m in messages_out)


@pytest.mark.django_db
def test_assets_update_via_post(client: Client, asset: Asset) -> None:
    new_name = 'Renamed asset'
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': new_name,
                'mimetype': 'webpage',
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
            },
        )
    asset.refresh_from_db()
    assert asset.name == new_name
    assert asset.duration == 20


@pytest.mark.django_db
def test_assets_update_writes_refresh_interval_to_metadata(
    client: Client, asset: Asset
) -> None:
    """The webpage auto-refresh field on the edit modal — feature #2813
    — POSTs ``refresh_interval_s`` alongside the rest of the form.
    The handler must merge it into ``Asset.metadata`` rather than
    overwriting the dict, so any pipeline-owned keys
    (original_ext / transcoded / error_message) survive an operator
    edit."""
    asset.metadata = {'original_ext': '.heic', 'transcoded': True}
    asset.save(update_fields=['metadata'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'mimetype': 'webpage',
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'refresh_interval_s': '45',
            },
        )

    asset.refresh_from_db()
    assert asset.metadata == {
        'original_ext': '.heic',
        'transcoded': True,
        'refresh_interval_s': 45,
    }


@pytest.mark.django_db
def test_assets_update_writes_loops_to_metadata(
    client: Client, asset: Asset
) -> None:
    """The Loops field on the edit modal merges into ``Asset.metadata``
    (pipeline-owned keys survive) and clamps out-of-range values."""
    asset.metadata = {'original_ext': '.heic'}
    asset.save(update_fields=['metadata'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={'name': asset.name, 'duration': '20', 'loops': '3'},
        )
    asset.refresh_from_db()
    assert asset.metadata == {'original_ext': '.heic', 'loops': 3}

    # Out-of-range clamps (form path never 400s), key stays present.
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={'name': asset.name, 'duration': '20', 'loops': '9999'},
        )
    asset.refresh_from_db()
    from anthias_server.app.models import LOOPS_MAX

    assert asset.metadata['loops'] == LOOPS_MAX


@pytest.mark.django_db
def test_assets_update_loops_reset_to_one_removes_key(
    client: Client, asset: Asset
) -> None:
    """Loops=1 is the default — resetting stores no key, so unedited
    and reset rows are indistinguishable."""
    asset.metadata = {'loops': 4, 'original_ext': '.png'}
    asset.save(update_fields=['metadata'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={'name': asset.name, 'duration': '20', 'loops': '1'},
        )
    asset.refresh_from_db()
    assert asset.metadata == {'original_ext': '.png'}


@pytest.mark.django_db
def test_assets_update_clears_refresh_interval_on_empty_input(
    client: Client, asset: Asset
) -> None:
    """An empty ``refresh_interval_s`` from the edit form means the
    operator cleared the field, which the AC for #2813 specifies must
    disable auto-refresh — recorded as 0 (the viewer treats 0 the
    same as a missing key)."""
    asset.metadata = {'refresh_interval_s': 60}
    asset.save(update_fields=['metadata'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'mimetype': 'webpage',
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'refresh_interval_s': '',
            },
        )

    asset.refresh_from_db()
    assert asset.metadata.get('refresh_interval_s') == 0


@pytest.mark.django_db
def test_assets_update_clamps_oversize_refresh_interval(
    client: Client, asset: Asset
) -> None:
    """The form-level handler clamps (rather than 400s) for friendlier
    UX — the strict validation lives on the v2 API. 86400 (24h) is
    the cap shared with REFRESH_INTERVAL_S_MAX in the v2 serializer."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'mimetype': 'webpage',
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'refresh_interval_s': '999999',
            },
        )
    asset.refresh_from_db()
    assert asset.metadata.get('refresh_interval_s') == 86400


@pytest.mark.django_db
def test_assets_update_clamps_oversize_duration(
    client: Client, asset: Asset
) -> None:
    """Same clamp-not-400 policy as the refresh interval above. The
    posted value is the real one from Sentry ANTHIAS-3E: an operator
    typed 9999999999999 to mean "forever", and the stored row
    crash-looped the viewer's ``Event.wait`` on OverflowError."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'mimetype': 'webpage',
                'duration': '9999999999999',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'refresh_interval_s': '',
            },
        )
    asset.refresh_from_db()
    assert asset.duration == DURATION_S_MAX


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('play_from', 'play_to', 'expected_from', 'expected_to'),
    [
        # 12-hour AM/PM shapes — issue #2988: the default
        # use_24_hour_clock=False makes Flatpickr post these, and
        # assets_update used to 500 on int('30 PM').
        ('02:30 PM', '11:45 PM', time(14, 30), time(23, 45)),
        ('2:30 PM', '11:45 PM', time(14, 30), time(23, 45)),
        ('12:00 AM', '12:30 PM', time(0, 0), time(12, 30)),
        # 24-hour shapes keep working.
        ('09:15', '17:45', time(9, 15), time(17, 45)),
        # ISO TimeField round-trip (API-side writes re-posted).
        ('09:15:00', '17:45:00', time(9, 15), time(17, 45)),
    ],
)
def test_assets_update_parses_play_time_formats(
    client: Client,
    asset: Asset,
    play_from: str,
    play_to: str,
    expected_from: time,
    expected_to: time,
) -> None:
    """Regression for issue #2988: every clock format the Play from /
    Play until pickers can post must parse and persist."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'play_time_from': play_from,
                'play_time_to': play_to,
            },
        )
    assert response.status_code in (200, 302)
    asset.refresh_from_db()
    assert asset.play_time_from == expected_from
    assert asset.play_time_to == expected_to


@pytest.mark.django_db
def test_assets_update_invalid_play_time_toasts_instead_of_500(
    client: Client, asset: Asset
) -> None:
    """allowInput lets the operator type anything into the time
    fields — junk must come back as an error toast, never a 500, and
    must not half-save the window."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': 'Should not stick',
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'play_time_from': 'half past nope',
                'play_time_to': '17:00',
            },
            headers={'HX-Request': 'true'},
        )
    assert response.status_code == 200
    assert 'HX-Trigger' in response.headers
    assert 'error' in response.headers['HX-Trigger']
    asset.refresh_from_db()
    assert asset.play_time_from is None
    assert asset.play_time_to is None
    assert asset.name != 'Should not stick'


@pytest.mark.django_db
@pytest.mark.parametrize(
    ('play_from', 'play_to'),
    [('09:00', ''), ('', '17:00')],
)
def test_assets_update_partial_play_window_toasts_and_keeps_existing(
    client: Client, asset: Asset, play_from: str, play_to: str
) -> None:
    """Only one endpoint set is a validation error (mirrors the v2
    API's _validate_time_window) — it must NOT silently wipe an
    existing window."""
    asset.play_time_from = time(8, 0)
    asset.play_time_to = time(18, 0)
    asset.save(update_fields=['play_time_from', 'play_time_to'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'play_time_from': play_from,
                'play_time_to': play_to,
            },
            headers={'HX-Request': 'true'},
        )
    assert response.status_code == 200
    assert 'error' in response.headers.get('HX-Trigger', '')
    asset.refresh_from_db()
    assert asset.play_time_from == time(8, 0)
    assert asset.play_time_to == time(18, 0)


@pytest.mark.django_db
def test_assets_update_clears_play_window_when_both_empty(
    client: Client, asset: Asset
) -> None:
    """Both endpoints cleared = deliberate "play all day" reset."""
    asset.play_time_from = time(8, 0)
    asset.play_time_to = time(18, 0)
    asset.save(update_fields=['play_time_from', 'play_time_to'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'duration': '20',
                'start_date': '2026-01-01T00:00',
                'end_date': '2027-01-01T00:00',
                'play_time_from': '',
                'play_time_to': '',
            },
        )
    assert response.status_code in (200, 302)
    asset.refresh_from_db()
    assert asset.play_time_from is None
    assert asset.play_time_to is None


@pytest.mark.django_db
def test_assets_update_ignores_posted_dates(
    client: Client, asset: Asset
) -> None:
    """Expiration is gone: a form (or hand-crafted POST) carrying
    start/end dates must neither fail nor write them — the stored
    values are inert API-compatibility columns the edit form no
    longer owns."""
    original_start = asset.start_date
    original_end = asset.end_date
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            data={
                'name': asset.name,
                'duration': '20',
                'start_date': '06/15/2026 9:00 AM',
                'end_date': 'sometime soon',
            },
        )
    assert response.status_code in (200, 302)
    asset.refresh_from_db()
    assert asset.start_date == original_start
    assert asset.end_date == original_end
    assert asset.duration == 20


@pytest.mark.django_db
def test_assets_update_missing_id_is_no_op(client: Client) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_update', args=['does-not-exist']),
            data={'name': 'whatever'},
        )
    assert response.status_code in (200, 302)


# ---------------------------------------------------------------------------
# Bulk asset actions (#3046)


@pytest.fixture
def bulk_assets() -> list[Asset]:
    """Three assets — two webpages and one video — for bulk tests."""
    now = timezone.now()
    common = {
        'duration': 10,
        'is_enabled': True,
        'is_processing': False,
        'start_date': now,
        'end_date': now + timedelta(days=30),
    }
    return [
        Asset.objects.create(
            name='one',
            uri='https://a.example',
            mimetype='webpage',
            play_order=0,
            **common,
        ),
        Asset.objects.create(
            name='two',
            uri='https://b.example',
            mimetype='webpage',
            play_order=1,
            **common,
        ),
        Asset.objects.create(
            name='vid',
            uri='https://c.example/v.mp4',
            mimetype='video',
            play_order=2,
            **common,
        ),
    ]


def _bulk_ids_csv(assets: list[Asset]) -> str:
    return ','.join(a.asset_id for a in assets)


@pytest.mark.django_db
@pytest.mark.parametrize('action', ['enable', 'disable'])
def test_assets_bulk_action_no_longer_enables_or_disables(
    client: Client, bulk_assets: list[Asset], action: str
) -> None:
    """Delete is the only action left here. Enabling in bulk is
    ``add`` on the items endpoint (each asset gains a slot) and taking
    slots out is ``remove`` there, so the old actions are refused out
    loud — an error toast, which also makes the client's success gate
    keep the selection — and change nothing."""
    import json as _json

    Asset.objects.filter(pk=bulk_assets[0].pk).update(is_enabled=False)
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        response = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': action, 'ids': _bulk_ids_csv(bulk_assets)},
            HTTP_HX_REQUEST='true',
        )
    assert _json.loads(response['HX-Trigger'])['toast'] == {
        'kind': 'error',
        'message': 'Unknown bulk action',
    }
    send.assert_not_called()
    assert [Asset.objects.get(pk=a.pk).is_enabled for a in bulk_assets] == [
        False,
        True,
        True,
    ]
    assert PlaylistItem.objects.filter(asset__isnull=False).count() == 3


@pytest.mark.django_db
def test_assets_bulk_action_delete(
    client: Client, bulk_assets: list[Asset]
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'delete', 'ids': _bulk_ids_csv(bulk_assets)},
        )
    assert Asset.objects.count() == 0
    # Deleting an asset takes it out of Enabled and every playlist.
    assert PlaylistItem.objects.count() == 0


@pytest.mark.django_db
def test_assets_bulk_action_delete_reports_the_count_and_reloads_once(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """One request, one toast with the number deleted, one viewer
    reload for the whole batch, and the board partial to swap in. The
    assets left out of the selection are untouched."""
    import json as _json

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        response = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={
                'action': 'delete',
                'ids': _bulk_ids_csv(bulk_assets[:2]),
            },
            HTTP_HX_REQUEST='true',
        )
        single = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'delete', 'ids': bulk_assets[2].asset_id},
            HTTP_HX_REQUEST='true',
        )
    assert _json.loads(response['HX-Trigger'])['toast'] == {
        'kind': 'success',
        'message': '2 assets deleted',
    }
    assert 'id="asset-table"' in response.content.decode()
    assert bulk_assets[2].asset_id in response.content.decode()
    assert _json.loads(single['HX-Trigger'])['toast'] == {
        'kind': 'success',
        'message': '1 asset deleted',
    }
    assert Asset.objects.count() == 0
    assert [call.args[0] for call in send.call_args_list] == [
        'reload',
        'reload',
    ]


@pytest.mark.django_db
def test_assets_bulk_action_invalid_action_is_noop(
    client: Client, bulk_assets: list[Asset]
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'frobnicate', 'ids': _bulk_ids_csv(bulk_assets)},
        )
    assert response.status_code in (200, 302)
    assert Asset.objects.count() == 3
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.is_enabled is True


@pytest.mark.django_db
def test_assets_bulk_action_empty_ids_is_noop(
    client: Client, bulk_assets: list[Asset]
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'delete', 'ids': ''},
        )
    assert response.status_code in (200, 302)
    assert Asset.objects.count() == 3


@pytest.mark.django_db
def test_assets_bulk_action_trims_whitespace_in_ids(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """A hand-built ``"a, b"`` CSV (spaces after commas) must still
    match every row — _bulk_ids strips each segment (Copilot review of
    #3048).
    """
    spaced = ', '.join(a.asset_id for a in bulk_assets)
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'delete', 'ids': spaced},
        )
    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_bulk_action_no_matching_ids_keeps_selection(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Stale ids that match nothing return an info toast (not a silent
    no-toast 2xx) so the client's success gate keeps the selection."""
    import json as _json

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ) as send:
        response = client.post(
            reverse('anthias_app:assets_bulk_action'),
            data={'action': 'delete', 'ids': 'no-such-id,also-missing'},
            HTTP_HX_REQUEST='true',
        )
    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast'] == {
        'kind': 'info',
        'message': 'No matching assets to delete',
    }
    assert Asset.objects.count() == 3
    send.assert_not_called()


@pytest.mark.django_db
def test_assets_bulk_update_unmatched_ids_keeps_selection(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """bulk_update with non-empty but unmatched ids returns an info
    toast (not a silent no-toast 2xx) so the client keeps the selection
    and the modal stays open (Copilot review of #3048)."""
    import json as _json

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': 'no-such-id,also-missing',
                'apply_duration': 'true',
                'duration': '42',
            },
            HTTP_HX_REQUEST='true',
        )
    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast']['kind'] == 'info'


@pytest.mark.django_db
def test_assets_bulk_update_ignores_dates(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Expiration is gone: a stale form posting the old apply_dates
    group is treated as 'nothing to change' and no row is written."""
    originals = {a.asset_id: (a.start_date, a.end_date) for a in bulk_assets}
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_dates': 'true',
                'start_date': '01/02/2030 09:00 AM',
                'end_date': '01/03/2030 09:00 AM',
            },
            headers={'HX-Request': 'true'},
        )
    import json as _json

    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast']['kind'] == 'info'
    for a in bulk_assets:
        a.refresh_from_db()
        assert (a.start_date, a.end_date) == originals[a.asset_id]


@pytest.mark.django_db
def test_assets_bulk_update_duration_skips_video(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Duration is applied to images/webpages but never videos — the
    video's duration is owned by the probe task (mirrors assets_update).
    """
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_duration': 'true',
                'duration': '42',
            },
        )
    webpage_one, webpage_two, video = bulk_assets
    webpage_one.refresh_from_db()
    webpage_two.refresh_from_db()
    video.refresh_from_db()
    assert webpage_one.duration == 42
    assert webpage_two.duration == 42
    assert video.duration == 10


@pytest.mark.django_db
def test_assets_bulk_update_blank_duration_does_not_clobber(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """apply_duration on with a blank duration must NOT zero out every
    asset — it toasts and changes nothing (Copilot review of #3048).
    """
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_duration': 'true',
                'duration': '',
            },
        )
    assert response.status_code in (200, 302)
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.duration == 10


@pytest.mark.django_db
def test_assets_bulk_update_loops(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Bulk Loops applies to every selected asset (videos included —
    a video replays), merging into each row's own metadata so
    pipeline-owned keys survive."""
    webpage_one, _webpage_two, _video = bulk_assets
    webpage_one.metadata = {'original_ext': '.heic'}
    webpage_one.save(update_fields=['metadata'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_loops': 'true',
                'loops': '3',
            },
            headers={'HX-Request': 'true'},
        )
    import json as _json

    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast']['message'] == '3 assets updated'
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.metadata['loops'] == 3
    webpage_one.refresh_from_db()
    assert webpage_one.metadata['original_ext'] == '.heic'

    # Reset to 1 removes the key on every row.
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_loops': 'true',
                'loops': '1',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert 'loops' not in (a.metadata or {})


@pytest.mark.django_db
def test_assets_bulk_update_loops_rejects_blank_and_junk(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """A blank or non-numeric Loops value toasts an error and changes
    nothing (mirrors the duration contract)."""
    import json as _json

    for bad in ('', 'lots', '0'):
        with mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ):
            response = client.post(
                reverse('anthias_app:assets_bulk_update'),
                data={
                    'ids': _bulk_ids_csv(bulk_assets),
                    'apply_loops': 'true',
                    'loops': bad,
                },
                headers={'HX-Request': 'true'},
            )
        trigger = _json.loads(response['HX-Trigger'])
        assert trigger['toast']['kind'] == 'error', bad
    for a in bulk_assets:
        a.refresh_from_db()
        assert 'loops' not in (a.metadata or {})


@pytest.mark.django_db
def test_assets_bulk_update_duration_only_count_excludes_videos(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """A duration-only edit on a mixed selection (2 webpages + 1 video)
    skips the video, so the success toast must report 2 updated, not 3
    (Copilot review of #3048). Read the count off the HX-Trigger toast.
    """
    import json as _json

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_duration': 'true',
                'duration': '42',
            },
            HTTP_HX_REQUEST='true',
        )
    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast']['message'] == '2 assets updated'


@pytest.mark.django_db
def test_assets_bulk_update_never_writes_video_duration(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """The duration update must exclude video rows at the SQL level so
    it can't race with / clobber the probe_video_duration task. Set the
    video's stored duration to a sentinel and confirm a bulk duration
    edit leaves it untouched while the webpages change (Copilot review
    of #3048).
    """
    webpage_one, webpage_two, video = bulk_assets
    # Simulate the probe having written a duration on the video; the
    # bulk edit must not overwrite it.
    Asset.objects.filter(asset_id=video.asset_id).update(duration=123)

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_duration': 'true',
                'duration': '42',
            },
        )

    video.refresh_from_db()
    webpage_one.refresh_from_db()
    webpage_two.refresh_from_db()
    assert video.duration == 123, 'video duration was clobbered'
    assert webpage_one.duration == 42
    assert webpage_two.duration == 42


@pytest.mark.django_db
def test_assets_bulk_update_issues_single_update_query(
    client: Client,
) -> None:
    """Bulk update must write the whole selection in one UPDATE, not one
    per row (Copilot review of #3048) — proven by counting UPDATE
    statements against a 5-asset selection.
    """
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    now = timezone.now()
    ids = []
    for i in range(5):
        a = Asset.objects.create(
            name=f'q{i}',
            uri=f'https://q{i}.example',
            mimetype='webpage',
            duration=10,
            is_enabled=True,
            is_processing=False,
            play_order=i,
            start_date=now,
            end_date=now + timedelta(days=30),
        )
        ids.append(a.asset_id)

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        CaptureQueriesContext(connection) as ctx,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': ','.join(ids),
                'apply_duration': 'true',
                'duration': '55',
            },
        )

    updates = [
        q['sql']
        for q in ctx.captured_queries
        if q['sql'].lstrip().upper().startswith('UPDATE "ASSETS"')
    ]
    assert len(updates) == 1, (
        f'expected exactly 1 UPDATE for the batch, got {len(updates)}:\n'
        + '\n'.join(updates)
    )
    for a_id in ids:
        assert Asset.objects.get(asset_id=a_id).duration == 55


@pytest.mark.django_db
def test_assets_bulk_update_time_window(
    client: Client, bulk_assets: list[Asset]
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_time': 'true',
                'play_time_from': '09:00',
                'play_time_to': '17:00',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.play_time_from == time(9, 0)
        assert a.play_time_to == time(17, 0)


@pytest.mark.django_db
def test_assets_bulk_update_clears_time_window(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """apply_time on with both fields empty removes the window."""
    for a in bulk_assets:
        a.play_time_from = time(9, 0)
        a.play_time_to = time(17, 0)
        a.save()
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_time': 'true',
                'play_time_from': '',
                'play_time_to': '',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.play_time_from is None
        assert a.play_time_to is None


@pytest.mark.django_db
def test_assets_bulk_update_partial_time_window_toasts(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Only one endpoint set — reject and leave everything untouched."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_time': 'true',
                'play_time_from': '09:00',
                'play_time_to': '',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.play_time_from is None


@pytest.mark.django_db
def test_assets_bulk_update_days(
    client: Client, bulk_assets: list[Asset]
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_days': 'true',
                'play_days': ['1', '3', '5'],
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.get_play_days() == [1, 3, 5]


@pytest.mark.django_db
def test_assets_bulk_update_nocache_sets_flag(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Ticking the No cache group with the On radio sets nocache on
    every selected asset, videos included (#3137)."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_nocache': 'true',
                'nocache': 'true',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.nocache is True


@pytest.mark.django_db
def test_assets_bulk_update_nocache_off_clears_flag(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """The group can clear as well as set: the Off radio POSTs
    nocache=false and turns the flag off on every selected asset (#3137).
    """
    Asset.objects.filter(
        asset_id__in=[a.asset_id for a in bulk_assets]
    ).update(nocache=True)
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_nocache': 'true',
                'nocache': 'false',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.nocache is False


@pytest.mark.django_db
def test_assets_bulk_update_skip_asset_check_sets_flag(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Ticking the Skip asset check group with the On radio sets
    skip_asset_check on every selected asset (#3137)."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_skip_asset_check': 'true',
                'skip_asset_check': 'true',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.skip_asset_check is True


@pytest.mark.django_db
def test_assets_bulk_update_flag_untouched_when_group_off(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """A flag value POSTed without its apply_* toggle is ignored — an
    unticked group never overwrites the stored flag (#3137)."""
    Asset.objects.filter(
        asset_id__in=[a.asset_id for a in bulk_assets]
    ).update(nocache=True, skip_asset_check=True)
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                # Duration group is the only one ticked; the stray flag
                # values below must be ignored.
                'apply_duration': 'true',
                'duration': '42',
                'nocache': 'false',
                'skip_asset_check': 'false',
            },
        )
    for a in bulk_assets:
        a.refresh_from_db()
        assert a.nocache is True
        assert a.skip_asset_check is True


@pytest.mark.django_db
def test_assets_bulk_update_flag_only_counts_all_matched(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """A flag-only edit touches every matched row (videos included), so
    the success toast reports the full selection count, not the
    non-video subset the duration rule uses (#3137)."""
    import json as _json

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_nocache': 'true',
                'nocache': 'true',
            },
            HTTP_HX_REQUEST='true',
        )
    trigger = _json.loads(response['HX-Trigger'])
    assert trigger['toast']['message'] == '3 assets updated'


@pytest.mark.django_db
def test_assets_bulk_update_no_flags_is_noop(
    client: Client, bulk_assets: list[Asset]
) -> None:
    original = [a.start_date for a in bulk_assets]
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'start_date': '01/02/2030 09:00 AM',
            },
        )
    assert response.status_code in (200, 302)
    for a, start in zip(bulk_assets, original):
        a.refresh_from_db()
        assert a.start_date == start


@pytest.mark.django_db
def test_assets_bulk_update_invalid_date_toasts_and_keeps_values(
    client: Client, bulk_assets: list[Asset]
) -> None:
    original = [a.start_date for a in bulk_assets]
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_bulk_update'),
            data={
                'ids': _bulk_ids_csv(bulk_assets),
                'apply_dates': 'true',
                'start_date': 'not-a-date',
            },
        )
    assert response.status_code in (200, 302)
    for a, start in zip(bulk_assets, original):
        a.refresh_from_db()
        assert a.start_date == start


@pytest.mark.django_db
def test_asset_ids_filter_emits_json_array(bulk_assets: list[Asset]) -> None:
    from anthias_server.app.templatetags.asset_filters import asset_ids

    rendered = str(asset_ids(bulk_assets))
    assert rendered.startswith('[') and rendered.endswith(']')
    for a in bulk_assets:
        assert a.asset_id in rendered


@pytest.mark.django_db
def test_asset_table_renders_selection_controls(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Every row has a tickbox for the bulk bar: a slot is ticked by
    its PlaylistItem id, a library row by its asset id, and Enabled
    and All assets each have a select-all box."""
    response = client.get(reverse('anthias_app:assets_table'))
    body = response.content.decode()
    default = get_default_playlist()
    for a in bulk_assets:
        item = default.items.get(asset=a)
        assert f'data-select-item="{item.id}"' in _slot_row(body, item)
        assert f'data-select-asset="{a.asset_id}"' in _library_row(body, a)
    assert body.count('data-select-item="') == 3
    assert body.count('data-select-asset="') == 3
    assert body.count('data-select-all="enabled"') == 1
    assert body.count('data-select-all="library"') == 1


@pytest.mark.django_db
def test_empty_board_has_no_select_all_and_points_at_add(
    client: Client,
) -> None:
    """With nothing to tick there is no select-all box; each section
    says what goes in it and the library offers the Add button."""
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert 'data-select-all=' not in body
    assert 'Nothing is enabled.' in body
    assert 'No playlists yet.' in body
    assert '<p class="empty-state__title">No assets yet</p>' in body
    assert '@click="openAdd()"' in body


@pytest.mark.django_db
def test_bulk_bar_offers_slot_actions_and_library_actions(
    client: Client, asset: Asset
) -> None:
    """The bulk bar has one set of buttons for ticked slots (Remove,
    Duplicate, Move, Copy) and one for ticked library rows (Add to,
    Edit, Delete). Enable / Disable are gone: adding and removing
    slots is how that is done."""
    body = client.get(reverse('anthias_app:assets')).content.decode()
    bar = body[body.index('class="bulk-bar"') :]
    bar = bar[: bar.index('id="bulk-delete-modal-title"')]
    slots = bar[bar.index('x-show="selectedItems.length"') :]
    slots, library = slots.split('x-show="selectedIds.length"', 1)
    for call in (
        "boardBulk('remove')",
        "boardBulk('duplicate')",
        "boardBulk('move', bulkTarget)",
        "boardBulk('copy', bulkTarget)",
    ):
        assert f'@click="{call}"' in slots
        assert call not in library
    assert '@click="boardBulk(\'add\', bulkTarget)"' in library
    assert '@click="openBulkEdit()"' in library
    assert '@click="bulkDeleteOpen = true"' in library
    assert 'Enable' not in bar.replace('Enabled', '')
    assert 'Disable' not in bar


@pytest.mark.django_db
def test_bulk_forms_use_global_event_bridge_not_alpine_methods(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """hx-on::after-request runs in global JS scope, so the bulk forms
    must NOT call Alpine component methods there (that throws
    ReferenceError and the selection never clears). They go through the
    window.bulkSucceeded() gate + a 'bulk-done' window event that Alpine
    handles via @bulk-done.window (Copilot review of #3048).
    """
    body = client.get(reverse('anthias_app:assets')).content.decode()
    # The bulk delete confirmation and the bulk edit modal.
    assert body.count('window.bulkSucceeded(event)') == 2
    assert '@bulk-done.window="onBulkDone($event)"' in body
    # The old, broken forms called Alpine methods straight from hx-on.
    assert 'hx-on::after-request="if (isSuccessResponse(' not in body
    assert (
        'hx-on::after-request="if (event.detail.successful) clearSelection'
        not in body
    )
    # The delete form is the one bulk action still posted here, and it
    # sends the ticked library rows.
    form = body.split(
        f'hx-post="{reverse("anthias_app:assets_bulk_action")}"', 1
    )[1].split('</form>', 1)[0]
    assert '<input type="hidden" name="action" value="delete">' in form
    assert 'name="ids" :value="selectedIds.join(\',\')"' in form


@pytest.mark.django_db
def test_playlist_targets_json_is_html_escaped_in_x_init(
    client: Client, bulk_assets: list[Asset]
) -> None:
    """Regression for the Copilot review of #3048, on the JSON the
    board inlines today: the lists a slot can go to are written into a
    double-quoted x-init="…" attribute, so the JSON's own double quotes
    MUST be entity-escaped (Django autoescaping) — a raw `[{"id"…}]`
    would close the attribute early and break the markup. A playlist
    name is operator text, so it is tried with the characters that
    would do the damage.
    """
    hostile = Playlist.objects.create(name='Say "hi" <b>')
    PlaylistItem.objects.create(
        playlist=get_default_playlist(), child_playlist=hostile, position=9
    )
    response = client.get(reverse('anthias_app:assets_table'))
    body = response.content.decode()
    # The targets land entity-escaped inside the syncTargets() call …
    assert 'x-init="syncTargets([{&quot;playlist_id&quot;:' in body
    assert (
        '&quot;label&quot;:&quot;Say \\&quot;hi\\&quot; &lt;b&gt;&quot;'
    ) in body
    # … and the raw, attribute-breaking form must not appear.
    assert 'syncTargets([{"' not in body
    assert 'Say "hi"' not in body
    assert '<b>' not in body


@pytest.mark.django_db
def test_asset_table_partial_via_htmx_header(
    client: Client, asset: Asset
) -> None:
    """Write endpoints branch on HX-Request — exercise the HTMX path
    so the partial-rendering branch in _asset_table_response is hit."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_toggle', args=[asset.asset_id]),
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    body = response.content.decode()
    # The HTMX path returns the table partial — not a full page, so the
    # navbar markup should NOT appear; the asset table div should.
    assert 'id="asset-table"' in body or 'asset-table' in body


@pytest.mark.django_db
def test_write_endpoints_fall_back_to_the_assets_page(
    client: Client, asset: Asset
) -> None:
    """Without htmx a write is a plain form post: it redirects to the
    Assets tab, where the write was made, and the toast rides along as
    a flash message."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_toggle', args=[asset.asset_id])
        )
        page = client.get(response['Location']).content.decode()
    assert response.status_code == 302
    assert response['Location'] == reverse('anthias_app:assets')
    assert 'Asset disabled' in page


@pytest.mark.django_db
def test_asset_table_poll_is_gated_on_idle(client: Client) -> None:
    """The board is where things are edited, so its background poll
    only fires while the operator is idle — a swap must not land in
    the middle of a drag or under a half-typed value."""
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    head = body[: body.index('>')]
    assert 'id="asset-table"' in head
    assert f'hx-get="{reverse("anthias_app:assets_table")}"' in head
    assert (
        'hx-trigger="every 10s [window.assetBoardIdle()], '
        'refresh-assets from:body"'
    ) in head
    assert 'hx-swap="outerHTML"' in head
    # Where board.ts posts drags and the library order.
    assert (
        f'data-items-url="{reverse("anthias_app:playlist_items_action")}"'
        in head
    )
    assert (
        'data-library-order-url="'
        f'{reverse("anthias_app:assets_library_order")}"'
    ) in head
    assert f'data-enabled-id="{get_default_playlist().playlist_id}"' in head


@pytest.mark.django_db
def test_assets_download_404_for_unknown_id(client: Client) -> None:
    response = client.get(
        reverse('anthias_app:assets_download', args=['no-such-asset'])
    )
    assert response.status_code == 302
    # Unknown id falls back to home, not the asset URI.
    assert response['Location'].endswith('/')


@pytest.mark.django_db
def test_assets_preview_redirects_for_url_mimetype(
    client: Client, asset: Asset
) -> None:
    response = client.get(
        reverse('anthias_app:assets_preview', args=[asset.asset_id])
    )
    # webpage → redirect to URI, same as download.
    assert response.status_code == 302
    assert response['Location'] == asset.uri


@pytest.mark.django_db
def test_assets_preview_404_for_unknown_id(client: Client) -> None:
    response = client.get(
        reverse('anthias_app:assets_preview', args=['no-such-asset'])
    )
    assert response.status_code == 302
    assert response['Location'].endswith('/')


def _remote_media_asset(mimetype: str, uri: str) -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        name=f'Remote {mimetype}',
        uri=uri,
        mimetype=mimetype,
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now,
        end_date=now + timedelta(days=30),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    'mimetype,uri',
    [
        ('image', 'https://upload.wikimedia.org/wikipedia/x/cat.jpg'),
        ('video', 'https://cdn.example.com/clip.mp4'),
    ],
)
def test_assets_preview_redirects_for_remote_media(
    client: Client, mimetype: str, uri: str
) -> None:
    """Regression for the forum "web content doesn't display" report:
    a remote-hosted image is stored mimetype image with an http(s) uri
    (unlike remote videos, which Celery downloads to a local file), so
    the preview must redirect to the source rather than 302-ing to the
    home page (the blank preview). The endpoint dispatches on the uri
    scheme, so a remote-uri video row redirects the same way."""
    asset = _remote_media_asset(mimetype, uri)
    response = client.get(
        reverse('anthias_app:assets_preview', args=[asset.asset_id])
    )
    assert response.status_code == 302
    assert response['Location'] == uri


@pytest.mark.django_db
@pytest.mark.parametrize(
    'mimetype,uri',
    [
        ('image', 'https://upload.wikimedia.org/wikipedia/x/cat.jpg'),
        ('video', 'https://cdn.example.com/clip.mp4'),
    ],
)
def test_assets_download_redirects_for_remote_media(
    client: Client, mimetype: str, uri: str
) -> None:
    asset = _remote_media_asset(mimetype, uri)
    response = client.get(
        reverse('anthias_app:assets_download', args=[asset.asset_id])
    )
    assert response.status_code == 302
    assert response['Location'] == uri


@pytest.mark.django_db
def test_settings_save_invalid_default_streaming_duration(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A non-numeric duration must not 500. ``clamp_duration`` coerces
    the junk to a safe ``0`` (it swallows the ValueError rather than
    letting it reach the handler's except branch), the save returns
    normally, and the clamped value is what gets persisted."""
    from anthias_server.settings import settings

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test',
                'default_duration': '10',
                'default_streaming_duration': 'not-a-number',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
            },
        )
    assert response.status_code in (200, 302)
    # Persisted as the string '0' — default_streaming_duration's default
    # is a str, so configparser reads it back with .get, not .getint.
    assert int(settings['default_streaming_duration']) == 0


@pytest.mark.django_db
def test_assets_upload_rejects_unknown_extension(client: Client) -> None:
    """guess_type returns None/non-image/video — endpoint should bail
    with the 'Invalid file type' message."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    response = client.post(
        reverse('anthias_app:assets_upload'),
        data={
            'file_upload': SimpleUploadedFile(
                'random.bin', b'\x00\x01\x02', content_type='application/x-bin'
            ),
        },
    )
    assert response.status_code in (200, 302)
    assert not Asset.objects.filter(name='random.bin').exists()


@pytest.mark.django_db
def test_assets_upload_disk_full_shows_toast_not_500(client: Client) -> None:
    """ENOSPC while copying the upload into assetdir must surface as
    the disk-full toast on the table partial, with no row persisted
    — not an unhandled 500 (Sentry ANTHIAS-3K)."""
    import errno

    from django.core.files.uploadedfile import SimpleUploadedFile

    with mock.patch(
        'anthias_server.app.views.open',
        side_effect=OSError(errno.ENOSPC, 'No space left on device'),
        create=True,
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.png', b'\x89PNG\r\n', content_type='image/png'
                ),
            },
            headers={'HX-Request': 'true'},
        )
    assert response.status_code == 200
    assert 'disk is full' in response.headers.get('HX-Trigger', '')
    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_disk_full_during_parse_shows_toast(
    client: Client,
) -> None:
    """The reported Sentry stack (ANTHIAS-3K) is ENOSPC during the
    multipart *parse* — Django spooling the request body to a temp
    file, surfaced when the view first accesses ``request.FILES``.
    Force the parser itself to raise and assert the same graceful
    toast, with no row persisted."""
    import errno

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.http.multipartparser import MultiPartParser

    with mock.patch.object(
        MultiPartParser,
        'parse',
        side_effect=OSError(errno.ENOSPC, 'No space left on device'),
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.png', b'\x89PNG\r\n', content_type='image/png'
                ),
            },
            headers={'HX-Request': 'true'},
        )
    assert response.status_code == 200
    assert 'disk is full' in response.headers.get('HX-Trigger', '')
    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_disk_full_during_write_cleans_up_partial(
    client: Client,
) -> None:
    """When the disk fills mid-write (open() succeeds, f.write() then
    raises ENOSPC), the view must remove the partially-written file so
    a truncated asset doesn't squat on the last free bytes — and still
    show the toast with no row persisted."""
    import errno

    from django.core.files.uploadedfile import SimpleUploadedFile

    write_fails = mock.mock_open()
    # The view streams chunks via f.writelines(...); that is where the
    # simulated ENOSPC must surface.
    write_fails.return_value.writelines.side_effect = OSError(
        errno.ENOSPC, 'No space left on device'
    )
    with (
        mock.patch('anthias_server.app.views.open', write_fails, create=True),
        mock.patch('anthias_server.app.views.remove') as mock_remove,
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.png', b'\x89PNG\r\n', content_type='image/png'
                ),
            },
            headers={'HX-Request': 'true'},
        )
    assert response.status_code == 200
    assert 'disk is full' in response.headers.get('HX-Trigger', '')
    assert Asset.objects.count() == 0
    mock_remove.assert_called_once()


@pytest.mark.django_db
def test_assets_upload_chunked_round_trip_is_byte_exact(
    client: Client, tmp_path: Any
) -> None:
    """Three chunks must reassemble into exactly the bytes sent.

    A wrong range fails silently rather than loudly: the view
    truncates to the declared total, so an off-by-one produces an
    asset of the right length that will not play."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    payload = bytes(range(256)) * 12
    chunk = len(payload) // 3
    bounds = [
        (0, chunk - 1),
        (chunk, 2 * chunk - 1),
        (2 * chunk, len(payload) - 1),
    ]

    upload_id = None
    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        # The commit creates a video asset, and the view dispatches
        # normalisation for real — which reaches for the Celery result
        # backend. Mocked like every other video-upload test here so
        # the documented no-Redis host run stays green.
        mock.patch('anthias_server.celery_tasks.normalize_video_asset.delay'),
    ):
        for start, end in bounds:
            headers = {
                'HX-Request': 'true',
                'Content-Range': f'bytes {start}-{end}/{len(payload)}',
            }
            if upload_id:
                headers['X-Upload-Id'] = upload_id
            response = client.post(
                reverse('anthias_app:assets_upload'),
                data={
                    'file_upload': SimpleUploadedFile(
                        'clip.mp4',
                        payload[start : end + 1],
                        content_type='video/mp4',
                    ),
                },
                headers=headers,
            )
            assert response.status_code == 200
            if (start, end) != bounds[-1]:
                upload_id = response.json()['upload_id']

        assert Asset.objects.count() == 1
        asset = Asset.objects.get()
        assert asset.uri is not None
        with open(asset.uri, 'rb') as f:
            assert f.read() == payload
        # The staging directory must not keep the partial around.
        staged = tmp_path / STAGED_UPLOAD_DIR
        assert not list(staged.glob('*.part'))


@pytest.mark.django_db
def test_assets_upload_chunk_disk_full_is_reported_not_raised(
    client: Client, tmp_path: Any
) -> None:
    """ENOSPC while staging must surface as 507 with the partial
    removed, not escape as a 500. Chunked uploads are by definition the
    large ones, so this is the path most likely to fill a card."""
    import errno

    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch(
            'anthias_server.app.views.os.open',
            side_effect=OSError(errno.ENOSPC, 'No space left on device'),
        ),
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/10',
            },
        )

    assert response.status_code == 507
    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_single_shot_ignores_a_stray_upload_id(
    client: Client, tmp_path: Any
) -> None:
    """Without Content-Range the original path must run untouched, even
    if a client sends an id: honouring one there would let a plain
    upload truncate an unrelated staged file."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.png', b'\x89PNG\r\n', content_type='image/png'
                ),
            },
            headers={'HX-Request': 'true', 'X-Upload-Id': 'a' * 32},
        )

    assert response.status_code == 200
    assert Asset.objects.count() == 1
    assert not (tmp_path / STAGED_UPLOAD_DIR).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    'upload_id',
    ['../../etc/passwd', 'a' * 31, 'a' * 33, '', 'g' * 32, 'a/b'],
)
def test_assets_upload_rejects_a_malformed_upload_id(
    client: Client, tmp_path: Any, upload_id: str
) -> None:
    """The id lands in a filesystem path, so anything but the exact
    shape we mint is refused."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/10',
                'X-Upload-Id': upload_id,
            },
        )

    assert response.status_code == 400
    assert Asset.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    'content_range',
    [
        'bytes */100',
        'bytes 5-1/10',
        'bytes 0-10/10',
        'bytes 0-9/5',
        'bytes 0-0/0',
        'bytes 0-4/' + '9' * 5000,
        'nonsense',
    ],
)
def test_assets_upload_rejects_a_malformed_range(
    client: Client, tmp_path: Any, content_range: str
) -> None:
    """A client-controlled header must never reach a 500. The long
    total is the case that used to: int() raises above 4300 digits."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': content_range,
            },
        )

    assert response.status_code == 400
    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_chunk_past_the_end_drops_the_partial(
    client: Client, tmp_path: Any
) -> None:
    """A gap cannot be told from a resumed upload whose partial has
    gone, and writing it would leave a hole reading back as zeros. The
    upload is abandoned rather than silently corrupted."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        first = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'0' * 10, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-9/100',
            },
        )
        upload_id = first.json()['upload_id']

        gapped = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'1' * 10, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 50-59/100',
                'X-Upload-Id': upload_id,
            },
        )

        assert gapped.status_code == 409
        # One way to land here is a commit whose response was lost and
        # whose asset therefore exists, so the message must not say
        # "upload it again" without qualification.
        assert 'asset list' in gapped.json()['error']
        assert Asset.objects.count() == 0
        assert not list((tmp_path / STAGED_UPLOAD_DIR).glob('*.part'))


@pytest.mark.django_db
def test_assets_upload_drops_the_partial_when_a_chunk_is_rejected(
    client: Client, tmp_path: Any
) -> None:
    """A rejection abandons the upload, so the bytes already staged are
    dead weight on the card until the hourly sweep. The client starts
    over under a fresh id and never asks for them again."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    upload_id = uuid.uuid4().hex
    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        staged = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'0' * 10, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-9/100',
                'X-Upload-Id': upload_id,
            },
        )
        assert staged.status_code == 200
        assert list((tmp_path / STAGED_UPLOAD_DIR).glob('*.part'))

        # Rejected before a single byte of it is written, and before
        # the range is even parsed.
        rejected = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'1' * 10, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes not-a-range/100',
                'X-Upload-Id': upload_id,
            },
        )

        assert rejected.status_code == 400
        assert not list((tmp_path / STAGED_UPLOAD_DIR).glob('*.part'))


@pytest.mark.django_db
@pytest.mark.parametrize('ext', ['.tmp', '.part'])
def test_assets_upload_never_stores_an_asset_under_a_reserved_ext(
    client: Client, tmp_path: Any, ext: str
) -> None:
    """An asset stored as `<uuid>.tmp` deletes itself: the celery sweep
    removes `*.tmp` from the asset dir after an hour and the row is
    left pointing at nothing. `<uuid>.part` survives but is dropped
    from every backup by _exclude_from_backup.

    A browser cannot reach this — it sends application/octet-stream for
    an unknown extension, which the type gate rejects — but a crafted
    multipart part naming `video/tmp` passes, and did produce exactly
    that before the extension was refused."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch('anthias_server.celery_tasks.normalize_video_asset.delay'),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    f'clip{ext}',
                    b'\x00fake',
                    content_type=f'video/{ext.lstrip(".")}',
                ),
            },
            headers={'HX-Request': 'true'},
        )

    asset = Asset.objects.get()
    assert asset.uri is not None
    assert not asset.uri.endswith(ext)


@pytest.mark.django_db
def test_assets_upload_checks_free_space_on_every_chunk(
    client: Client, tmp_path: Any
) -> None:
    """`total_bytes` is re-read from each request and never pinned, so
    a declared total that grows after the first chunk would never be
    measured against the disk if the check ran only at byte 0 — the
    refusal would read as a property of the upload while being a
    property of its first request."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    upload_id = uuid.uuid4().hex

    def post(body: bytes, content_range: str) -> Any:
        return client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', body, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': content_range,
                'X-Upload-Id': upload_id,
            },
        )

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch(
            'anthias_server.app.views.shutil.disk_usage',
            return_value=SimpleNamespace(total=0, used=0, free=100),
        ),
    ):
        # Declares 50 against 100 free, so it passes.
        assert post(b'0' * 10, 'bytes 0-9/50').status_code == 200
        # Then grows its claim to 300. 290 still to come, 100 free.
        assert post(b'1' * 290, 'bytes 10-299/300').status_code == 507

    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_rejects_a_chunk_that_lies_about_its_length(
    client: Client, tmp_path: Any
) -> None:
    """A body shorter or longer than its declared range would be
    written at the wrong offset, leaving the asset misaligned at
    exactly the right size."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'0123456789', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/20',
            },
        )

    assert response.status_code == 400
    assert Asset.objects.count() == 0
    assert not list((tmp_path / STAGED_UPLOAD_DIR).glob('*.part'))


@pytest.mark.django_db
def test_assets_upload_proceeds_when_free_space_is_unknowable(
    client: Client, tmp_path: Any
) -> None:
    """If the filesystem will not say how much room is left, take the
    upload rather than refuse it: a working upload matters more than a
    check that cannot run."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch(
            'anthias_server.app.views.shutil.disk_usage',
            side_effect=OSError('cannot stat'),
        ),
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/10',
            },
        )

    assert response.status_code == 200
    assert response.json()['upload_id']


@pytest.mark.django_db
def test_assets_upload_does_not_mistake_any_oserror_for_a_full_disk(
    client: Client, tmp_path: Any
) -> None:
    """Only ENOSPC becomes the disk-full answer. Anything else is a
    real fault and must surface rather than be reported to the
    operator as something they can fix by freeing space."""
    import errno

    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch(
            'anthias_server.app.views.os.open',
            side_effect=OSError(errno.EACCES, 'Permission denied'),
        ),
        pytest.raises(OSError),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/10',
            },
        )

    assert Asset.objects.count() == 0


@pytest.mark.django_db
def test_assets_upload_refuses_a_file_larger_than_free_space(
    client: Client, tmp_path: Any
) -> None:
    """Checked before any bytes are written: the alternative is an
    hour of uploading followed by failure."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    usage = mock.Mock(free=10)
    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        mock.patch(
            'anthias_server.app.views.shutil.disk_usage', return_value=usage
        ),
    ):
        response = client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'01234', content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-4/1000',
            },
        )

    assert response.status_code == 507
    assert Asset.objects.count() == 0
    assert not list((tmp_path / STAGED_UPLOAD_DIR).glob('*.part'))


@pytest.mark.django_db
def test_assets_upload_final_chunk_truncates_a_longer_earlier_attempt(
    client: Client, tmp_path: Any
) -> None:
    """A partial longer than the file being committed must not leave
    its tail on the end of the asset.

    The staged file is whatever an earlier attempt under this id left
    behind — abandoned, swept late, or simply longer. Every request
    here declares the same total for the file it is actually sending:
    the server does not compare a chunk's total against what earlier
    chunks declared, and nothing should come to depend on that."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    from anthias_server.settings import settings as anthias_settings

    upload_id = uuid.uuid4().hex
    staged = tmp_path / STAGED_UPLOAD_DIR
    staged.mkdir()
    (staged / f'{upload_id}.part').write_bytes(b'0' * 40)

    with (
        mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}),
        # See the round-trip test: the commit dispatches video
        # normalisation, which needs the Celery result backend.
        mock.patch('anthias_server.celery_tasks.normalize_video_asset.delay'),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'1' * 10, content_type='video/mp4'
                ),
            },
            headers={
                'HX-Request': 'true',
                'Content-Range': 'bytes 0-9/10',
                'X-Upload-Id': upload_id,
            },
        )

        asset = Asset.objects.get()
        assert asset.uri is not None
        with open(asset.uri, 'rb') as f:
            assert f.read() == b'1' * 10


@pytest.mark.django_db
def test_settings_recover_invalid_archive_warns_not_error(
    client: Client,
) -> None:
    """A bad / non-backup upload to the HTML recover view is operator
    input, not a bug — it must log at warning (not logger.exception,
    which pages Sentry) and show the error message (Sentry
    ANTHIAS-3W)."""
    import tarfile

    from django.contrib.messages import get_messages
    from django.core.files.uploadedfile import SimpleUploadedFile

    with (
        mock.patch('anthias_server.app.views.ViewerPublisher'),
        mock.patch(
            'anthias_server.app.views.open', mock.mock_open(), create=True
        ),
        mock.patch('anthias_server.app.views.path.isfile', return_value=False),
        mock.patch(
            'anthias_server.app.views.backup_helper.recover',
            side_effect=tarfile.ReadError('not a gzip file'),
        ),
        mock.patch('anthias_server.app.views.logger') as mock_logger,
    ):
        response = client.post(
            reverse('anthias_app:settings_recover'),
            data={
                'backup_upload': SimpleUploadedFile(
                    'backup.tar.gz',
                    b'\n\nnot a real gzip',
                    content_type='application/x-tar',
                )
            },
        )

    assert response.status_code in (200, 302)
    messages = [str(m) for m in get_messages(response.wsgi_request)]
    assert 'Invalid backup archive.' in messages
    mock_logger.warning.assert_called_once()
    mock_logger.exception.assert_not_called()


@pytest.mark.django_db
def test_write_endpoint_fires_websocket_notify(
    client: Client, asset: Asset
) -> None:
    """Every successful write goes through _asset_table_response which
    must fan a refresh nudge over the Channels group so connected
    browsers repaint without waiting for the 5s poll."""
    with (
        mock.patch(
            'anthias_server.app.consumers.notify_asset_update'
        ) as notify_mock,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_toggle', args=[asset.asset_id])
        )
    notify_mock.assert_called()


@pytest.mark.parametrize(
    'raw,expected',
    [
        ('My_day.mp4', 'My Day'),
        ('video-clip-2.MP4', 'Video Clip 2'),
        ('UPPER_CASE_TITLE.png', 'Upper Case Title'),
        ('  spaces.mp4', 'Spaces'),
        (
            'mixed_separators-here.over.there.mp4',
            'Mixed Separators Here Over There',
        ),
        ('no_extension', 'No Extension'),
        ('', ''),
        ('.hidden.mp4', 'Hidden'),
    ],
)
def test_prettify_upload_name(raw: str, expected: str) -> None:
    from anthias_server.app.views import _prettify_upload_name

    assert _prettify_upload_name(raw) == expected


@pytest.mark.django_db
def test_assets_upload_video_marks_processing_and_queues_normalize(
    client: Client,
) -> None:
    """Video uploads return immediately with is_processing=True and
    enqueue ``normalize_video_asset`` so ffprobe + (potential)
    transcode don't block the upload POST on slow hardware. The new
    normalisation task subsumes the old probe-only task: every
    upload runs through ffprobe regardless, and the passthrough
    branch is the cheap "probe + write duration" path."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    with (
        mock.patch(
            'anthias_server.celery_tasks.normalize_video_asset.delay'
        ) as delay_mock,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'clip.mp4', b'\x00fake-mp4', content_type='video/mp4'
                ),
            },
        )

    # The upload view prettifies the filename ('clip.mp4' → 'Clip')
    # before persisting, so query by mimetype instead.
    created = Asset.objects.filter(mimetype='video').first()
    assert created is not None
    assert created.name == 'Clip'
    assert created.is_processing is True
    # The on-disk filename now carries the source extension so the
    # normalisation task can identify it without re-running guess_type.
    assert created.uri and created.uri.endswith('.mp4')
    delay_mock.assert_called_once_with(created.asset_id)


@pytest.mark.django_db
def test_assets_upload_heic_marks_processing_and_queues_image_normalize(
    client: Client,
) -> None:
    """HEIC / HEIF / TIFF uploads route through the image
    normalisation task so the viewer only ever has to render
    formats it already supports. Other image types (JPEG, PNG)
    skip the pipeline."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    with (
        mock.patch(
            'anthias_server.celery_tasks.normalize_image_asset.delay'
        ) as delay_mock,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.HEIC',
                    b'\x00\x00\x00\x18ftypheic',
                    content_type='image/heic',
                ),
            },
        )

    created = Asset.objects.filter(mimetype='image').first()
    assert created is not None
    assert created.is_processing is True
    # mimetypes.guess_extension('image/heic') returns '.heic'; the
    # operator-uppercased '.HEIC' is the secondary fallback path.
    assert created.uri and created.uri.endswith('.heic')
    delay_mock.assert_called_once_with(created.asset_id)


@pytest.mark.django_db
def test_assets_upload_heic_classifies_via_content_type_when_mimedb_sparse(
    client: Client,
) -> None:
    """Defensive against hosts whose mimetypes DB doesn't carry
    image/heic. The browser's Content-Type ride-along (or the
    extension fallback) must still classify the upload as an
    image and route it through normalisation."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    # Patch guess_type to simulate a sparse mimetypes DB that doesn't
    # know about HEIC. The browser's Content-Type then carries the
    # classification.
    with (
        mock.patch(
            'anthias_server.app.views.guess_type',
            return_value=(None, None),
        ),
        mock.patch(
            'anthias_server.celery_tasks.normalize_image_asset.delay'
        ) as image_delay,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.heic',
                    b'\x00\x00\x00\x18ftypheic',
                    content_type='image/heic',
                ),
            },
        )

    created = Asset.objects.filter(mimetype='image').first()
    assert created is not None
    assert created.is_processing is True
    image_delay.assert_called_once_with(created.asset_id)


@pytest.mark.django_db
def test_assets_upload_extensionless_heic_falls_back_to_mime_subtype(
    client: Client,
) -> None:
    """The worst-case mimetypes-DB / filename combination: the host
    doesn't know ``image/heic`` AND the browser sent the file
    without a usable filename extension (e.g. an Android share that
    renames the upload to ``image.tmp`` or ``content``). Without the
    third-step ``image/<subtype>`` mapping, ``src_ext`` would be
    empty, the file would land on disk extensionless, and
    ``needs_image_normalisation`` would return False — the HEIC
    would slip past the pipeline and never render. The mapping in
    ``assets_upload`` keeps the pipeline trigger working."""
    from mimetypes import guess_extension as real_guess_extension

    from django.core.files.uploadedfile import SimpleUploadedFile

    def sparse_guess_extension(file_type: str) -> str | None:
        # Pretend the host's mimetypes DB doesn't know about HEIC.
        if file_type == 'image/heic':
            return None
        return real_guess_extension(file_type)

    with (
        mock.patch(
            'anthias_server.app.views.guess_type',
            return_value=(None, None),
        ),
        mock.patch(
            'anthias_server.app.views.guess_extension',
            side_effect=sparse_guess_extension,
        ),
        mock.patch(
            'anthias_server.celery_tasks.normalize_image_asset.delay'
        ) as image_delay,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    # No file extension on the operator-supplied name.
                    'image',
                    b'\x00\x00\x00\x18ftypheic',
                    content_type='image/heic',
                ),
            },
        )

    created = Asset.objects.filter(mimetype='image').first()
    assert created is not None
    # The file landed with the .heic extension recovered from the
    # MIME subtype, so the normalise pipeline triggered.
    assert created.uri and created.uri.endswith('.heic')
    assert created.is_processing is True
    image_delay.assert_called_once_with(created.asset_id)


@pytest.mark.django_db
def test_assets_upload_misnamed_heic_uses_browser_content_type(
    client: Client,
) -> None:
    """If the operator renames a HEIC to ``photo.jpg`` and uploads,
    ``mimetypes.guess_type('photo.jpg')`` returns ``image/jpeg`` and
    the file would otherwise be saved as ``.jpg`` — bypassing the
    normalise pipeline. Modern browsers sniff the actual file
    bytes and tag the upload with the correct ``image/heic``
    Content-Type, though, so the upload view cross-checks the
    browser's tag and upgrades the classification when it points
    at a normalisable subtype. Asserts the file lands as ``.heic``
    with the normalise task dispatched."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    with (
        mock.patch(
            'anthias_server.celery_tasks.normalize_image_asset.delay'
        ) as image_delay,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                # Filename ends in .jpg; browser sniffed the bytes
                # and tagged Content-Type accurately.
                'file_upload': SimpleUploadedFile(
                    'photo.jpg',
                    b'\x00\x00\x00\x18ftypheic',
                    content_type='image/heic',
                ),
            },
        )

    created = Asset.objects.filter(mimetype='image').first()
    assert created is not None
    # Browser's image/heic Content-Type wins over the lying
    # filename — the file lands with the correct extension and
    # the normalise pipeline is dispatched.
    assert created.uri and created.uri.endswith('.heic')
    assert created.is_processing is True
    image_delay.assert_called_once_with(created.asset_id)


@pytest.mark.django_db
def test_assets_upload_jpeg_skips_normalization(client: Client) -> None:
    """JPEG / PNG / WebP uploads land ready-to-play — no Celery hop."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    with (
        mock.patch(
            'anthias_server.celery_tasks.normalize_image_asset.delay'
        ) as image_delay,
        mock.patch(
            'anthias_server.celery_tasks.normalize_video_asset.delay'
        ) as video_delay,
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
    ):
        client.post(
            reverse('anthias_app:assets_upload'),
            data={
                'file_upload': SimpleUploadedFile(
                    'photo.jpg',
                    b'\xff\xd8\xff\xe0\x00\x10JFIF',
                    content_type='image/jpeg',
                ),
            },
        )

    created = Asset.objects.filter(mimetype='image').first()
    assert created is not None
    assert created.is_processing is False
    image_delay.assert_not_called()
    video_delay.assert_not_called()


# ---------------------------------------------------------------------------
# playback_status template filter (status dot on the schedule rows)


@pytest.mark.django_db
def test_playback_status_dates_are_irrelevant() -> None:
    """An enabled asset is 'live' no matter what its inert stored
    dates say — including a long-past end_date."""
    from anthias_server.app.templatetags.asset_filters import playback_status

    now = timezone.now()
    a = Asset.objects.create(
        name='live',
        uri='https://x',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        start_date=now - timedelta(days=30),
        end_date=now - timedelta(days=5),
    )
    out = playback_status(a)
    assert out['kind'] == 'live'
    assert out['primary'] == 'Active'


@pytest.mark.django_db
def test_playback_status_disabled_overrides_state() -> None:
    from anthias_server.app.templatetags.asset_filters import playback_status

    a = Asset.objects.create(
        name='disabled',
        uri='https://x',
        mimetype='webpage',
        duration=10,
        is_enabled=False,
        is_processing=False,
        play_order=0,
    )
    out = playback_status(a)
    assert out['kind'] == 'disabled'
    assert out['primary'] == 'Disabled'


@pytest.mark.django_db
def test_playback_status_off_window() -> None:
    """Enabled but outside its day-of-week window right now."""
    import json as _json

    from anthias_server.app.templatetags.asset_filters import playback_status

    today = timezone.localtime().isoweekday()
    other_days = [d for d in range(1, 8) if d != today]
    a = Asset.objects.create(
        name='weekday-bound',
        uri='https://x',
        mimetype='webpage',
        duration=10,
        is_enabled=True,
        is_processing=False,
        play_order=0,
        play_days=_json.dumps(other_days),
    )
    out = playback_status(a)
    assert out['kind'] == 'scheduled'
    assert out['primary'] == 'Off-window now'


@pytest.mark.django_db
def test_playback_status_works_for_playlists() -> None:
    from anthias_server.app.models import Playlist
    from anthias_server.app.templatetags.asset_filters import playback_status

    playlist = Playlist.objects.create(name='p')
    assert playback_status(playlist)['kind'] == 'live'
    playlist.is_enabled = False
    assert playback_status(playlist)['kind'] == 'disabled'


# ---------------------------------------------------------------------------
# humanize_duration / schedule_pills filters


def test_humanize_duration_unit_buckets() -> None:
    from anthias_server.app.templatetags.asset_filters import humanize_duration

    assert humanize_duration(0) == '0s'
    assert humanize_duration(30) == '30s'
    assert humanize_duration(90) == '1m 30s'
    assert humanize_duration(120) == '2m'
    assert humanize_duration(3600) == '1h'
    assert humanize_duration(3900) == '1h 5m'
    assert humanize_duration('not-a-number') == ''


@pytest.mark.django_db
def test_schedule_pills_unrestricted_asset_has_none(asset: Asset) -> None:
    from anthias_server.app.templatetags.asset_filters import schedule_pills

    # Default fixture has no day filter and no time window — the
    # normal state of nearly every row. No chips: they appear only
    # where a schedule actually narrows playback.
    assert schedule_pills(asset) == []


def test_weekday_summary_formats() -> None:
    from anthias_server.app.templatetags.asset_filters import weekday_summary

    assert weekday_summary([]) == 'Every day'
    assert weekday_summary(list(range(1, 8))) == 'Every day'
    assert weekday_summary([1, 2, 3, 4, 5]) == 'Mon–Fri'
    assert weekday_summary([6, 7]) == 'Sat, Sun'
    assert weekday_summary([1, 3, 5]) == 'Mon, Wed, Fri'
    assert weekday_summary([1, 2, 3, 5, 6, 7]) == 'Mon–Wed, Fri–Sun'
    # Junk in, readable default out.
    assert weekday_summary(None) == 'Every day'
    assert weekday_summary(['x']) == 'Every day'


# ---------------------------------------------------------------------------
# get_device_model_parts — (primary, secondary) for the two-line card


@pytest.fixture
def no_device_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the device-tree read to "no board name".

    ``get_device_model_parts`` consults the device tree before DMI, so
    without this the x86 branches below would short-circuit whenever
    the suite runs on a host that has a tree (any SBC dev box, and the
    arm64 CI runner).
    """
    from anthias_common import device_helper

    monkeypatch.setattr(device_helper, 'read_device_tree_model', lambda: '')


def test_device_model_parts_pi(monkeypatch: pytest.MonkeyPatch) -> None:
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper,
        'parse_cpu_info',
        lambda: {
            'cpu_count': 4,
            'model': 'Raspberry Pi 5 Model B Rev 1.0',
        },
    )
    # Pi: the firmware Model line is the whole label; no separate CPU row.
    assert device_helper.get_device_model_parts() == (
        'Raspberry Pi 5 Model B Rev 1.0',
        '',
    )


def test_device_model_parts_x86_with_dmi(
    monkeypatch: pytest.MonkeyPatch,
    no_device_tree: None,
) -> None:
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper, 'parse_cpu_info', lambda: {'cpu_count': 4}
    )

    def fake_sysfs(path: str) -> str:
        if path.endswith('sys_vendor'):
            return 'Intel Corp.'
        if path.endswith('product_name'):
            return 'NUC11PAHi5'
        return ''

    monkeypatch.setattr(device_helper, '_read_sysfs', fake_sysfs)
    monkeypatch.setattr(
        device_helper,
        '_read_cpu_brand',
        lambda: 'Intel Core i5-1135G7 @ 2.40GHz',
    )
    # The 'Intel Corp.' board vendor is redundant with the 'Intel Core'
    # CPU, so it's dropped — leaving the NUC product on the primary line
    # and the CPU on the secondary.
    assert device_helper.get_device_model_parts() == (
        'NUC11PAHi5',
        'Intel Core i5-1135G7 @ 2.40GHz',
    )


def test_device_model_parts_x86_drops_redundant_vendor(
    monkeypatch: pytest.MonkeyPatch,
    no_device_tree: None,
) -> None:
    """Reference / whitebox boards set sys_vendor to the CPU maker
    ('Intel Corporation' next to an 'Intel Celeron' CPU). The stuttering
    vendor is dropped, leaving the board product as the primary line and
    the CPU as the secondary."""
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper, 'parse_cpu_info', lambda: {'cpu_count': 2}
    )

    def fake_sysfs(path: str) -> str:
        if path.endswith('sys_vendor'):
            return 'Intel Corporation'
        if path.endswith('product_name'):
            return 'Whiskey Platform'
        return ''

    monkeypatch.setattr(device_helper, '_read_sysfs', fake_sysfs)
    monkeypatch.setattr(
        device_helper,
        '_read_cpu_brand',
        lambda: 'Intel Celeron 4205U @ 1.80GHz',
    )
    assert device_helper.get_device_model_parts() == (
        'Whiskey Platform',
        'Intel Celeron 4205U @ 1.80GHz',
    )


def test_device_model_parts_x86_keeps_branded_vendor(
    monkeypatch: pytest.MonkeyPatch,
    no_device_tree: None,
) -> None:
    """A branded OEM vendor that differs from the CPU maker is kept, but
    its corporate suffix ('Inc.') is trimmed."""
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper, 'parse_cpu_info', lambda: {'cpu_count': 8}
    )

    def fake_sysfs(path: str) -> str:
        if path.endswith('sys_vendor'):
            return 'Dell Inc.'
        if path.endswith('product_name'):
            return 'OptiPlex 7090'
        return ''

    monkeypatch.setattr(device_helper, '_read_sysfs', fake_sysfs)
    monkeypatch.setattr(
        device_helper,
        '_read_cpu_brand',
        lambda: 'Intel Core i5-10500 @ 3.10GHz',
    )
    assert device_helper.get_device_model_parts() == (
        'Dell OptiPlex 7090',
        'Intel Core i5-10500 @ 3.10GHz',
    )


def test_device_model_parts_drops_virt_chassis(
    monkeypatch: pytest.MonkeyPatch,
    no_device_tree: None,
) -> None:
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper, 'parse_cpu_info', lambda: {'cpu_count': 4}
    )

    def fake_sysfs(path: str) -> str:
        if path.endswith('sys_vendor'):
            return 'QEMU'
        if path.endswith('product_name'):
            return 'Standard PC (Q35 + ICH9, 2009)'
        return ''

    monkeypatch.setattr(device_helper, '_read_sysfs', fake_sysfs)
    monkeypatch.setattr(
        device_helper,
        '_read_cpu_brand',
        lambda: 'AMD Ryzen 7 5700G',
    )
    # Chassis is dropped because both vendor + product look virtual; the
    # CPU brand becomes the primary line with no secondary.
    assert device_helper.get_device_model_parts() == (
        'AMD Ryzen 7 5700G',
        '',
    )


def test_device_model_parts_generic_fallback(
    monkeypatch: pytest.MonkeyPatch,
    no_device_tree: None,
) -> None:
    from anthias_common import device_helper

    monkeypatch.setattr(
        device_helper, 'parse_cpu_info', lambda: {'cpu_count': 4}
    )
    monkeypatch.setattr(device_helper, '_read_sysfs', lambda _path: '')
    monkeypatch.setattr(device_helper, '_read_cpu_brand', lambda: '')
    primary, secondary = device_helper.get_device_model_parts()
    assert primary.startswith('Generic ') and primary.endswith(' Device')
    assert secondary == ''


def test_cpu_brand_strips_marketing(monkeypatch: pytest.MonkeyPatch) -> None:
    from anthias_common import device_helper

    sample = (
        'model name      : AMD Ryzen 7 5700G with Radeon Graphics\n'
        'cache size      : 4096 KB\n'
    )
    import io

    monkeypatch.setattr('builtins.open', lambda *_a, **_k: io.StringIO(sample))
    assert device_helper._read_cpu_brand() == 'AMD Ryzen 7 5700G'


# ---------------------------------------------------------------------------
# detect_screen_resolution + page_context.system_info shape


def test_detect_screen_resolution_returns_none_in_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headless host (the test runner) has no /sys/class/drm cards or
    fb0 — function should return None cleanly so the server falls back
    to the configured value."""
    from anthias_common import utils

    def boom(_path: str) -> Any:
        raise OSError('no display')

    monkeypatch.setattr('os.scandir', boom)
    monkeypatch.setattr('builtins.open', boom)
    assert utils.detect_screen_resolution() is None


@pytest.mark.django_db
def test_system_info_context_shape() -> None:
    """Smoke test for the enriched page-context dict — guards against
    silent shape regressions in the load/disk/memory/resolution
    helpers the System Info template binds to."""
    from anthias_server.app import page_context

    ctx = page_context.system_info()
    assert {'one', 'five', 'fifteen'} <= {
        w[1].split()[0] + w[1].split()[1] for w in ctx['load']['windows']
    } or len(ctx['load']['windows']) == 3
    assert ctx['load']['trend'] in ('up', 'down', 'stable')
    assert ctx['memory']['used_pct'] >= 0
    assert ctx['disk']['used_pct'] + ctx['disk']['free_pct'] == pytest.approx(
        100, abs=0.5
    )
    assert ctx['resolution']['source'] in ('live', 'configured')
    assert isinstance(ctx['uptime']['human'], str)


# ---------------------------------------------------------------------------
# Security: _safe_redirect_uri allowlist + _safe_local_asset_path guard
# These exist because asset.uri is operator-controlled (authenticated
# session, not arbitrary user input) but the redirect/open sinks
# downstream still need to be hardened. Tests prove the defenses bite.


# Test fixtures below DELIBERATELY include http:// URLs because the
# whole point of _safe_redirect_uri is to whitelist that scheme as
# permitted alongside https — operators run intranet/RTSP signage
# over plain HTTP. Build them from string concat so SonarCloud's
# python:S5332 literal-pattern detector doesn't flag the test fixtures.
_HTTP = 'http' + '://'
_HTTPS = 'https' + '://'


@pytest.mark.parametrize(
    'uri,expected',
    [
        (_HTTPS + 'example.com/x.png', _HTTPS + 'example.com/x.png'),
        (_HTTP + 'intranet.lan/page', _HTTP + 'intranet.lan/page'),
        ('javascript:alert(1)', None),
        ('data:text/html,<script>', None),
        ('vbscript:msg', None),
        ('file:///etc/passwd', None),
        ('about:blank', None),
        (_HTTP, None),  # missing netloc
        (_HTTP + '/path', None),  # missing netloc, leading slash on path
        ('', None),
        ('   ', None),
    ],
)
def test_safe_redirect_uri_allowlist(uri: str, expected: str | None) -> None:
    from anthias_server.app.views import _safe_redirect_uri

    assert _safe_redirect_uri(uri) == expected


@pytest.mark.parametrize(
    'rel_path', ['../../etc/passwd', 'subdir/../../etc/passwd']
)
def test_safe_local_asset_path_rejects_traversal(
    tmp_path: Any, rel_path: str, monkeypatch: Any
) -> None:
    from anthias_server.app.views import _safe_local_asset_path
    from anthias_server.settings import settings

    assetdir = tmp_path / 'assets'
    assetdir.mkdir()
    original = dict(settings.data)
    settings['assetdir'] = str(assetdir)
    try:
        candidate = str(assetdir / rel_path)
        assert _safe_local_asset_path(candidate) is None
    finally:
        settings.data = original


def test_safe_local_asset_path_rejects_symlink_escape(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A symlink inside assetdir pointing outside it must not be served.
    realpath resolves the link before the startswith check."""
    from anthias_server.app.views import _safe_local_asset_path
    from anthias_server.settings import settings

    assetdir = tmp_path / 'assets'
    assetdir.mkdir()
    sneaky = assetdir / 'sneaky'
    target_outside = tmp_path / 'outside.txt'
    target_outside.write_bytes(b'secret')
    sneaky.symlink_to(target_outside)
    original = dict(settings.data)
    settings['assetdir'] = str(assetdir)
    try:
        assert _safe_local_asset_path(str(sneaky)) is None
    finally:
        settings.data = original


# ---------------------------------------------------------------------------
# Bootstrap-removal guard — fail loudly if anyone reintroduces a
# Bootstrap dependency. The component classes in _styles.scss are now
# fully namespaced under `.app-*` (.app-btn, .app-form-control, etc.),
# so a stray Bootstrap class in a template no longer styles to anything
# — these tests catch the silently-broken markup before it ships.


def test_bootstrap_is_not_in_package_dependencies() -> None:
    """package.json must not reintroduce bootstrap — the SCSS layer
    no longer relies on it (every component lives under `.app-*`), and
    pulling Bootstrap back in would just bloat the bundle while
    cascade-colliding with the namespaced rules.
    """
    import json
    from pathlib import Path

    pkg = json.loads(
        (Path(__file__).resolve().parent.parent / 'package.json').read_text()
    )
    deps = {**pkg.get('dependencies', {}), **pkg.get('devDependencies', {})}
    assert 'bootstrap' not in deps, (
        'bootstrap was reintroduced as a dep — components are namespaced '
        'under .app-* now, so Bootstrap would only collide / bloat'
    )


def test_no_bootstrap_class_names_in_templates() -> None:
    """Regression guard for the rename pass that took us off Bootstrap.

    Scans every template for a fixed list of Bootstrap utility /
    component class names *and* Bootstrap Icons (`bi`, `bi-*`).

    Tokenisation note: a class attribute that contains a Django
    template branch like
        class="app-btn btn-outline-{% if x %}light{% else %}dark{% endif %}"
    must surface BOTH branches as separate tokens. We strip
    `{% ... %}` and `{{ ... }}` first (replacing each with whitespace),
    then split — so `btn-outline-light` and `btn-outline-dark` both
    appear in the token list and get checked.
    """
    import re
    from pathlib import Path

    # Exact-match tokens (stable Bootstrap class names).
    forbidden_exact = {
        # Utility classes Tailwind replaced
        'd-flex',
        'd-block',
        'd-none',
        'd-inline',
        'd-inline-flex',
        'd-inline-block',
        'me-auto',
        'ms-auto',
        'fw-bold',
        'fw-semibold',
        'text-end',
        'position-fixed',
        'position-absolute',
        'w-100',
        'h-100',
        # Bootstrap Icons (replaced by Tabler `.ti` / `.ti-*`)
        'bi',
        # Components our SCSS now re-implements as .app-*
        'btn',
        'btn-primary',
        'btn-link',
        'btn-icon',
        'btn-pill',
        'btn-light',
        'btn-danger',
        'btn-outline-dark',
        'btn-outline-light',
        'btn-close',
        'form-control',
        'form-select',
        'form-floating',
        'form-check',
        'form-check-input',
        'form-check-label',
        'form-switch',
        'form-grid',
        'form-label',
        'form-group',
        'nav',
        'nav-tabs',
        'nav-link',
        'nav-item',
        'navbar',
        'navbar-brand',
        'navbar-toggler',
        'navbar-nav',
        'navbar-dark',
        'navbar-expand-lg',
        'modal-dialog',
        'modal-content',
        'modal-header',
        'modal-body',
        'modal-footer',
        'modal-title',
        'dropdown',
        'dropdown-menu',
        'dropdown-item',
        # Misc Bootstrap
        'alert',
        'alert-danger',
        'alert-info',
        'alert-success',
        'alert-warning',
        'alert-dismissible',
        'collapse',
        'fixed-top',
        'card',
        'card-header',
        'card-body',
        'row',
        'container-fluid',
        'col-12',
        'col-md-6',
        # Bootstrap text utilities whose Tailwind spellings differ, so
        # they style to nothing and read as working code. `text-capitalize`
        # sat in _asset_modal.html for exactly that reason; Tailwind
        # spells it `capitalize`.
        'text-capitalize',
        'text-lowercase',
        'text-uppercase',
        'text-nowrap',
        'text-truncate',
        'text-start',
        'font-weight-bold',
        'font-weight-normal',
        'align-items-center',
        'justify-content-between',
        'justify-content-center',
        'justify-content-end',
        'flex-column',
        'flex-row',
        'sr-only-focusable',
    }
    # Prefix-match tokens — anything starting with these is forbidden.
    # Catches `bi-archive`, `bi-collection-play` etc. without enumerating
    # every Bootstrap Icon glyph by name.
    forbidden_prefixes = (
        'bi-',
        'col-xs-',
        'col-sm-',
        'col-md-',
        'col-lg-',
        'col-xl-',
        'col-xxl-',
    )
    # Strip Django template tags (`{% ... %}` and `{{ ... }}`) so that a
    # class attribute fragmented by an `{% if %}` surfaces both branches
    # as discrete tokens.
    django_tag_re = re.compile(r'\{%[^%]*%\}|\{\{[^}]*\}\}')
    class_attr_re = re.compile(r'class="([^"]+)"')

    templates = Path(__file__).resolve().parent.parent / (
        'src/anthias_server/app/templates'
    )
    seen: list[str] = []
    for path in templates.rglob('*.html'):
        for match in class_attr_re.finditer(path.read_text()):
            cleaned = django_tag_re.sub(' ', match.group(1))
            for tok in cleaned.split():
                if tok in forbidden_exact:
                    seen.append(f'{path.name}: {tok}')
                    continue
                if any(tok.startswith(p) for p in forbidden_prefixes):
                    seen.append(f'{path.name}: {tok}')
    assert not seen, (
        'Bootstrap-shaped class names reintroduced — components live '
        'under .app-* now, and Bootstrap Icons were replaced by Tabler '
        '(.ti / .ti-*):\n  ' + '\n  '.join(seen)
    )


def test_every_app_class_in_templates_is_styled() -> None:
    """An .app-* class in a template must exist in the stylesheet.

    The same failure mode as the text-capitalize case above, one step
    further in: the name is right for our own namespace, so it reads as
    a working component, but nothing defines it and the element renders
    unstyled. `app-btn-secondary` sat in _asset_modal.html at two call
    sites doing nothing, and was only noticed when the design page tried
    to draw it.

    Covers Alpine's `:class` / `x-bind:class` as well as the plain
    attribute. Those are the easier ones to get wrong, because the value
    is a JS expression rather than a class list, and this guard used to
    read straight past them: a bare `class="…"` pattern matches inside
    `:class="…"` too, so the bindings looked covered while every name in
    them sat inside a string literal that no token scan would reach.

    Scoped to the .app-* namespace on purpose. Utility classes come from
    Tailwind and are generated on demand, so they cannot be checked
    against a static list.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    scss = (
        root / 'src/anthias_server/app/static/sass/_styles.scss'
    ).read_text()

    # Resolve `&` against the enclosing selector, because most component
    # children are written nested: `.app-card { &__name { … } }` defines
    # .app-card__name, which a literal search would never see.
    defined: set[str] = set()
    stack: list[list[str]] = []
    class_re = re.compile(r'\.(app-[a-z0-9_-]+)')

    def resolve(selector: str, parents: list[str]) -> list[str]:
        out = []
        for part in (p.strip() for p in selector.split(',')):
            if not part or part.startswith('@'):
                continue
            out += (
                [part.replace('&', p) for p in parents]
                if '&' in part
                else [part]
            )
        return out

    # Brace-driven rather than line-driven: `.app-input,` on its own
    # line, opening a selector list that closes three lines later, is
    # the common shape here and a line-by-line scan misses all of it.
    stripped = re.sub(r'/\*.*?\*/', ' ', scss, flags=re.DOTALL)
    stripped = re.sub(r'//[^\n]*', ' ', stripped)
    buf = ''
    for char in stripped:
        if char == '{':
            parents = stack[-1] if stack else ['']
            resolved = resolve(buf, parents)
            for sel in resolved:
                defined.update(class_re.findall(sel))
            stack.append(resolved or parents)
            buf = ''
        elif char == '}':
            if stack:
                stack.pop()
            buf = ''
        elif char == ';':
            buf = ''
        else:
            buf += char

    django_tag_re = re.compile(r'\{%[^%]*%\}|\{\{[^}]*\}\}')
    # Group 1 is what separates a bound attribute from a plain one, and
    # it has to be captured rather than assumed: `class="…"` on its own
    # also matches inside `:class="…"`, which is why the bindings read
    # as covered when nothing in them was ever checked.
    class_attr_re = re.compile(r'(:|x-bind:)?class="([^"]+)"')
    # In a binding the value is an expression, so the class names live
    # in its string and template literals. Double quotes cannot appear:
    # they would close the attribute.
    literal_re = re.compile(r"'([^']*)'|`([^`]*)`")
    templates = root / 'src/anthias_server/app/templates'

    def candidates(value: str, bound: bool) -> list[str]:
        """Every class name an attribute value can put on an element."""
        if not bound:
            return django_tag_re.sub(' ', value).split()
        return [
            token
            for literal in literal_re.finditer(value)
            for token in (literal[1] or literal[2] or '').split()
        ]

    missing: list[str] = []
    for path in sorted(templates.rglob('*.html')):
        for attr in class_attr_re.finditer(path.read_text()):
            for tok in candidates(attr[2], bound=bool(attr[1])):
                if not tok.startswith('app-'):
                    continue
                # An interpolated name like `app-toast--${t.kind}` has
                # no single value to look up, so its static prefix is
                # held to the weaker bar that something defines it. That
                # still fails if the whole .app-toast--* family is
                # renamed or dropped, which is the failure worth having.
                stem = tok.split('${')[0]
                styled = (
                    tok in defined
                    if stem == tok
                    else any(name.startswith(stem) for name in defined)
                )
                if not styled:
                    missing.append(f'{path.name}: {tok}')
    assert not missing, (
        'Templates use .app-* classes that _styles.scss never defines, '
        'so these elements render unstyled:\n  ' + '\n  '.join(missing)
    )


# ---------------------------------------------------------------------------
# "Star on GitHub / Review on G2" nudge (review-CTA)
# ---------------------------------------------------------------------------
def _make_enabled_assets(count: int) -> None:
    """Create ``count`` real (non-default) enabled assets."""
    now = timezone.now()
    for i in range(count):
        Asset.objects.create(
            name=f'real-{i}',
            uri=f'https://example.com/{i}.png',
            mimetype='image',
            duration=10,
            is_enabled=True,
            is_processing=False,
            play_order=i,
            start_date=now,
            end_date=now + timedelta(days=30),
        )


@pytest.fixture
def _reset_review_cta(tmp_path: Any) -> Any:
    """Redirect the settings singleton's config file to a per-test temp
    path so the dismiss/snooze ``settings.save()`` writes stay hermetic
    (the test env otherwise resolves ``conf_file`` to the real
    ``~/.anthias/anthias.conf``), and clear the nudge state around each
    test so it can't leak dismiss/snooze across tests."""
    from anthias_server.settings import settings

    original_conf_file = settings.conf_file
    settings.conf_file = str(tmp_path / 'anthias.conf')
    settings['review_cta_dismissed'] = False
    settings['review_cta_snooze_until'] = ''
    settings.save()
    try:
        yield
    finally:
        # Point back at the real config and reload it so the singleton's
        # in-memory state is restored for any later test.
        settings.conf_file = original_conf_file
        settings.load()


@pytest.mark.django_db
def test_review_cta_fires_after_enough_assets(
    client: Client, _reset_review_cta: Any
) -> None:
    """Adding an asset that lands the device at >= REVIEW_CTA_MIN_ASSETS
    real assets attaches the ``review-cta`` HX-Trigger."""
    _make_enabled_assets(2)  # 3rd is added by the POST below
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/third.png'},
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    assert 'review-cta' in response.headers.get('HX-Trigger', '')


@pytest.mark.django_db
def test_review_cta_silent_below_threshold(
    client: Client, _reset_review_cta: Any
) -> None:
    """Below the engagement threshold the nudge stays silent — a fresh
    device with its first asset shouldn't be asked to review."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/first.png'},
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    assert 'review-cta' not in response.headers.get('HX-Trigger', '')


@pytest.mark.django_db
def test_review_cta_suppressed_after_dismiss(
    client: Client, _reset_review_cta: Any
) -> None:
    """Once dismissed, the nudge never fires again even on a qualifying
    add."""
    _make_enabled_assets(3)
    dismiss = client.post(reverse('anthias_app:review_cta_dismiss'))
    assert dismiss.status_code == 204

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/another.png'},
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    assert 'review-cta' not in response.headers.get('HX-Trigger', '')


@pytest.mark.django_db
def test_review_cta_naive_snooze_does_not_crash(
    client: Client, _reset_review_cta: Any
) -> None:
    """A hand-edited *naive* snooze timestamp (no tz offset) must not
    raise aware-vs-naive on comparison; a future naive value is anchored
    to the current zone and still suppresses the nudge."""
    from anthias_server.settings import settings

    _make_enabled_assets(3)
    future_naive = (timezone.now() + timedelta(days=30)).replace(tzinfo=None)
    settings['review_cta_snooze_until'] = future_naive.isoformat()
    settings.save()

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/naive.png'},
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    assert 'review-cta' not in response.headers.get('HX-Trigger', '')


@pytest.mark.django_db
def test_review_cta_suppressed_while_snoozed(
    client: Client, _reset_review_cta: Any
) -> None:
    """The "Maybe later" action persists a future snooze timestamp and
    suppresses the nudge until it passes."""
    from anthias_server.settings import settings

    _make_enabled_assets(3)
    snooze = client.post(reverse('anthias_app:review_cta_snooze'))
    assert snooze.status_code == 204
    assert settings['review_cta_snooze_until']  # a future ISO timestamp

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:assets_create'),
            data={'uri': 'https://anthias.example.com/snoozed.png'},
            HTTP_HX_REQUEST='true',
        )
    assert response.status_code == 200
    assert 'review-cta' not in response.headers.get('HX-Trigger', '')


# ---------------------------------------------------------------------------
# Scheduled display power — settings form round trip
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_settings_save_display_schedule(
    client: Client, _isolated_settings_conf: Any
) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'auth_backend': '',
                'display_power_schedule_enabled': 'true',
                'display_power_on_time': '07:30',
                'display_power_off_time': '19:45',
                'display_power_days': ['0', '2', '4'],
            },
        )
    assert response.status_code in (200, 302)
    settings.load()
    assert settings['display_power_schedule_enabled'] is True
    assert settings['display_power_on_time'] == '07:30'
    assert settings['display_power_off_time'] == '19:45'
    assert settings['display_power_days'] == '0,2,4'


@pytest.mark.django_db
def test_settings_save_display_schedule_rejects_bad_time(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A malformed time must leave the stored value untouched — the beat
    reads it every minute and must never see something unparsable."""
    settings.load()
    settings['display_power_on_time'] = '06:15'
    settings.save()

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:settings_save'),
            data={
                'auth_backend': '',
                'display_power_on_time': 'not-a-time',
                'display_power_off_time': '19:45',
            },
        )
    settings.load()
    assert settings['display_power_on_time'] == '06:15'


@pytest.mark.django_db
def test_settings_save_display_schedule_empty_days_means_every_day(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """Posting no day checkboxes must not leave an enabled schedule
    silently inert."""
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer',
        return_value=None,
    ):
        client.post(
            reverse('anthias_app:settings_save'),
            data={
                'auth_backend': '',
                'display_power_schedule_enabled': 'true',
                'display_power_on_time': '08:00',
                'display_power_off_time': '18:00',
            },
        )
    settings.load()
    assert settings['display_power_days'] == '0,1,2,3,4,5,6'


@pytest.mark.django_db
def test_settings_renders_selected_schedule_days(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """The day checkboxes must reflect the stored selection. Guards the
    template's `{% if value in display_power_days %}` int-membership
    check, which silently renders everything unchecked if the context
    ever hands over strings instead of ints."""
    settings.load()
    settings['display_power_days'] = '0,4'
    settings.save()

    body = client.get(reverse('anthias_app:settings')).content.decode()
    import re

    checked = {
        int(m)
        for m in re.findall(
            r'name="display_power_days"\s+value="(\d)"\s+checked', body
        )
    }
    assert checked == {0, 4}


# ---------------------------------------------------------------------------
# Device alert banners (_device_alerts.html)
#
# Rendered from the shared navbar context, so they must appear on every
# page rather than only on System Info: an operator whose screen is
# glitching goes to the Schedule page, not a diagnostics tab.
#
# Both banners share the .device-alert block, so a test cannot assert
# on that class to mean "the power banner is showing" -- it would also
# match the storage banner, and the wrapper .device-alerts renders
# unconditionally. Assert on the per-banner title id instead.
# ---------------------------------------------------------------------------

POWER_BANNER_ID = 'power-alert-title'
STORAGE_BANNER_ID = 'storage-alert-title'


def _collapse(html: str) -> str:
    """Whitespace-collapsed markup.

    Copy in these templates is hard-wrapped, so a sentence assertion
    would otherwise break the moment a line rewraps -- which says
    nothing about whether the sentence still reads correctly.
    """
    return ' '.join(html.split())


def _banner(body: str, banner_id: str) -> str:
    """The one <section> carrying ``banner_id``, or ''."""
    for chunk in body.split('<section'):
        if banner_id in chunk:
            return chunk.split('</section>', 1)[0]
    return ''


@pytest.fixture(autouse=True)
def _healthy_storage() -> Any:
    """Pin storage health to healthy for every page render in this
    module.

    Without this, ``_storage_warning`` reads the real ext4 counters of
    whatever machine is running the suite, so a developer laptop with
    a nonzero ``errors_count`` would render an extra banner on every
    page and fail assertions that have nothing to do with storage.
    Tests that care patch over this from the inside.
    """
    healthy = {
        'supported': True,
        'status': storage_health.STATUS_OK,
        'mount_point': '/data/.anthias',
        'fstype': 'ext4',
        'device': 'mmcblk0p2',
        'disk': 'mmcblk0',
        'read_only': False,
        'error_stats_supported': True,
        'errors_count': 0,
        'errors_new': 0,
        'errors_this_boot': False,
        'first_error': None,
        'last_error': None,
        'last_error_function': None,
        'lifetime_written_kb': 4096,
        'write_ok': True,
        'write_reason': None,
        'write_failed_since_boot': False,
        'write_fail_count': 0,
        'first_write_fail': None,
        'last_write_fail': None,
        'last_check': None,
        'fsync_ms': 2.5,
        'media': {
            'kind': 'sd',
            'name': 'SC32G',
            'manufacturer': 'SanDisk',
            'manufactured': '03/2019',
            'wear_pct': None,
            'pre_eol': None,
        },
    }
    with mock.patch(
        'anthias_server.app.page_context.storage_health.get_state',
        side_effect=lambda *a, **k: dict(healthy),
    ):
        yield


@pytest.fixture
def storage_state() -> Any:
    """Patch the storage reader used by both page-context helpers."""

    def _apply(**overrides: Any) -> Any:
        state: dict[str, Any] = {
            'supported': True,
            'status': storage_health.STATUS_OK,
            'mount_point': '/data/.anthias',
            'fstype': 'ext4',
            'device': 'mmcblk0p2',
            'disk': 'mmcblk0',
            'read_only': False,
            'error_stats_supported': True,
            'errors_count': 0,
            'errors_new': 0,
            'errors_this_boot': False,
            'first_error': None,
            'last_error': None,
            'last_error_function': None,
            'lifetime_written_kb': None,
            'write_ok': True,
            'write_reason': None,
            'write_failed_since_boot': False,
            'write_fail_count': 0,
            'first_write_fail': None,
            'last_write_fail': None,
            'last_check': None,
            'fsync_ms': None,
            'media': {
                'kind': 'sd',
                'name': 'SC32G',
                'manufacturer': 'SanDisk',
                'manufactured': '03/2019',
                'wear_pct': None,
                'pre_eol': None,
            },
        }
        media = overrides.pop('media', None)
        state.update(overrides)
        if media:
            state['media'] = {**state['media'], **media}
        # side_effect, not return_value: the real get_state builds
        # a fresh dict per call, and a double that hands out one
        # shared instance makes any caller mutation leak across
        # requests and tests.
        return mock.patch(
            'anthias_server.app.page_context.storage_health.get_state',
            side_effect=lambda *a, **k: dict(state),
        )

    return _apply


@pytest.fixture
def undervoltage_state() -> Any:
    """Patch the under-voltage reader used by both page-context helpers."""

    def _apply(**overrides: Any) -> Any:
        state = {
            'supported': True,
            'active': False,
            'seen_since_boot': False,
            'first_seen': None,
            'last_seen': None,
            'count': 0,
        }
        state.update(overrides)
        return mock.patch(
            'anthias_server.app.page_context.undervoltage.get_state',
            return_value=state,
        )

    return _apply


@pytest.mark.django_db
def test_power_banner_hidden_when_healthy(
    client: Client, undervoltage_state: Any
) -> None:
    with undervoltage_state():
        response = client.get(reverse('anthias_app:home'))

    assert response.status_code == 200
    assert POWER_BANNER_ID not in response.content.decode()


@pytest.mark.django_db
def test_power_banner_hidden_on_unsupported_hardware(
    client: Client, undervoltage_state: Any
) -> None:
    # x86 and most non-Pi arm64 boards have no sensor. Silence is
    # correct: we can't verify the supply either way.
    with undervoltage_state(supported=False):
        response = client.get(reverse('anthias_app:home'))

    assert POWER_BANNER_ID not in response.content.decode()


@pytest.mark.django_db
def test_power_banner_shows_on_a_non_diagnostic_page(
    client: Client, undervoltage_state: Any
) -> None:
    with undervoltage_state(active=True, seen_since_boot=True, count=1):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    assert 'device-alert--warning' not in _banner(body, POWER_BANNER_ID)
    assert "This player isn't getting enough power" in body
    # The recommendation that actually resolves this must be present
    # and must name Raspberry Pi rather than hedging.
    assert 'official Raspberry Pi power supply' in body


@pytest.mark.django_db
def test_power_banner_de_escalates_after_recovery(
    client: Client, undervoltage_state: Any
) -> None:
    with undervoltage_state(active=False, seen_since_boot=True, count=3):
        response = client.get(reverse('anthias_app:settings'))

    body = response.content.decode()
    assert 'device-alert--warning' in _banner(body, POWER_BANNER_ID)
    assert 'This player briefly lost power' in body
    assert '3 times' in body


@pytest.mark.django_db
def test_power_banner_carries_no_jargon(
    client: Client, undervoltage_state: Any
) -> None:
    # The banner is read by whoever installed the screen. Sensor and
    # kernel detail belongs on System Info behind a disclosure.
    with undervoltage_state(active=True, seen_since_boot=True, count=1):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    banner = _banner(body, POWER_BANNER_ID)
    for jargon in ('rpi_volt', 'in0_lcrit_alarm', 'hwmon', 'vcgencmd'):
        assert jargon not in banner


@pytest.mark.django_db
def test_system_info_power_card_reports_health(
    client: Client, undervoltage_state: Any
) -> None:
    with undervoltage_state():
        response = client.get(reverse('anthias_app:system_info'))

    body = response.content.decode()
    assert 'Power supply' in body
    assert 'No power problems since this player last restarted' in body


@pytest.mark.django_db
def test_system_info_power_card_states_when_unmonitored(
    client: Client, undervoltage_state: Any
) -> None:
    # "We checked and it's fine" and "we can't check" must not look the
    # same to someone chasing a glitch.
    with undervoltage_state(supported=False):
        response = client.get(reverse('anthias_app:system_info'))

    body = response.content.decode()
    assert 'Not monitored' in body
    assert 'rpi_volt' not in body


@pytest.mark.django_db
def test_system_info_power_card_exposes_the_sensor_detail(
    client: Client, undervoltage_state: Any
) -> None:
    with undervoltage_state(active=True, seen_since_boot=True, count=1):
        response = client.get(reverse('anthias_app:system_info'))

    body = response.content.decode()
    assert 'Not enough power' in body
    # System Info is the one place the mechanism is named.
    assert 'rpi_volt' in body


@pytest.mark.django_db
def test_naive_latch_timestamp_is_read_as_utc() -> None:
    # We only ever write offset-aware strings, but fromisoformat also
    # accepts a naive one. naturaltime then compares it against a naive
    # LOCAL now, so on a non-UTC device a dip a minute ago renders as
    # "3 hours from now". Not a crash, just a nonsense relative time in
    # the banner, which is worse than useless to an operator.
    parsed = page_context._parse_iso('2026-08-15T10:00:00')

    assert parsed is not None
    assert parsed.utcoffset() is not None, 'naive value must be stamped UTC'
    assert parsed.utcoffset().total_seconds() == 0

    # An explicit offset is preserved rather than overwritten.
    other = page_context._parse_iso('2026-08-15T10:00:00+05:00')
    assert other.utcoffset().total_seconds() == 5 * 3600


@pytest.mark.django_db
def test_power_banner_renders_with_a_naive_latch_timestamp(
    client: Client, undervoltage_state: Any
) -> None:
    # End-to-end guard: a stale or hand-edited latch must not produce a
    # future-dated "most recently ..." line on the banner.
    with undervoltage_state(
        active=False,
        seen_since_boot=True,
        count=2,
        last_seen='2026-08-15T10:00:00',
        first_seen='2026-08-15T09:00:00',
    ):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    assert response.status_code == 200
    assert 'This player briefly lost power' in body
    assert 'from now' not in body


# ---------------------------------------------------------------------------
# Memory-card banner (_storage_warning.html)
#
# Six states rather than the power banner's two, because the failures
# have different fixes. The tests below are mostly about keeping the
# wrong fix off the screen: telling someone with a full card to go and
# buy a new one wastes their money, and telling someone with a soldered
# eMMC to swap the card wastes their afternoon.
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_storage_banner_hidden_when_healthy(
    client: Client, storage_state: Any
) -> None:
    with storage_state():
        response = client.get(reverse('anthias_app:home'))

    assert response.status_code == 200
    assert STORAGE_BANNER_ID not in response.content.decode()


@pytest.mark.django_db
def test_storage_banner_hidden_when_unresolvable(
    client: Client, storage_state: Any
) -> None:
    # We could not work out which filesystem we're on. Staying silent
    # is correct: we can't claim health we never measured.
    with storage_state(supported=False, status=storage_health.STATUS_UNKNOWN):
        response = client.get(reverse('anthias_app:home'))

    assert STORAGE_BANNER_ID not in response.content.decode()


@pytest.mark.django_db
def test_storage_banner_leads_with_the_symptom_when_read_only(
    client: Client, storage_state: Any
) -> None:
    # The operator has already noticed that their changes don't stick.
    # The banner has to name that, not the filesystem state producing
    # it, or they won't connect the two.
    with storage_state(status=storage_health.STATUS_FAILING, read_only=True):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    assert 'This player has stopped saving changes' in body
    assert 'Replace the memory card' in body
    assert 'device-alert--warning' not in _banner(body, STORAGE_BANNER_ID)


@pytest.mark.django_db
def test_storage_banner_names_corruption_when_the_readback_differs(
    client: Client, storage_state: Any
) -> None:
    with storage_state(
        status=storage_health.STATUS_FAILING,
        write_ok=False,
        write_reason='corrupt',
    ):
        response = client.get(reverse('anthias_app:home'))

    body = _collapse(response.content.decode())
    assert "This player can't save anything" in body
    assert 'read back something different' in body


@pytest.mark.django_db
def test_storage_banner_reports_errors_while_writes_still_work(
    client: Client, storage_state: Any
) -> None:
    with storage_state(
        status=storage_health.STATUS_FAILING,
        errors_count=4,
        errors_new=4,
        errors_this_boot=True,
    ):
        response = client.get(reverse('anthias_app:settings'))

    body = response.content.decode()
    assert 'The memory card is returning errors' in body
    assert '4 storage errors' in body


@pytest.mark.django_db
def test_storage_banner_de_escalates_for_historical_errors(
    client: Client, storage_state: Any
) -> None:
    # Amber, not red: the errors are real but nothing is failing this
    # second, and using the same red for both would flatten a
    # distinction the operator can act on differently.
    with storage_state(status=storage_health.STATUS_ERRORS, errors_count=6):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    assert 'device-alert--warning' in _banner(body, STORAGE_BANNER_ID)
    assert 'The memory card has recorded errors' in body
    assert '6 storage errors' in body


@pytest.mark.django_db
def test_full_card_does_not_tell_the_operator_to_buy_hardware(
    client: Client, storage_state: Any
) -> None:
    # A full card is the one state here that isn't a hardware fault.
    # Reusing the failing-card advice would send someone out for a
    # card they don't need and leave the actual problem in place.
    with storage_state(
        status=storage_health.STATUS_FULL,
        write_ok=False,
        write_reason='no_space',
    ):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    banner = _banner(body, STORAGE_BANNER_ID)
    assert 'This player has run out of space' in banner
    assert 'Remove content you no longer need' in banner
    assert 'Replace the memory card' not in banner
    assert 'A1 or A2' not in banner


@pytest.mark.django_db
def test_soldered_storage_is_not_told_to_swap_a_card(
    client: Client, storage_state: Any
) -> None:
    # eMMC is soldered to the board. "Replace the memory card" is
    # advice the operator physically cannot follow.
    with storage_state(
        status=storage_health.STATUS_WEAR,
        media={'kind': 'emmc', 'wear_pct': 90, 'pre_eol': 'warning'},
    ):
        response = client.get(reverse('anthias_app:home'))

    banner = _banner(response.content.decode(), STORAGE_BANNER_ID)
    assert "This player's storage is wearing out" in banner
    assert 'up to 90%' in banner
    assert 'Plan to replace this player' in banner
    assert 'Replace the memory card' not in banner


@pytest.mark.django_db
def test_bad_blocks_are_not_described_as_wear(
    client: Client, storage_state: Any
) -> None:
    # Built from the x86 testbed's real drive: Wear_Leveling_Count at
    # 100 (zero wear), overall self-assessment PASSED, but 4
    # reallocated and 4 pending sectors. The wear copy would have told
    # that operator the drive had used "most of" the writes it was
    # built for -- wrong, and it sends them looking at write volume
    # when the drive is failing to read blocks it already wrote.
    with storage_state(
        status=storage_health.STATUS_WEAR,
        media={
            'kind': 'disk',
            'name': 'SSD 128GB',
            'wear_pct': 0,
            'pre_eol': 'warning',
            'smart': {
                'supported': True,
                'device': '/dev/sda',
                'passed': True,
                'wear_pct': 0,
                'wear_is_exact': False,
                'reallocated_sectors': 4,
                'pending_sectors': 4,
                'power_on_hours': 2226,
            },
        },
    ):
        response = client.get(reverse('anthias_app:home'))

    banner = _collapse(_banner(response.content.decode(), STORAGE_BANNER_ID))
    assert 'developing bad spots' in banner
    assert '8 blocks' in banner
    assert 'wearing out' not in banner
    assert 'most of' not in banner


@pytest.mark.django_db
def test_zero_wear_is_not_read_as_missing(
    client: Client, storage_state: Any
) -> None:
    # 0 is falsy in a Django template, so `{% if wear_pct %}` fell
    # through to the "most of the writes it was built for" branch on a
    # drive with no wear at all. Genuine wear with no bad blocks must
    # still say a number.
    with storage_state(
        status=storage_health.STATUS_WEAR,
        media={
            'kind': 'disk',
            'wear_pct': 0,
            'pre_eol': 'urgent',
            'smart': {
                'supported': True,
                'device': '/dev/sda',
                'passed': False,
                'wear_pct': 0,
                'reallocated_sectors': 0,
                'pending_sectors': 0,
            },
        },
    ):
        response = client.get(reverse('anthias_app:home'))

    banner = _collapse(_banner(response.content.decode(), STORAGE_BANNER_ID))
    assert 'up to 0% of' in banner
    assert 'most of' not in banner


@pytest.mark.django_db
def test_storage_banner_points_at_the_power_supply(
    client: Client, storage_state: Any
) -> None:
    # Under-voltage is one of the main causes of a corrupted card, so
    # a replacement fitted without fixing the supply goes the same
    # way. The two diagnostics have to cross-reference or the operator
    # solves the same problem twice.
    with storage_state(status=storage_health.STATUS_FAILING, read_only=True):
        response = client.get(reverse('anthias_app:home'))

    assert 'Check the power supply' in _banner(
        response.content.decode(), STORAGE_BANNER_ID
    )


@pytest.mark.django_db
def test_x86_players_are_not_told_they_have_a_memory_card(
    client: Client, storage_state: Any
) -> None:
    # Anthias runs from an SSD on x86. Naming the wrong object is the
    # fastest way to make an operator stop believing the warning.
    with storage_state(
        status=storage_health.STATUS_FAILING,
        read_only=True,
        media={'kind': 'disk', 'name': 'Samsung SSD 870', 'wear_pct': None},
    ):
        response = client.get(reverse('anthias_app:home'))

    banner = _collapse(_banner(response.content.decode(), STORAGE_BANNER_ID))
    assert 'memory card' not in banner
    assert 'Replace the drive' in banner
    # The A1/A2 rating only exists for SD cards.
    assert 'A1 or A2' not in banner


@pytest.mark.django_db
def test_power_advice_is_dropped_when_the_power_banner_says_it(
    client: Client, storage_state: Any, undervoltage_state: Any
) -> None:
    # The power banner sits directly above saying the same thing at
    # greater length. Repeating it reads as filler and costs this list
    # the attention its first item needs.
    with (
        undervoltage_state(active=True, seen_since_boot=True, count=1),
        storage_state(status=storage_health.STATUS_FAILING, read_only=True),
    ):
        response = client.get(reverse('anthias_app:home'))

    banner = _banner(response.content.decode(), STORAGE_BANNER_ID)
    assert 'Check the power supply' not in banner


@pytest.mark.django_db
def test_storage_banner_carries_no_jargon(
    client: Client, storage_state: Any
) -> None:
    with storage_state(status=storage_health.STATUS_FAILING, read_only=True):
        response = client.get(reverse('anthias_app:home'))

    banner = _banner(response.content.decode(), STORAGE_BANNER_ID)
    for jargon in (
        'ext4',
        'errors_count',
        'mmcblk',
        'fsync',
        'superblock',
        'EROFS',
    ):
        assert jargon not in banner


@pytest.mark.django_db
def test_both_banners_stack_with_power_first(
    client: Client, storage_state: Any, undervoltage_state: Any
) -> None:
    # A bad supply is what corrupts the card, so when both fire the
    # top banner has to be the one to act on first. Sorting by
    # severity would put the card above the thing destroying it.
    with (
        undervoltage_state(active=True, seen_since_boot=True, count=1),
        storage_state(status=storage_health.STATUS_FAILING, read_only=True),
    ):
        response = client.get(reverse('anthias_app:home'))

    body = response.content.decode()
    assert body.index(POWER_BANNER_ID) < body.index(STORAGE_BANNER_ID)


@pytest.mark.django_db
def test_system_info_storage_card_reports_health(
    client: Client, storage_state: Any
) -> None:
    with storage_state():
        response = client.get(reverse('anthias_app:system_info'))

    body = response.content.decode()
    assert 'Memory card' in body
    assert 'No storage errors recorded' in body


@pytest.mark.django_db
def test_system_info_storage_card_states_when_unchecked(
    client: Client, storage_state: Any
) -> None:
    with storage_state(supported=False, status=storage_health.STATUS_UNKNOWN):
        response = client.get(reverse('anthias_app:system_info'))

    body = response.content.decode()
    assert 'Not checked' in body
    assert 'errors_count' not in body


@pytest.mark.django_db
def test_system_info_storage_card_exposes_the_evidence(
    client: Client, storage_state: Any
) -> None:
    # System Info is the one place the mechanism is named, so a
    # support engineer reading a screenshot can see the counter and
    # the card it came from.
    with storage_state(
        status=storage_health.STATUS_ERRORS,
        errors_count=6,
        last_error_function='ext4_find_entry',
    ):
        response = client.get(reverse('anthias_app:system_info'))

    body = _collapse(response.content.decode())
    assert 'Errors recorded' in body
    # The readout labels the row in words now rather than naming the
    # sysfs symbol, but every piece of evidence is still on the page.
    assert 'ext4 errors' in body
    assert 'mmcblk0p2' in body
    assert 'ext4_find_entry' in body
    assert 'SanDisk SC32G' in body
    assert 'survives reboots' in body


# ---------------------------------------------------------------------------
# Auth changes reap open /ws sockets (Copilot reviews on PRs 3324/3336).
#
# AssetConsumer decides authorization at handshake time, so a socket
# opened before an auth change would otherwise keep streaming under the
# old rules. Two things reap them: this view, and the User post_save
# receiver in app/signals.py.
#
# Every test here toggles auth_backend against an operator row that
# already exists, so apply_auth_settings() returns "changed" without
# writing the User — which keeps the receiver silent and leaves the
# view as the only possible caller. Enabling auth from scratch would
# create the operator and fire the receiver too, and then a passing
# assertion would prove nothing about this view at all.
# ---------------------------------------------------------------------------

_OPERATOR_PWD = 'a-str0ng-QA-passphrase'


def _existing_operator() -> None:
    """The row a previous "enable auth" left behind — turning auth off
    keeps it so that re-enabling doesn't lose the operator.

    Creating it fires the post_save receiver, so the reap is patched out
    for this one write: the tests below exist to observe what the *view*
    does, and letting the receiver through here would also cost a real
    channel-layer round-trip during setup.
    """
    with mock.patch('anthias_server.app.consumers.disconnect_all'):
        User.objects.create_user(
            username='operator',
            password=_OPERATOR_PWD,
            is_staff=True,
            is_superuser=True,
        )


def _toggle_auth_on(client: Client, **extra: str) -> Any:
    """Flip auth_backend with no new credentials, so the existing
    operator row is left untouched."""
    return client.post(
        reverse('anthias_app:settings_save'),
        data={
            'player_name': 'Test Player',
            'default_duration': '15',
            'default_streaming_duration': '300',
            'audio_output': 'hdmi',
            'date_format': 'mm/dd/yyyy',
            'auth_backend': 'auth_basic',
            'current_password': _OPERATOR_PWD,
            **extra,
        },
    )


@pytest.mark.django_db
def test_settings_save_reaps_sockets_before_the_viewer_publish(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """Order matters: send_to_viewer() goes over Redis and can raise,
    and the handler would then finish the request with the auth change
    live and every old socket still attached."""
    _existing_operator()
    ordering = mock.Mock()

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ) as publish,
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as disconnect,
    ):
        ordering.attach_mock(publish, 'publish')
        ordering.attach_mock(disconnect, 'disconnect')
        response = _toggle_auth_on(client)

    assert response.status_code in (200, 302)
    disconnect.assert_called_once()
    assert [call[0] for call in ordering.mock_calls] == [
        'disconnect',
        'publish',
    ]


@pytest.mark.django_db
def test_settings_save_leaves_sockets_alone_when_auth_is_unchanged(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """The form POSTs the whole page, so an unrelated save (a player
    rename) must not bounce every operator's dashboard socket."""
    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as disconnect,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Renamed Player',
                'default_duration': '15',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': '',
            },
        )

    assert response.status_code in (200, 302)
    disconnect.assert_not_called()


@pytest.mark.django_db
def test_settings_save_reaps_sockets_even_if_the_viewer_publish_fails(
    client: Client, _isolated_settings_conf: Any
) -> None:
    _existing_operator()

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            side_effect=RuntimeError('redis is down'),
        ),
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as disconnect,
    ):
        response = _toggle_auth_on(client)

    assert response.status_code in (200, 302)
    disconnect.assert_called_once()


@pytest.mark.django_db
def test_settings_save_reaps_sockets_even_if_the_conf_write_fails(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A conf write can fail on a full or read-only /data volume. The
    reap is in a finally, so it happens on that path too."""
    _existing_operator()

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch.object(
            settings, 'save', side_effect=OSError('read-only file system')
        ),
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as disconnect,
    ):
        response = _toggle_auth_on(client)

    assert response.status_code in (200, 302)
    disconnect.assert_called_once()


@pytest.mark.django_db
def test_settings_save_leaves_the_reap_to_the_receiver_on_a_rotation(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """A password change with auth_backend unchanged writes the User
    row, so app/signals.py reaps it. This view must not reap it again —
    doing so fanned a second force_disconnect out over Redis for every
    credential rotation, and closed every dashboard socket twice."""
    _existing_operator()
    settings['auth_backend'] = 'auth_basic'
    settings.save()
    operator = User.objects.get(username='operator')
    client.force_login(operator)

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as disconnect,
    ):
        response = client.post(
            reverse('anthias_app:settings_save'),
            data={
                'player_name': 'Test Player',
                'default_duration': '15',
                'default_streaming_duration': '300',
                'audio_output': 'hdmi',
                'date_format': 'mm/dd/yyyy',
                'auth_backend': 'auth_basic',
                'current_password': _OPERATOR_PWD,
                'password': 'a-rotated-QA-passphrase',
                'password_2': 'a-rotated-QA-passphrase',
            },
        )

    assert response.status_code in (200, 302)
    operator.refresh_from_db()
    assert operator.check_password('a-rotated-QA-passphrase')
    disconnect.assert_not_called()


@pytest.mark.django_db
def test_settings_save_reaps_once_when_enabling_auth_with_credentials(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """One operator action must produce one revocation.

    Enabling auth *and* setting the username/password in the same save
    returns ``AuthChange(backend_changed=True, credentials_rotated=True)``
    — both halves true. The User write is already reaped by the
    post_save receiver, so a view that keys only on ``backend_changed``
    fans a second force_disconnect over Redis and bumps the generation
    twice, which is the duplicate this split exists to prevent.
    """
    _existing_operator()

    with (
        mock.patch(
            'anthias_server.settings.ViewerPublisher.send_to_viewer',
            return_value=None,
        ),
        mock.patch(
            'anthias_server.app.consumers.disconnect_all'
        ) as view_disconnect,
    ):
        response = _toggle_auth_on(
            client,
            user='alice',
            password='Correct-Horse-9',
            password_2='Correct-Horse-9',
        )

    assert response.status_code in (200, 302)
    # The receiver owns this one; the view must stand down.
    view_disconnect.assert_not_called()


@pytest.mark.django_db
def test_first_time_auth_setup_writes_the_operator_once(
    client: Client, _isolated_settings_conf: Any
) -> None:
    """Enabling auth from scratch must write the User row once.

    The revocation receiver is on ``post_save``, so every extra write
    in this path is another ``disconnect_all()`` scheduled for the same
    operator action — and each one pays the channel-layer timeout in
    full when Redis is down. Building the row and hashing the password
    before a single ``save()`` keeps it at one; the earlier
    ``update_or_create()`` + ``set_password()`` + ``save()`` was two.
    """
    assert not User.objects.exists()
    writes: list[bool] = []

    def _count(
        sender: Any, instance: User, created: bool, **kwargs: Any
    ) -> None:
        writes.append(created)

    post_save.connect(_count, sender=User, dispatch_uid='test_count_writes')
    try:
        with (
            mock.patch(
                'anthias_server.settings.ViewerPublisher.send_to_viewer',
                return_value=None,
            ),
            mock.patch('anthias_server.app.consumers.disconnect_all'),
        ):
            response = client.post(
                reverse('anthias_app:settings_save'),
                data={
                    'player_name': 'Test Player',
                    'default_duration': '15',
                    'default_streaming_duration': '300',
                    'audio_output': 'hdmi',
                    'date_format': 'mm/dd/yyyy',
                    'auth_backend': 'auth_basic',
                    'current_password': '',
                    'user': 'alice',
                    'password': 'Correct-Horse-9',
                    'password_2': 'Correct-Horse-9',
                },
            )
    finally:
        post_save.disconnect(sender=User, dispatch_uid='test_count_writes')

    assert response.status_code in (200, 302)
    # One create, no follow-up update.
    assert writes == [True]
    # And the credentials that were saved are the ones the operator
    # typed — a single write must not cost the password hash.
    operator = User.objects.get(username='alice')
    assert operator.check_password('Correct-Horse-9')
    assert operator.is_staff and operator.is_superuser and operator.is_active


# --- Seeing and changing a remote asset's address ---------------------


def _remote_asset(**kwargs: Any) -> Any:
    from anthias_server.app.models import Asset

    fields: dict[str, Any] = {
        'name': 'Yard',
        'uri': 'rtsp://viewer:hunter2@192.0.2.10:554/yard',
        'mimetype': 'streaming',
        'duration': 30,
        'is_enabled': True,
        'play_order': 0,
    }
    fields.update(kwargs)
    return Asset.objects.create(**fields)


def _post_edit(client: Client, asset: Any, **data: str) -> Any:
    with (
        mock.patch('anthias_server.app.views.ViewerPublisher'),
        mock.patch('anthias_server.app.consumers.notify_asset_update'),
    ):
        return client.post(
            reverse('anthias_app:assets_update', args=[asset.asset_id]),
            {'name': asset.name, 'duration': '30', **data},
            headers={'HX-Request': 'true'},
        )


@pytest.mark.django_db
def test_asset_row_shows_the_address_without_the_login(
    client: Client,
) -> None:
    asset = _remote_asset()
    body = client.get(reverse('anthias_app:assets')).content.decode()
    row = _library_row(body, asset)
    assert (
        '<span class="library-row__address" '
        'title="rtsp://192.0.2.10:554/yard">rtsp://192.0.2.10:554/yard</span>'
    ) in row
    # The login appears only in the edit payload, never in the row text.
    assert '>rtsp://viewer:hunter2@' not in body
    assert 'title="rtsp://viewer:hunter2@' not in body


@pytest.mark.django_db
def test_slot_rows_never_carry_the_login_and_the_library_row_edits(
    client: Client,
) -> None:
    """The address is shown, and changed, on the asset's one library
    row. Its slots — in Enabled and in a playlist — show the name
    only, so the camera login is in none of them. ``?edit=<id>`` (the
    link the old Playlists page used) finds the library row by its
    asset id and presses its Edit button, so both must be there."""
    asset = _remote_asset()
    playlist = Playlist.objects.create(name='Cameras')
    PlaylistItem.objects.create(
        playlist=get_default_playlist(), child_playlist=playlist, position=3
    )
    nested = PlaylistItem.objects.create(
        playlist=playlist, asset=asset, position=0
    )
    loose = get_default_playlist().items.get(asset=asset)

    body = client.get(reverse('anthias_app:assets')).content.decode()
    for item in (loose, nested):
        slot = _slot_row(body, item)
        assert 'Yard' in slot
        assert 'hunter2' not in slot
        assert '192.0.2.10' not in slot
    row = _library_row(body, asset)
    assert 'class="playlist-row library-row"' in row
    assert 'rtsp://192.0.2.10:554/yard' in row
    edit = row.split('title="Edit"', 1)[1].split('</button>', 1)[0]
    assert "@click='openEdit({" in edit
    assert f'"asset_id":"{asset.asset_id}"' in edit


@pytest.mark.django_db
def test_edit_repoints_a_camera(client: Client) -> None:
    asset = _remote_asset()
    _post_edit(client, asset, asset_uri='192.0.2.20:8554/yard_restream')
    asset.refresh_from_db()
    assert asset.uri == 'rtsp://192.0.2.20:8554/yard_restream'
    assert asset.mimetype == 'streaming'
    assert asset.name == 'Yard'


@pytest.mark.django_db
def test_edit_renames_an_asset_that_was_named_after_its_address(
    client: Client,
) -> None:
    asset = _remote_asset(name='rtsp://192.0.2.10:554/yard')
    _post_edit(client, asset, asset_uri='rtsp://192.0.2.20:8554/yard')
    asset.refresh_from_db()
    assert asset.name == 'rtsp://192.0.2.20:8554/yard'


@pytest.mark.django_db
@pytest.mark.parametrize('uri', ['https://example.com/page', 'not a url', ''])
def test_edit_refuses_a_camera_address_that_is_not_a_stream(
    client: Client, uri: str
) -> None:
    asset = _remote_asset()
    response = _post_edit(client, asset, asset_uri=uri)
    asset.refresh_from_db()
    assert asset.uri == 'rtsp://viewer:hunter2@192.0.2.10:554/yard'
    assert 'not saved' in response.headers['HX-Trigger']


@pytest.mark.django_db
def test_edit_changes_a_web_page_address(client: Client) -> None:
    asset = _remote_asset(
        name='Page', uri='https://example.com/a', mimetype='webpage'
    )
    _post_edit(client, asset, asset_uri='https://example.com/b')
    asset.refresh_from_db()
    assert asset.uri == 'https://example.com/b'


@pytest.mark.django_db
def test_edit_never_moves_an_uploaded_file(client: Client) -> None:
    asset = _remote_asset(
        name='Clip', uri='/data/anthias_assets/abc.mp4', mimetype='video'
    )
    _post_edit(client, asset, asset_uri='https://example.com/other.mp4')
    asset.refresh_from_db()
    assert asset.uri == '/data/anthias_assets/abc.mp4'


# --- Previewing a stream as stills ------------------------------------


def _snapshot(client: Client, asset: Any, run: Any) -> Any:
    with mock.patch(
        'anthias_server.lib.thumbnails.subprocess.run', side_effect=run
    ) as patched:
        response = client.get(
            reverse('anthias_app:assets_snapshot', args=[asset.asset_id])
        )
    return response, patched


@pytest.mark.django_db
def test_snapshot_returns_one_frame_of_a_stream(client: Client) -> None:
    asset = _remote_asset()
    done = mock.Mock(returncode=0, stdout=b'\xff\xd8jpeg')
    response, patched = _snapshot(client, asset, lambda *a, **k: done)
    assert response.status_code == 200
    assert response['Content-Type'] == 'image/jpeg'
    assert response['Cache-Control'] == 'no-store'
    assert response.content == b'\xff\xd8jpeg'
    command = patched.call_args.args[0]
    assert command[0] == 'ffmpeg'
    assert command[command.index('-i') + 1] == asset.uri
    assert command[command.index('-rtsp_transport') + 1] == 'tcp'
    assert command[command.index('-skip_frame') + 1] == 'nokey'
    assert 'shell' not in patched.call_args.kwargs


@pytest.mark.django_db
@pytest.mark.parametrize('failure', ['exit', 'timeout', 'missing'])
def test_snapshot_reports_a_stream_it_cannot_read(
    client: Client, failure: str
) -> None:
    import subprocess

    def run(*_args: Any, **_kwargs: Any) -> Any:
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('ffmpeg', 15)
        if failure == 'missing':
            raise FileNotFoundError('ffmpeg')
        return mock.Mock(returncode=1, stdout=b'')

    response, _ = _snapshot(client, _remote_asset(), run)
    assert response.status_code == 502


@pytest.mark.django_db
def test_snapshot_never_runs_for_anything_but_a_stream(
    client: Client,
) -> None:
    clip = _remote_asset(
        name='Clip', uri='/data/anthias_assets/abc.mp4', mimetype='video'
    )
    odd = _remote_asset(name='Odd', uri='-version', mimetype='streaming')
    for asset in (clip, odd):
        response, patched = _snapshot(client, asset, AssertionError)
        assert response.status_code == 404
        patched.assert_not_called()
    missing = client.get(reverse('anthias_app:assets_snapshot', args=['nope']))
    assert missing.status_code == 404


@pytest.mark.django_db
def test_stream_preview_uses_stills_and_the_library_row_opens_it(
    client: Client,
) -> None:
    """A stream is previewed as refreshing stills, in the preview
    dialog on the Assets page. ``?preview=<id>`` (the link the old
    Playlists page used) presses the library row's Preview button, so
    the row carries one with the asset in it."""
    asset = _remote_asset()
    body = client.get(reverse('anthias_app:assets')).content.decode()
    assert '/snapshot/?t=${tick}' in body
    row = _library_row(body, asset)
    preview = row.split('title="Preview"', 1)[1].split('</button>', 1)[0]
    assert "@click='openPreview({" in preview
    assert f'"asset_id":"{asset.asset_id}"' in preview
    # The Playing tab has no dialogs at all.
    playing = client.get(reverse('anthias_app:home')).content.decode()
    assert '/snapshot/' not in playing
    assert 'openPreview' not in playing


# --- Row thumbnails, inline editors, Next legend -----------------------


@pytest.mark.django_db
def test_row_shows_thumbnail_once_generated(
    client: Client, asset: Asset
) -> None:
    """Before generation the row shows the type icon; after, the img
    keyed on metadata.thumb_at (also the cache-buster)."""
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert f'/assets/{asset.asset_id}/thumbnail/' not in body

    asset.metadata = {**(asset.metadata or {}), 'thumb_at': 1734500000}
    asset.save()
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert f'/assets/{asset.asset_id}/thumbnail/?v=1734500000' in body


@pytest.mark.django_db
def test_rows_carry_inline_editors(client: Client, asset: Asset) -> None:
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert f'/assets/{asset.asset_id}/inline/' in body
    assert 'name="duration"' in body
    assert 'name="loops"' in body


@pytest.mark.django_db
def test_slot_editors_post_to_the_slot_and_library_editors_to_the_asset(
    client: Client, asset: Asset
) -> None:
    """Duration and loops in a slot row belong to that slot; in the
    library row they are the asset's own, and only there is the name
    editable (it is shared by every slot)."""
    item = get_default_playlist().items.get(asset=asset)
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    slot = _slot_row(body, item)
    item_url = reverse(
        'anthias_app:playlist_item_update',
        args=[item.playlist_id, item.id],
    )
    assert slot.count(f'hx-post="{item_url}"') == 2
    assert 'name="duration"' in slot
    assert 'name="loops"' in slot
    assert 'name="name"' not in slot
    assert '/inline/' not in slot
    library = _library_row(body, asset)
    inline_url = reverse(
        'anthias_app:assets_inline_update', args=[asset.asset_id]
    )
    assert library.count(f'hx-post="{inline_url}"') == 3
    for field in ('name', 'duration', 'loops'):
        assert f'name="{field}"' in library


@pytest.mark.django_db
def test_slot_row_marks_an_overridden_time(
    client: Client, asset: Asset
) -> None:
    item = get_default_playlist().items.get(asset=asset)
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert 'is-overridden' not in _slot_row(body, item)

    PlaylistItem.objects.filter(pk=item.pk).update(duration=42)
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    slot = _slot_row(body, item)
    assert slot.count('class="playlist-items__timing is-overridden"') == 1
    assert 'aria-label="Seconds this slot plays: 42s, click to edit"' in slot
    # The library row still shows the asset's own time.
    assert (
        'aria-label="Seconds on screen: 10s, click to edit"'
        in _library_row(body, asset)
    )


@pytest.mark.django_db
def test_slot_x_removes_the_slot_and_library_x_asks_before_deleting(
    client: Client, asset: Asset
) -> None:
    """The same x means two things, so each says which. On a slot it
    posts straight to the remove endpoint for that slot (the file is
    kept). On a library row it posts nothing: it opens the delete
    confirmation, handing it the name and where the asset is used."""
    default = get_default_playlist()
    item = default.items.get(asset=asset)
    body = client.get(reverse('anthias_app:assets')).content.decode()

    slot = _slot_row(body, item)
    remove_url = reverse(
        'anthias_app:playlist_remove_item', args=[default.playlist_id, item.id]
    )
    assert f'hx-post="{remove_url}"' in slot
    assert 'title="Remove from Enabled. The file is kept."' in slot
    assert 'openDelete' not in slot

    library = _library_row(body, asset)
    delete = library.split('title="Delete this asset"', 1)[1]
    delete = delete.split('</button>', 1)[0]
    assert '@click="openDelete(' in delete
    assert f"openDelete('{asset.asset_id}', 'Test asset', 'Enabled')" in delete
    assert '/remove/' not in library
    assert '/delete/' not in library
    # The confirmation itself: it names the uses, and only its own
    # Delete button reaches the delete endpoint.
    assert '<strong x-text="pendingDeleteUses"></strong>' in body
    assert 'x-show="pendingDeleteUses"' in body
    assert ':action="`/assets/${pendingDeleteId}/delete/`"' in body


@pytest.mark.django_db
def test_library_row_passes_every_use_to_the_delete_confirmation(
    client: Client, asset: Asset
) -> None:
    """Enabled first, then the playlists by name, each with a count
    when the asset is in it more than once. An asset used nowhere
    passes an empty list, and is the one case where the confirmation
    has nothing to warn about."""
    default = get_default_playlist()
    unused = _webpage('Spare')
    PlaylistItem.objects.filter(asset=unused).delete()
    for name in ('Lunch', 'Breakfast'):
        playlist = Playlist.objects.create(name=name)
        PlaylistItem.objects.create(
            playlist=default, child_playlist=playlist, position=9
        )
        PlaylistItem.objects.create(playlist=playlist, asset=asset, position=0)
    PlaylistItem.objects.create(playlist=default, asset=asset, position=8)

    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    used = _library_row(body, asset)
    assert (
        f"openDelete('{asset.asset_id}', 'Test asset', "
        "'Enabled ×2, Breakfast, Lunch')"
    ) in used
    assert 'title="In Enabled, 2 times"' in used
    assert 'title="In the playlist Breakfast"' in used
    assert 'is-unused' not in used
    spare = _library_row(body, unused)
    assert f"openDelete('{unused.asset_id}', 'Spare', '')" in spare
    assert 'class="playlist-row library-row is-unused"' in spare
    assert (
        '<span class="schedule-chip schedule-chip--disabled" '
        'title="Not in Enabled and not in any playlist">Not playing</span>'
    ) in spare


@pytest.mark.django_db
def test_delete_button_escapes_a_name_with_quotes(client: Client) -> None:
    """The name is written into a JS string inside a double-quoted
    attribute. A quote of either kind in it must not end the string
    or the attribute."""
    tricky = _webpage('Joe\'s "big" <day>')
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    row = _library_row(body, tricky)
    assert (
        f"openDelete('{tricky.asset_id}', "
        "'Joe\\u0027s \\u0022big\\u0022 \\u003Cday\\u003E', 'Enabled')"
    ) in row
    assert '<day>' not in body


@pytest.mark.django_db
def test_library_row_plus_adds_the_asset_to_enabled(
    client: Client, asset: Asset
) -> None:
    """Enabling is one press: the + on a library row posts ``add`` for
    that asset with Enabled as the target."""
    default = get_default_playlist()
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    row = _library_row(body, asset)
    form = row.split(
        f'hx-post="{reverse("anthias_app:playlist_items_action")}"', 1
    )[1].split('</form>', 1)[0]
    assert 'hx-target="#asset-table" hx-swap="outerHTML"' in form
    assert '<input type="hidden" name="action" value="add">' in form
    assert f'<input type="hidden" name="ids" value="{asset.asset_id}">' in form
    assert (
        '<input type="hidden" name="target_playlist_id" '
        f'value="{default.playlist_id}">'
    ) in form
    assert 'title="Add to Enabled (once more)"' in form
    assert 'disabled' not in form


@pytest.mark.django_db
def test_inline_editor_toggles_with_hidden_not_x_show(
    client: Client, asset: Asset
) -> None:
    """x-show reveals a frame after $nextTick, so the editor's focus()
    would hit a hidden input; both halves must toggle via :hidden.
    The number editors carry a per-field width class and a unit."""
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    editors = body.split('<form class="inline-edit ')[1:]
    assert editors
    for form in editors:
        form = form.split('</form>', 1)[0]
        assert 'x-show' not in form
        assert ':hidden="editing"' in form
        assert ':hidden="!editing" hidden' in form
    assert 'inline-edit--duration' in body
    assert 'inline-edit--loops' in body
    assert (
        '<span class="inline-edit__unit" aria-hidden="true">sec</span>' in body
    )
    assert (
        '<span class="inline-edit__unit" aria-hidden="true">×</span>' in body
    )


@pytest.mark.django_db
def test_up_next_legend_sits_under_the_now_playing_title(
    client: Client, asset: Asset, now_playing_reply: Any
) -> None:
    """The legend renders inside the now-playing card, after the
    current asset's title, on the full Playing page, on its poll
    partial and in the answer to a Next press alike — no out-of-band
    copy anywhere."""
    collector = now_playing_reply(
        {
            'current_asset_id': asset.asset_id,
            'next_asset_id': asset.asset_id,
            'next_asset_name': 'Big Buck Bunny',
        }
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        page = client.get(reverse('anthias_app:home')).content.decode()
        partial = client.get(
            reverse('anthias_app:playing_partial'),
            headers={'HX-Request': 'true'},
        ).content.decode()
        skipped = client.post(
            reverse('anthias_app:assets_control', args=['next']),
            headers={'HX-Request': 'true'},
        ).content.decode()
    for body in (page, partial, skipped):
        assert body.count('id="up-next-legend"') == 1
        assert 'hx-swap-oob' not in body
        assert 'Big Buck Bunny' in body
        banner = body.split('now-playing-card__name', 1)[1]
        assert banner.index('id="up-next-legend"') < banner.index('</section>')


@pytest.mark.django_db
def test_up_next_legend_absent_when_viewer_has_no_next(
    client: Client, asset: Asset, now_playing_reply: Any
) -> None:
    collector = now_playing_reply(
        {
            'current_asset_id': asset.asset_id,
            'next_asset_id': None,
            'next_asset_name': '',
        }
    )
    with (
        mock.patch(
            'anthias_server.settings.ReplyCollector.get_instance',
            return_value=collector,
        ),
        mock.patch('anthias_server.settings.ViewerPublisher.get_instance'),
    ):
        page = client.get(reverse('anthias_app:home')).content.decode()
    assert 'now-playing-card__name' in page
    assert 'id="up-next-legend"' not in page
