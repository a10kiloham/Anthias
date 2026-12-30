"""Tests for the playlist side of the Assets tab — the Enabled list,
the playlist cards and the library — and the htmx write endpoints
behind it (thin wrappers over the same model operations as the v2
API — these pin the form-side behaviour and the partial contract)."""

import json
import re
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from anthias_server.app.helpers import remove_playlist_items
from anthias_server.app.models import (
    Asset,
    Playlist,
    PlaylistItem,
    append_playlist_to_default,
    get_default_playlist,
)
from anthias_server.app.page_context import assets as assets_context
from anthias_server.app.page_context import playing as playing_context
from anthias_server.app.playlist_eval import evaluate_playlist


@pytest.fixture
def client() -> Client:
    return Client()


def _hx(client: Client, url: str, data: dict[str, Any]) -> Any:
    return client.post(url, data, headers={'HX-Request': 'true'})


def _toast(response: Any) -> dict[str, str]:
    toast: dict[str, str] = json.loads(response.headers['HX-Trigger'])['toast']
    return toast


def _make_asset(asset_id: str, **overrides: Any) -> Asset:
    now = timezone.now()
    fields: dict[str, Any] = {
        'asset_id': asset_id,
        'name': asset_id,
        'uri': f'https://example.com/{asset_id}.png',
        'mimetype': 'image',
        'duration': 5,
        'is_enabled': True,
        'start_date': now - timedelta(days=1),
        'end_date': now + timedelta(days=30),
    }
    fields.update(overrides)
    return Asset.objects.create(**fields)


def _top_level(name: str, **fields: Any) -> Playlist:
    """A playlist where the Assets tab keeps its top-level ones: a
    child of the Default playlist, at its end."""
    playlist = Playlist.objects.create(name=name, **fields)
    append_playlist_to_default(playlist)
    return playlist


def _section(body: str, section_id: str) -> str:
    start = body.index(f'<section id="{section_id}"')
    return body[start : body.index('</section>', start)]


def _card(body: str, playlist: Playlist) -> str:
    """The markup of a top-level playlist's card under Playlists,
    with everything inside it."""
    start = body.index(f'id="playlist-{playlist.playlist_id}"')
    ends = [
        body.find(marker, start)
        for marker in ('playlist-row--card"', '<section id="library-section"')
    ]
    return body[start : min(end for end in ends if end != -1)]


def _row(body: str, marker: str) -> str:
    """The markup of the one slot or library row carrying ``marker``."""
    at = body.index(marker)
    return body[body.rindex('<li ', 0, at) : body.index('</li>', at)]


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


def _enabled_playlists() -> list[str]:
    """Names of the playlists that are rows of Enabled, in order."""
    return [
        entry['child']['playlist'].name
        for entry in assets_context()['enabled_entries']
        if entry['child'] is not None
    ]


def _cards() -> list[str]:
    return [
        node['playlist'].name for node in assets_context()['playlist_cards']
    ]


def _library() -> list[str]:
    return [row['asset'].asset_id for row in assets_context()['library']]


@pytest.mark.django_db
def test_playlists_address_redirects_to_the_assets_tab(client: Client) -> None:
    """The Playlists page is gone: playlists are a section of the
    Assets tab. The old address is kept so a bookmark lands on that
    section, and the old poll address answers with the board for a
    tab still open on the old page."""
    response = client.get(reverse('anthias_app:playlists'))
    assert response.status_code == 302
    assert response['Location'] == reverse('anthias_app:assets') + '#playlists'

    page = client.get(reverse('anthias_app:assets')).content.decode()
    assert '<section id="playlists"' in page

    partial = client.get(reverse('anthias_app:playlists_tree'))
    assert partial.status_code == 200
    assert 'id="asset-table"' in partial.content.decode()


@pytest.mark.django_db
def test_the_default_playlist_is_shown_as_enabled(client: Client) -> None:
    """The root playlist is the Enabled list. Its stored name never
    reaches the board: not as a heading, not as a card, and not as a
    place to move things to."""
    _make_asset('a')
    default = get_default_playlist()
    assert default.name == 'Default'

    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert 'Default' not in body
    assert 'aria-hidden="true"></i>Enabled</h2>' in _section(
        body, 'enabled-section'
    )
    assert f'data-playlist-id="{default.playlist_id}" data-list="enabled"' in (
        body
    )
    assert f'id="playlist-{default.playlist_id}"' not in body
    assert _cards() == []
    assert assets_context()['playlist_options'][0] == {
        'playlist_id': default.playlist_id,
        'label': 'Enabled',
        'depth': 0,
    }


@pytest.mark.django_db
def test_create_and_delete_playlist(client: Client) -> None:
    response = _hx(
        client,
        reverse('anthias_app:playlists_create'),
        {'name': 'Lobby loop'},
    )
    assert response.status_code == 200
    playlist = Playlist.objects.get(name='Lobby loop')

    response = _hx(
        client,
        reverse('anthias_app:playlists_delete', args=[playlist.playlist_id]),
        {},
    )
    assert response.status_code == 200
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Playlist deleted',
    }
    assert not Playlist.objects.filter(name='Lobby loop').exists()


@pytest.mark.django_db
def test_playlist_writes_without_htmx_go_back_to_the_assets_tab(
    client: Client,
) -> None:
    response = client.post(
        reverse('anthias_app:playlists_create'), {'name': 'Lobby loop'}
    )
    assert response.status_code == 302
    assert response['Location'] == reverse('anthias_app:assets')
    assert Playlist.objects.filter(name='Lobby loop').exists()


@pytest.mark.django_db
def test_delete_default_playlist_is_refused(client: Client) -> None:
    default = get_default_playlist()
    _hx(
        client,
        reverse('anthias_app:playlists_delete', args=[default.playlist_id]),
        {},
    )
    assert Playlist.objects.filter(is_default=True).exists()


@pytest.mark.django_db
def test_toggle_enable_and_repeat(client: Client) -> None:
    playlist = Playlist.objects.create(name='p')
    _hx(
        client,
        reverse('anthias_app:playlists_toggle', args=[playlist.playlist_id]),
        {},
    )
    playlist.refresh_from_db()
    assert playlist.is_enabled is False

    _hx(
        client,
        reverse(
            'anthias_app:playlists_toggle_repeat',
            args=[playlist.playlist_id],
        ),
        {},
    )
    playlist.refresh_from_db()
    assert playlist.repeat is False


@pytest.mark.django_db
def test_toggle_puts_a_playlist_in_and_out_of_enabled(client: Client) -> None:
    """The card's switch is the whole of "play this playlist": on, it
    is a row of Enabled where it already sat in the Default playlist;
    off, it leaves Enabled and keeps its card. The toast says which."""
    _make_asset('a')
    _hx(client, reverse('anthias_app:playlists_create'), {'name': 'Lobby'})
    playlist = Playlist.objects.get(name='Lobby')
    slot = playlist.parent_item.id
    url = reverse('anthias_app:playlists_toggle', args=[playlist.playlist_id])
    assert (_enabled_playlists(), _cards()) == ([], ['Lobby'])

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _hx(client, url, {})
    playlist.refresh_from_db()
    assert playlist.is_enabled is True
    assert _toast(response) == {
        'kind': 'success',
        'message': '“Lobby” added to Enabled',
    }
    send.assert_called_once_with('reload')
    assert (_enabled_playlists(), _cards()) == (['Lobby'], ['Lobby'])

    response = _hx(client, url, {})
    playlist.refresh_from_db()
    assert playlist.is_enabled is False
    assert _toast(response) == {
        'kind': 'success',
        'message': '“Lobby” taken out of Enabled',
    }
    assert (_enabled_playlists(), _cards()) == ([], ['Lobby'])
    # Switching does not move it: the same slot of the Default
    # playlist holds it throughout.
    assert playlist.parent_item.id == slot


@pytest.mark.django_db
def test_add_asset_and_move_and_remove(client: Client) -> None:
    a, b = _make_asset('a'), _make_asset('b')
    playlist = Playlist.objects.create(name='p')
    for asset in (a, b):
        _hx(
            client,
            reverse(
                'anthias_app:playlist_add_asset',
                args=[playlist.playlist_id],
            ),
            {'asset_id': asset.asset_id},
        )
    items = list(playlist.items.order_by('position', 'id'))
    assert [item.asset_id for item in items] == ['a', 'b']

    _hx(
        client,
        reverse(
            'anthias_app:playlist_move_item',
            args=[playlist.playlist_id, items[1].id],
        ),
        {'direction': 'up'},
    )
    items = list(playlist.items.order_by('position', 'id'))
    assert [item.asset_id for item in items] == ['b', 'a']

    response = _hx(
        client,
        reverse(
            'anthias_app:playlist_remove_item',
            args=[playlist.playlist_id, items[0].id],
        ),
        {},
    )
    assert list(playlist.items.values_list('asset_id', flat=True)) == ['a']
    assert _toast(response) == {
        'kind': 'success',
        'message': '“b” removed from “p”. The file is kept.',
    }
    # Removing an occurrence never deletes the asset, and b is still
    # on: it keeps its slot in Enabled.
    assert Asset.objects.get(asset_id='b').is_enabled is True


@pytest.mark.django_db
def test_add_assets_multi_select(client: Client) -> None:
    """The add-content pane posts a checkbox multi-selection as
    ``asset_ids`` — all of them land, appended in selection order,
    with stale ids skipped."""
    a, b, c = _make_asset('a'), _make_asset('b'), _make_asset('c')
    playlist = Playlist.objects.create(name='p')
    _hx(
        client,
        reverse('anthias_app:playlist_add_asset', args=[playlist.playlist_id]),
        {
            'asset_ids': [
                c.asset_id,
                a.asset_id,
                'stale-id-of-deleted-asset',
                b.asset_id,
            ]
        },
    )
    items = list(playlist.items.order_by('position', 'id'))
    assert [item.asset_id for item in items] == ['c', 'a', 'b']


@pytest.mark.django_db
def test_add_assets_empty_selection_is_rejected(client: Client) -> None:
    playlist = Playlist.objects.create(name='p')
    _hx(
        client,
        reverse('anthias_app:playlist_add_asset', args=[playlist.playlist_id]),
        {},
    )
    assert playlist.items.count() == 0


@pytest.mark.django_db
def test_nest_rejects_cycle_and_double_parent(client: Client) -> None:
    outer = Playlist.objects.create(name='outer')
    inner = Playlist.objects.create(name='inner')
    other = Playlist.objects.create(name='other')

    _hx(
        client,
        reverse('anthias_app:playlist_nest', args=[outer.playlist_id]),
        {'child_playlist_id': inner.playlist_id},
    )
    assert PlaylistItem.objects.filter(
        playlist=outer, child_playlist=inner
    ).exists()

    # Cycle: inner <- outer refused.
    _hx(
        client,
        reverse('anthias_app:playlist_nest', args=[inner.playlist_id]),
        {'child_playlist_id': outer.playlist_id},
    )
    assert not PlaylistItem.objects.filter(
        playlist=inner, child_playlist=outer
    ).exists()

    # Second parent refused.
    _hx(
        client,
        reverse('anthias_app:playlist_nest', args=[other.playlist_id]),
        {'child_playlist_id': inner.playlist_id},
    )
    assert PlaylistItem.objects.filter(child_playlist=inner).count() == 1


@pytest.mark.django_db
def test_schedule_save_roundtrip(client: Client) -> None:
    playlist = Playlist.objects.create(name='p')
    response = _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'play_time_from': '09:00',
            'play_time_to': '17:00',
            'play_days': ['6', '7'],
        },
    )
    assert response.status_code == 200
    playlist.refresh_from_db()
    assert playlist.get_play_days() == [6, 7]
    assert playlist.play_time_from is not None

    # Blank times clear the window (all-day again).
    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'play_time_from': '',
            'play_time_to': '',
            'play_days': ['1', '2', '3', '4', '5', '6', '7'],
        },
    )
    playlist.refresh_from_db()
    assert playlist.play_time_from is None
    assert playlist.get_play_days() == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.django_db
def test_schedule_rejects_partial_time_window(client: Client) -> None:
    playlist = Playlist.objects.create(name='p')
    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'name': 'renamed anyway?',
            'play_time_from': '09:00',
            'play_time_to': '',
            'play_days': ['1'],
        },
    )
    playlist.refresh_from_db()
    assert playlist.play_time_from is None
    # A refused save saves nothing, the name included.
    assert playlist.name == 'p'


@pytest.mark.django_db
def test_schedule_panel_renames_the_playlist(client: Client) -> None:
    """The settings panel posts the name with the hours; the name is
    trimmed and saved in the same write."""
    playlist = _top_level('Old name')

    response = _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'name': '  New name ',
            'play_time_from': '09:00',
            'play_time_to': '17:00',
            'play_days': ['1', '2'],
        },
    )

    assert _toast(response) == {'kind': 'success', 'message': 'Playlist saved'}
    playlist.refresh_from_db()
    assert playlist.name == 'New name'
    assert playlist.get_play_days() == [1, 2]
    assert '<h3>New name</h3>' in _card(response.content.decode(), playlist)


@pytest.mark.django_db
@pytest.mark.parametrize('posted', [{}, {'name': ''}, {'name': '   '}])
def test_schedule_without_a_name_leaves_the_name_alone(
    client: Client, posted: dict[str, str]
) -> None:
    """An older form that posts hours only, or a name box emptied by
    mistake, must not blank the name; the hours are still saved."""
    playlist = _top_level('Keep me')

    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {'play_days': ['6', '7'], **posted},
    )

    playlist.refresh_from_db()
    assert playlist.name == 'Keep me'
    assert playlist.get_play_days() == [6, 7]


@pytest.mark.django_db
def test_schedule_never_renames_the_default_playlist(client: Client) -> None:
    default = get_default_playlist()

    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[default.playlist_id]),
        {'name': 'Mine now', 'play_days': ['1', '2', '3', '4', '5', '6', '7']},
    )

    default.refresh_from_db()
    assert default.name == 'Default'


@pytest.mark.django_db
def test_nested_playlist_renders_recursively(client: Client) -> None:
    """A top-level playlist is a card under Playlists; a playlist
    inside it is a row of that card with its own list, and the asset
    in there is a slot of that inner list. The inner playlist gets no
    card of its own."""
    asset = _make_asset('deep-asset')
    outer = _top_level('OuterList')
    inner = Playlist.objects.create(name='InnerList')
    nested = PlaylistItem.objects.create(
        playlist=outer, child_playlist=inner, position=0
    )
    leaf = PlaylistItem.objects.create(playlist=inner, asset=asset, position=0)

    response = client.get(reverse('anthias_app:assets'))
    assert response.status_code == 200
    body = response.content.decode()
    card = _card(body, outer)
    assert '<h3>OuterList</h3>' in card
    assert f'data-item-id="{nested.id}" data-kind="playlist"' in card
    inner_group = card[
        card.index(f'x-data="playlistCard(\'{inner.playlist_id}\', false)"') :
    ]
    assert '<h3>InnerList</h3>' in inner_group
    inner_list = inner_group[
        inner_group.index(
            f'data-playlist-id="{inner.playlist_id}" data-nest="none">'
        ) :
    ]
    assert (
        f'data-item-id="{leaf.id}" data-kind="asset" '
        'data-asset-id="deep-asset"'
    ) in inner_list
    assert body.count('<h3>InnerList</h3>') == 1
    assert f'id="playlist-{inner.playlist_id}"' not in body


@pytest.mark.django_db
def test_playlist_order_endpoint_reorders_items(client: Client) -> None:
    """The drag handler POSTs the tbody's item-id sequence as a comma
    CSV — same contract as ``assets_order``."""
    a, b, c = (_make_asset(i) for i in ('a', 'b', 'c'))
    playlist = Playlist.objects.create(name='p')
    items = [
        PlaylistItem.objects.create(
            playlist=playlist, asset=asset, position=index
        )
        for index, asset in enumerate((a, b, c))
    ]

    response = _hx(
        client,
        reverse('anthias_app:playlist_order', args=[playlist.playlist_id]),
        {'ids': f'{items[2].id},{items[0].id},{items[1].id}'},
    )
    assert response.status_code == 200
    ordered = list(
        playlist.items.order_by('position', 'id').values_list(
            'asset_id', flat=True
        )
    )
    assert ordered == ['c', 'a', 'b']


@pytest.mark.django_db
def test_playlist_order_endpoint_rejects_foreign_ids(
    client: Client,
) -> None:
    asset = _make_asset('a')
    mine = Playlist.objects.create(name='mine')
    other = Playlist.objects.create(name='other')
    foreign = PlaylistItem.objects.create(
        playlist=other, asset=asset, position=0
    )
    own = PlaylistItem.objects.create(playlist=mine, asset=asset, position=0)

    _hx(
        client,
        reverse('anthias_app:playlist_order', args=[mine.playlist_id]),
        {'ids': str(foreign.id)},
    )
    own.refresh_from_db()
    foreign.refresh_from_db()
    assert own.position == 0
    assert foreign.position == 0


@pytest.mark.django_db
def test_created_playlist_goes_to_the_end(client: Client) -> None:
    """Create puts the new playlist last in the Default playlist, so
    switching it on adds it to the end of Enabled the way adding an
    asset does, and names it in HX-Trigger so the page can open its
    card and scroll to it."""
    _make_asset('first')
    _make_asset('second')
    _hx(client, reverse('anthias_app:playlists_create'), {'name': 'Older'})

    response = _hx(
        client, reverse('anthias_app:playlists_create'), {'name': 'Newest'}
    )

    assert response.status_code == 200
    newest = Playlist.objects.get(name='Newest')
    older = Playlist.objects.get(name='Older')
    items = list(get_default_playlist().items.order_by('position', 'id'))
    assert items[2].child_playlist_id == older.playlist_id
    assert items[3].child_playlist_id == newest.playlist_id
    assert len(items) == 4

    triggers = json.loads(response.headers['HX-Trigger'])
    assert triggers['playlist-created'] == {'id': newest.playlist_id}
    assert triggers['toast'] == {
        'kind': 'success',
        'message': 'Playlist created. Add assets, then switch it on to '
        'play it.',
    }

    body = response.content.decode()
    assert f'id="playlist-{newest.playlist_id}"' in body
    assert '<h3>Newest</h3>' in _card(body, newest)


@pytest.mark.django_db
def test_playlist_cards_are_listed_by_name(client: Client) -> None:
    """The cards are a catalogue, so they are in name order (case
    ignored) wherever each playlist sits in the Default playlist.
    Enabled is the list that follows the play order."""
    for name in ('zeta', 'Alpha', 'mid'):
        _top_level(name)

    assert _cards() == ['Alpha', 'mid', 'zeta']
    assert _enabled_playlists() == ['zeta', 'Alpha', 'mid']
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    cards = _section(body, 'playlists')
    assert (
        cards.index('<h3>Alpha</h3>')
        < cards.index('<h3>mid</h3>')
        < cards.index('<h3>zeta</h3>')
    )


@pytest.mark.django_db
def test_create_without_a_name_announces_no_new_playlist(
    client: Client,
) -> None:
    import json

    response = _hx(client, reverse('anthias_app:playlists_create'), {})

    assert 'playlist-created' not in json.loads(response.headers['HX-Trigger'])


@pytest.mark.django_db
def test_created_playlist_is_a_card_and_not_yet_in_enabled(
    client: Client,
) -> None:
    """A new playlist lands as a child item of the Default playlist,
    switched off: it is empty, and the operator fills it before it
    holds a place in the sequence. So it has a card under Playlists
    ("Not playing", switch off), no row in Enabled, and no row on the
    Playing tab."""
    response = _hx(
        client,
        reverse('anthias_app:playlists_create'),
        {'name': 'Lobby loop'},
    )
    playlist = Playlist.objects.get(name='Lobby loop')
    assert playlist.is_enabled is False
    parent_item = playlist.parent_item
    assert parent_item is not None
    assert parent_item.playlist.is_default

    body = response.content.decode()
    assert 'id="asset-table"' in body
    assert 'Lobby loop' not in _section(body, 'enabled-section')
    card = _card(body, playlist)
    assert '<h3>Lobby loop</h3>' in card
    assert (
        '<span class="schedule-chip schedule-chip--disabled">Not playing'
        '</span>'
    ) in card
    assert 'In Enabled' not in card
    assert 'playlist-group--disabled' in card
    switch = card.split('activity-toggle m-0"', 1)[1].split('</form>', 1)[0]
    assert 'title="Play this playlist: put it in Enabled"' in switch
    assert 'aria-label="Play Lobby loop"' in switch
    assert 'checked' not in switch

    response = client.get(reverse('anthias_app:home'))
    assert response.status_code == 200
    assert b'Lobby loop' not in response.content


@pytest.mark.django_db
def test_switched_off_playlist_has_a_card_but_no_row_in_enabled(
    client: Client,
) -> None:
    """A top-level playlist is in Enabled exactly when it is switched
    on. Switched off it stays a child of the Default playlist, which
    is what keeps its card, but it is no row of Enabled and no part of
    the Playing tab's sequence."""
    off = _top_level('Off air', is_enabled=False)
    on = _top_level('On air')

    context = assets_context()
    assert _enabled_playlists() == ['On air']
    assert _cards() == ['Off air', 'On air']
    # Each card knows the Default-playlist slot that holds it: that is
    # the row the drag engine moves.
    assert [node['item'] for node in context['playlist_cards']] == [
        off.parent_item,
        on.parent_item,
    ]

    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    enabled = _section(body, 'enabled-section')
    assert f'data-playlist="{on.playlist_id}"' in enabled
    assert 'Off air' not in enabled
    on_card, off_card = _card(body, on), _card(body, off)
    assert 'schedule-chip--on"><i class="ti ti-player-play"' in on_card
    assert ' In Enabled</span>' in on_card
    assert 'playlist-group--disabled' not in on_card
    assert 'Not playing' in off_card
    on_switch = on_card.split('activity-toggle m-0"', 1)[1]
    assert 'checked' in on_switch.split('</form>', 1)[0]
    assert 'title="Take this playlist out of Enabled"' in on_switch

    assert [
        row['playlist'].name
        for row in playing_context()['sequence']
        if row['kind'] == 'playlist'
    ] == ['On air']


@pytest.mark.django_db
def test_schedule_order_interleaves_assets_and_playlists(
    client: Client,
) -> None:
    """``assets_order`` takes a mixed sequence of asset ids and
    ``playlist:<id>`` entries; the Default playlist's items land in
    exactly that order and the viewer plays it. (The Assets tab posts
    its drags to the items endpoint; this one is kept for a page still
    open on the old table.)"""
    from anthias_server.app.models import (
        append_playlist_to_default,
        get_default_playlist,
    )
    from anthias_server.app.playlist_eval import expand_occurrences

    a, b = _make_asset('a'), _make_asset('b')
    playlist = Playlist.objects.create(name='p')
    append_playlist_to_default(playlist)
    inner = _make_asset('inner')
    PlaylistItem.objects.filter(
        playlist=get_default_playlist(), asset=inner
    ).delete()
    PlaylistItem.objects.create(playlist=playlist, asset=inner, position=0)

    response = _hx(
        client,
        reverse('anthias_app:assets_order'),
        {'ids': f'{b.asset_id},playlist:{playlist.playlist_id},{a.asset_id}'},
    )
    assert response.status_code == 200

    ordered = [
        item.asset_id or f'playlist:{item.child_playlist_id}'
        for item in get_default_playlist().items.order_by('position', 'id')
    ]
    assert ordered == ['b', f'playlist:{playlist.playlist_id}', 'a']
    # And the flattened play order follows: b, then the playlist's
    # content, then a.
    play_order = [o.asset.asset_id for o in expand_occurrences()]
    assert play_order == ['b', 'inner', 'a']


@pytest.mark.django_db
def test_playlist_toggle_from_schedule_returns_asset_table(
    client: Client,
) -> None:
    """Every playlist write answers with the board partial. The
    ``return=schedule`` a page loaded before the redesign still posts
    is accepted and changes nothing."""
    playlist = _top_level('p')
    url = reverse('anthias_app:playlists_toggle', args=[playlist.playlist_id])
    response = _hx(client, url, {'return': 'schedule'})
    assert response.status_code == 200
    assert (
        response.content.decode()
        .lstrip()
        .startswith('<div\n  id="asset-table"')
    )
    playlist.refresh_from_db()
    assert playlist.is_enabled is False

    response = _hx(client, url, {})
    assert (
        response.content.decode()
        .lstrip()
        .startswith('<div\n  id="asset-table"')
    )
    playlist.refresh_from_db()
    assert playlist.is_enabled is True


@pytest.mark.django_db
def test_deleting_parent_rehomes_children_to_schedule(
    client: Client,
) -> None:
    parent = Playlist.objects.create(name='parent')
    child = Playlist.objects.create(name='child')
    append_playlist_to_default(parent)
    PlaylistItem.objects.create(
        playlist=parent, child_playlist=child, position=0
    )

    _hx(
        client,
        reverse('anthias_app:playlists_delete', args=[parent.playlist_id]),
        {},
    )
    assert not Playlist.objects.filter(name='parent').exists()
    child.refresh_from_db()
    parent_item = child.parent_item
    assert parent_item is not None
    assert parent_item.playlist.is_default


@pytest.mark.django_db
def test_delete_parks_sub_playlists_and_switches_off_assets_left_slotless(
    client: Client,
) -> None:
    """Deleting a playlist deletes the playlist only. Its assets stay
    in the library; one that was only in there has no slot left and is
    switched off, one with a slot elsewhere stays on. A playlist
    inside it becomes a top-level playlist, switched off, so nothing
    the operator did not ask for starts playing."""
    lunch, specials = _nested_schedule()
    both = _make_asset('both')
    PlaylistItem.objects.create(playlist=lunch, asset=both, position=5)

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _hx(
            client,
            reverse('anthias_app:playlists_delete', args=[lunch.playlist_id]),
            {},
        )

    assert _toast(response) == {
        'kind': 'success',
        'message': 'Playlist deleted',
    }
    send.assert_called_once_with('reload')
    assert not Playlist.objects.filter(pk=lunch.pk).exists()
    specials.refresh_from_db()
    assert specials.is_enabled is False
    assert specials.parent_item.playlist.is_default
    assert _ids(specials) == ['fish']
    assert {a.asset_id: a.is_enabled for a in Asset.objects.all()} == {
        'logo': True,
        'soup': False,
        'fish': True,
        'both': True,
    }
    assert (_enabled_playlists(), _cards()) == ([], ['Specials'])
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == [
        'logo',
        'both',
    ]


@pytest.mark.django_db
def test_nesting_a_schedule_row_moves_it_off_the_schedule(
    client: Client,
) -> None:
    from anthias_server.app.models import (
        append_playlist_to_default,
        get_default_playlist,
    )

    outer = Playlist.objects.create(name='outer')
    inner = Playlist.objects.create(name='inner')
    append_playlist_to_default(outer)
    append_playlist_to_default(inner)

    _hx(
        client,
        reverse('anthias_app:playlist_nest', args=[outer.playlist_id]),
        {'child_playlist_id': inner.playlist_id},
    )
    inner.refresh_from_db()
    parent_item = inner.parent_item
    assert parent_item is not None
    assert parent_item.playlist_id == outer.playlist_id
    assert not PlaylistItem.objects.filter(
        playlist=get_default_playlist(), child_playlist=inner
    ).exists()


@pytest.mark.django_db
def test_playlist_lifecycle_on_the_assets_tab(client: Client) -> None:
    """The full operator journey on the Assets tab: create a playlist
    (it starts out of Enabled and plays nothing), fill it with
    existing assets, switch it on (it becomes a row of Enabled and its
    occurrences play), give it a window that excludes today (it stays
    in Enabled but stops playing), switch it off (it leaves Enabled
    and keeps its card), then delete it — the underlying assets must
    survive and keep playing from their own slots in Enabled."""

    def playing_via(playlist_id: str) -> list[str]:
        active, _ = evaluate_playlist()
        return [
            occurrence.asset.asset_id
            for occurrence in active
            if any(p.playlist_id == playlist_id for p in occurrence.path)
        ]

    _make_asset('first')
    _make_asset('second')

    # Create — a card, not yet in Enabled.
    _hx(
        client,
        reverse('anthias_app:playlists_create'),
        {'name': 'Lunch loop'},
    )
    playlist = Playlist.objects.get(name='Lunch loop')
    assert playlist.parent_item is not None
    assert playlist.parent_item.playlist.is_default
    assert (_enabled_playlists(), _cards()) == ([], ['Lunch loop'])

    # Fill — still not playing: it is not in Enabled.
    response = _items(
        client,
        action='add',
        ids='first,second',
        target_playlist_id=playlist.playlist_id,
    )
    assert response.status_code == 200
    assert _ids(playlist) == ['first', 'second']
    assert playing_via(playlist.playlist_id) == []

    # Switch on — a row of Enabled, and it plays.
    toggle = reverse(
        'anthias_app:playlists_toggle', args=[playlist.playlist_id]
    )
    _hx(client, toggle, {})
    playlist.refresh_from_db()
    assert playlist.admits()
    assert _enabled_playlists() == ['Lunch loop']
    assert playing_via(playlist.playlist_id) == ['first', 'second']

    # Off-window — a day filter that excludes today stops playback,
    # but the playlist is still in Enabled...
    local_now = timezone.localtime()
    other_days = [
        str(day) for day in range(1, 8) if day != local_now.isoweekday()
    ]
    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {'play_days': other_days},
    )
    playlist.refresh_from_db()
    assert not playlist.admits()
    assert playing_via(playlist.playlist_id) == []
    assert _enabled_playlists() == ['Lunch loop']

    # ...and switching it off takes it out, card kept.
    _hx(client, toggle, {})
    playlist.refresh_from_db()
    assert playlist.is_enabled is False
    assert (_enabled_playlists(), _cards()) == ([], ['Lunch loop'])

    # Delete — the playlist and its items go; the assets stay, stay
    # on, and keep playing from their own slots in Enabled.
    _hx(
        client,
        reverse('anthias_app:playlists_delete', args=[playlist.playlist_id]),
        {},
    )
    assert not Playlist.objects.filter(
        playlist_id=playlist.playlist_id
    ).exists()
    assert not PlaylistItem.objects.filter(
        playlist_id=playlist.playlist_id
    ).exists()
    assert (
        Asset.objects.filter(
            asset_id__in=['first', 'second'], is_enabled=True
        ).count()
        == 2
    )
    active, _ = evaluate_playlist()
    assert [o.asset.asset_id for o in active] == ['first', 'second']
    assert _cards() == []


# ---------------------------------------------------------------------------
# The board (a playlist is one row of Enabled and one card) and the
# items endpoint behind drag and drop, the rows' buttons and the bulk
# bar.


def _items(client: Client, **data: Any) -> Any:
    return _hx(client, reverse('anthias_app:playlist_items_action'), data)


def _ids(playlist: Playlist) -> list[str]:
    return [
        item.asset_id or f'playlist:{item.child_playlist_id}'
        for item in playlist.items.order_by('position', 'id')
    ]


def _item(playlist: Playlist, asset_id: str) -> PlaylistItem:
    return playlist.items.get(asset_id=asset_id)


@pytest.mark.django_db
def test_enabled_playlist_is_one_row_of_enabled_in_its_place(
    client: Client,
) -> None:
    """A playlist that is switched on is one row of Enabled, where it
    sits among the assets. The row is a reference: it links to the
    playlist's card, which is listed once under Playlists and is where
    the content is."""
    _make_asset('first')
    _make_asset('last')
    inner = Playlist.objects.create(name='InnerList')
    default = get_default_playlist()
    PlaylistItem.objects.filter(asset_id='first').update(position=0)
    slot = PlaylistItem.objects.create(
        playlist=default, child_playlist=inner, position=1
    )
    PlaylistItem.objects.filter(asset_id='last').update(position=2)
    PlaylistItem.objects.create(
        playlist=inner, asset=_make_asset('inside'), position=0
    )
    PlaylistItem.objects.filter(playlist=default, asset_id='inside').delete()

    html = client.get(reverse('anthias_app:assets')).content.decode()

    enabled = _section(html, 'enabled-section')
    title = 'class="playlist-row__title">'
    ref = f'data-playlist="{inner.playlist_id}"'
    assert enabled.count(ref) == 1
    assert (
        enabled.index(f'{title}first</span>')
        < enabled.index(ref)
        < enabled.index(f'{title}last</span>')
    )
    row = _row(enabled, ref)
    assert f'data-item-id="{slot.id}" data-kind="playlist"' in row
    assert f'href="#playlist-{inner.playlist_id}"' in row
    assert f'data-open-playlist="{inner.playlist_id}"' in row
    assert 'Playlist · 1 item</span>' in row
    # The content is in the card, not repeated in Enabled.
    assert 'inside' not in enabled
    assert html.count(f'id="playlist-{inner.playlist_id}"') == 1
    assert html.count('<h3>InnerList</h3>') == 1
    assert f'{title}inside</span>' in _card(html, inner)


@pytest.mark.django_db
def test_switched_off_slot_can_be_selected_dragged_and_switched_back_on(
    client: Client,
) -> None:
    """An asset an API client switched off still holds its slot. The
    row is marked off but stays a full row — drag handle, tickbox —
    and carries an Off chip that is a one-press form to switch the
    asset back on."""
    asset = _make_asset('paused')
    asset.is_enabled = False
    asset.save()
    item = _item(get_default_playlist(), 'paused')
    toggle = reverse('anthias_app:assets_toggle', args=['paused'])

    html = client.get(reverse('anthias_app:assets_table')).content.decode()

    row = _row(html, f'data-item-id="{item.id}"')
    assert 'class="playlist-row slot-row is-off"' in row
    assert 'data-drag-handle' in row
    assert f'data-select-item="{item.id}"' in row
    chip = row.split(f'hx-post="{toggle}"', 1)[1].split('</form>', 1)[0]
    assert 'hx-target="#asset-table" hx-swap="outerHTML"' in chip
    assert 'class="schedule-chip schedule-chip--disabled chip-button"' in chip
    assert '</i> Off\n' in chip
    # While it holds a slot, its library row carries the same chip.
    library = _row(html, 'data-asset-id="paused" data-kind="library"')
    assert f'hx-post="{toggle}"' in library

    html = _hx(client, toggle, {}).content.decode()

    asset.refresh_from_db()
    assert asset.is_enabled is True
    row = _row(html, f'data-item-id="{item.id}"')
    assert 'class="playlist-row slot-row"' in row
    assert 'chip-button' not in row
    assert PlaylistItem.objects.filter(asset=asset).count() == 1


@pytest.mark.django_db
def test_move_puts_rows_before_a_row_of_another_playlist(
    client: Client,
) -> None:
    for name in ('a', 'b', 'c', 'x', 'y'):
        _make_asset(name)
    default = get_default_playlist()
    target = _top_level('Target')
    for position, name in enumerate(('x', 'y')):
        PlaylistItem.objects.filter(asset_id=name).update(
            playlist=target, position=position
        )

    response = _items(
        client,
        action='move',
        item_ids=f'{_item(default, "c").id},{_item(default, "a").id}',
        target_playlist_id=target.playlist_id,
        before_item_id=str(_item(target, 'y').id),
    )

    assert response.status_code == 200
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Moved 2 items to “Target”',
    }
    assert _ids(target) == ['x', 'c', 'a', 'y']
    assert _ids(default) == ['b', f'playlist:{target.playlist_id}']
    # A move changes where a slot is, not whether the asset has one.
    assert Asset.objects.filter(is_enabled=True).count() == 5


@pytest.mark.django_db
def test_move_inside_enabled_survives_the_next_asset_save(
    client: Client,
) -> None:
    for name in ('a', 'b', 'c'):
        _make_asset(name)
    default = get_default_playlist()

    _items(
        client,
        action='move',
        item_ids=str(_item(default, 'c').id),
        target_playlist_id=default.playlist_id,
        before_item_id=str(_item(default, 'a').id),
    )
    assert _ids(default) == ['c', 'a', 'b']

    # Any asset save re-sorts Enabled by play_order; the move has to have
    # written that field too.
    Asset.objects.get(asset_id='b').save()
    assert _ids(default) == ['c', 'a', 'b']


@pytest.mark.django_db
def test_copy_adds_an_occurrence_and_keeps_the_original(
    client: Client,
) -> None:
    _make_asset('a')
    default = get_default_playlist()
    target = _top_level('Target')

    response = _items(
        client,
        action='copy',
        item_ids=str(_item(default, 'a').id),
        target_playlist_id=target.playlist_id,
    )

    assert _toast(response) == {
        'kind': 'success',
        'message': 'Copied 1 item to “Target”',
    }
    assert _ids(default) == ['a', f'playlist:{target.playlist_id}']
    assert _ids(target) == ['a']
    assert Asset.objects.count() == 1


@pytest.mark.django_db
def test_copy_and_duplicate_carry_the_slots_own_time_and_loops(
    client: Client,
) -> None:
    """Duration and loops set on a slot belong to that slot, so its
    copy in another list and its duplicate beside it start with the
    same values. A slot with none set stays "follow the asset"."""
    for name in ('a', 'plain'):
        _make_asset(name)
    default = get_default_playlist()
    target = _top_level('Target')
    source = _item(default, 'a')
    PlaylistItem.objects.filter(pk=source.pk).update(duration=42, loops=3)

    _items(
        client,
        action='copy',
        item_ids=f'{source.id},{_item(default, "plain").id}',
        target_playlist_id=target.playlist_id,
    )
    _items(client, action='duplicate', item_ids=str(source.id))

    assert [
        (item.asset_id, item.duration, item.loops)
        for item in target.items.order_by('position', 'id')
    ] == [('a', 42, 3), ('plain', None, None)]
    assert [
        (item.asset_id, item.duration, item.loops)
        for item in default.items.filter(asset__isnull=False).order_by(
            'position', 'id'
        )
    ] == [('a', 42, 3), ('a', 42, 3), ('plain', None, None)]
    # The asset's own time is untouched.
    assert Asset.objects.get(asset_id='a').duration == 5


@pytest.mark.django_db
def test_duplicate_repeats_each_row_right_after_itself(
    client: Client,
) -> None:
    for name in ('a', 'b'):
        _make_asset(name)
    default = get_default_playlist()

    _items(client, action='duplicate', item_ids=str(_item(default, 'a').id))

    assert _ids(default) == ['a', 'a', 'b']


@pytest.mark.django_db
def test_playlist_row_moves_into_another_playlist(client: Client) -> None:
    default = get_default_playlist()
    outer = Playlist.objects.create(name='Outer')
    inner = Playlist.objects.create(name='Inner')
    PlaylistItem.objects.create(
        playlist=default, child_playlist=outer, position=0
    )
    inner_item = PlaylistItem.objects.create(
        playlist=default, child_playlist=inner, position=1
    )

    _items(
        client,
        action='move',
        item_ids=str(inner_item.id),
        target_playlist_id=outer.playlist_id,
    )

    assert _ids(outer) == [f'playlist:{inner.playlist_id}']
    assert _ids(default) == [f'playlist:{outer.playlist_id}']


@pytest.mark.django_db
def test_dragging_a_parked_playlist_into_enabled_switches_it_on(
    client: Client,
) -> None:
    """A switched-off playlist's card is dragged into Enabled: the
    drop is a move of its Default-playlist slot to the place it was
    dropped, and it means "play this", so the playlist is switched
    on."""
    for name in ('a', 'b'):
        _make_asset(name)
    default = get_default_playlist()
    parked = _top_level('Parked', is_enabled=False)
    assert _enabled_playlists() == []

    response = _items(
        client,
        action='move',
        item_ids=str(parked.parent_item.id),
        target_playlist_id=default.playlist_id,
        before_item_id=str(_item(default, 'b').id),
    )

    parked.refresh_from_db()
    assert parked.is_enabled is True
    assert _ids(default) == ['a', f'playlist:{parked.playlist_id}', 'b']
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Moved 1 item to Enabled',
    }
    assert _enabled_playlists() == ['Parked']


@pytest.mark.django_db
def test_nesting_a_parked_playlist_switches_it_on(client: Client) -> None:
    """Dropped into another playlist, a switched-off playlist is
    wanted there: it is switched on, so it plays whenever its new
    parent does."""
    default = get_default_playlist()
    outer = _top_level('Outer')
    parked = _top_level('Parked', is_enabled=False)

    _items(
        client,
        action='move',
        item_ids=str(parked.parent_item.id),
        target_playlist_id=outer.playlist_id,
    )

    parked.refresh_from_db()
    assert parked.is_enabled is True
    assert _ids(outer) == [f'playlist:{parked.playlist_id}']
    assert _ids(default) == [f'playlist:{outer.playlist_id}']
    assert _cards() == ['Outer']


@pytest.mark.django_db
def test_a_refused_playlist_move_switches_nothing_on(client: Client) -> None:
    """A switched-off playlist that cannot go where it was dropped
    (inside itself) stays where it was, and stays off."""
    outer = _top_level('Outer', is_enabled=False)
    inner = Playlist.objects.create(name='Inner')
    PlaylistItem.objects.create(
        playlist=outer, child_playlist=inner, position=0
    )

    response = _items(
        client,
        action='move',
        item_ids=str(outer.parent_item.id),
        target_playlist_id=inner.playlist_id,
    )

    outer.refresh_from_db()
    assert outer.is_enabled is False
    assert outer.parent_item.playlist.is_default
    assert _toast(response) == {
        'kind': 'error',
        'message': '“Outer” cannot go inside itself',
    }


def _sub(parent: Playlist, name: str) -> Playlist:
    """A sub-playlist: a playlist that is a row of ``parent``."""
    playlist = Playlist.objects.create(name=name)
    PlaylistItem.objects.create(
        playlist=parent,
        child_playlist=playlist,
        position=parent.items.count(),
    )
    return playlist


@pytest.mark.django_db
def test_a_sub_playlist_holds_assets_only(client: Client) -> None:
    """Playlists nest one level deep: a playlist that is inside
    another one cannot hold a playlist. Nothing moves, and nothing is
    switched on."""
    outer = _top_level('Outer')
    inner = _sub(outer, 'Inner')
    other = _top_level('Other', is_enabled=False)

    response = _items(
        client,
        action='move',
        item_ids=str(other.parent_item.id),
        target_playlist_id=inner.playlist_id,
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': '“Inner” is inside a playlist, so it cannot hold '
        'another playlist',
    }
    assert _ids(inner) == []
    other.refresh_from_db()
    assert other.is_enabled is False
    assert other.parent_item.playlist.is_default


@pytest.mark.django_db
def test_a_playlist_that_holds_one_cannot_go_inside_another(
    client: Client,
) -> None:
    outer = _top_level('Outer')
    _sub(outer, 'Inner')
    other = _top_level('Other')

    response = _items(
        client,
        action='move',
        item_ids=str(outer.parent_item.id),
        target_playlist_id=other.playlist_id,
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': '“Outer” holds a playlist, so it cannot go inside '
        'another one',
    }
    assert _ids(other) == []
    assert _cards() == ['Other', 'Outer']


@pytest.mark.django_db
def test_a_sub_playlist_moves_between_playlists_and_out_to_enabled(
    client: Client,
) -> None:
    """One level is not a cage: a sub-playlist can change parent, and
    can be dragged up into Enabled, where it becomes a top-level
    playlist."""
    default = get_default_playlist()
    outer = _top_level('Outer')
    inner = _sub(outer, 'Inner')
    other = _top_level('Other')

    response = _items(
        client,
        action='move',
        item_ids=str(inner.parent_item.id),
        target_playlist_id=other.playlist_id,
    )
    assert _toast(response)['kind'] == 'success'
    assert _ids(other) == [f'playlist:{inner.playlist_id}']
    assert _ids(outer) == []

    inner = Playlist.objects.get(pk=inner.pk)
    response = _items(
        client,
        action='move',
        item_ids=str(inner.parent_item.id),
        target_playlist_id=default.playlist_id,
    )
    assert _toast(response)['kind'] == 'success'
    assert _cards() == ['Inner', 'Other', 'Outer']
    assert _enabled_playlists() == ['Outer', 'Other', 'Inner']


@pytest.mark.django_db
def test_assets_ticked_beside_a_refused_playlist_still_move(
    client: Client,
) -> None:
    """The bulk bar can carry asset slots and a playlist row together.
    The assets go where they were sent; the playlist that may not is
    named in the answer."""
    outer = _top_level('Outer')
    inner = _sub(outer, 'Inner')
    deepest_wanted = _sub(outer, 'Sibling')
    asset = _make_asset('a')
    slot = PlaylistItem.objects.create(playlist=outer, asset=asset, position=9)

    response = _items(
        client,
        action='move',
        item_ids=f'{slot.id},{deepest_wanted.parent_item.id}',
        target_playlist_id=inner.playlist_id,
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': 'Moved 1 item to “Inner”. “Inner” is inside a '
        'playlist, so it cannot hold another playlist',
    }
    assert _ids(inner) == ['a']
    assert f'playlist:{deepest_wanted.playlist_id}' in _ids(outer)


@pytest.mark.django_db
def test_a_deeper_tree_can_be_reordered_and_taken_apart(
    client: Client,
) -> None:
    """The API still accepts deeper nesting. Such a tree must not be
    stuck on the page: a row can be reordered where it is, and moved
    up and out, one level at a time."""
    default = get_default_playlist()
    outer = _top_level('Outer')
    middle = _sub(outer, 'Middle')
    deepest = _sub(middle, 'Deepest')
    asset = _make_asset('a')
    PlaylistItem.objects.create(playlist=middle, asset=asset, position=1)

    # Reorder inside the sub-playlist that (irregularly) holds one.
    response = _items(
        client,
        action='move',
        item_ids=str(_item(middle, 'a').id),
        target_playlist_id=middle.playlist_id,
        before_item_id=str(deepest.parent_item.id),
    )
    assert _toast(response)['kind'] == 'success'
    assert _ids(middle) == ['a', f'playlist:{deepest.playlist_id}']
    response = _items(
        client,
        action='move',
        item_ids=str(deepest.parent_item.id),
        target_playlist_id=middle.playlist_id,
        before_item_id=str(_item(middle, 'a').id),
    )
    assert _toast(response)['kind'] == 'success'
    assert _ids(middle) == [f'playlist:{deepest.playlist_id}', 'a']

    # Out to Enabled, with what it holds.
    response = _items(
        client,
        action='move',
        item_ids=str(middle.parent_item.id),
        target_playlist_id=default.playlist_id,
    )
    assert _toast(response)['kind'] == 'success'
    assert _cards() == ['Middle', 'Outer']
    assert _ids(Playlist.objects.get(pk=middle.pk)) == [
        f'playlist:{deepest.playlist_id}',
        'a',
    ]


@pytest.mark.django_db
def test_board_tells_the_drag_code_what_each_list_takes(
    client: Client,
) -> None:
    """Enabled takes any playlist, a top-level playlist takes flat
    ones, a sub-playlist takes none; and a playlist that holds one is
    marked, on its card and on its row in Enabled."""
    outer = _top_level('Outer')
    inner = _sub(outer, 'Inner')
    flat = _top_level('Flat')
    default = get_default_playlist()

    body = client.get(reverse('anthias_app:assets_table')).content.decode()

    def nest_of(playlist: Playlist) -> list[str]:
        return re.findall(
            rf'data-(?:drop-into|playlist-id)="{playlist.playlist_id}"'
            r'[^>]*data-nest="(\w+)"',
            body,
        )

    assert nest_of(default) == ['any', 'any']
    assert nest_of(outer) == ['flat', 'flat']
    assert nest_of(flat) == ['flat', 'flat']
    assert nest_of(inner) == ['none', 'none']
    outer_rows = re.findall(
        rf'<li[^>]*data-item-id="{outer.parent_item.id}"[^>]*>', body
    )
    assert len(outer_rows) == 2  # its row in Enabled, and its card
    assert all('data-has-playlists="true"' in row for row in outer_rows)
    for playlist in (flat, inner):
        rows = re.findall(
            rf'<li[^>]*data-item-id="{playlist.parent_item.id}"[^>]*>', body
        )
        assert rows
        assert not any('data-has-playlists' in row for row in rows)


@pytest.mark.django_db
def test_the_older_nest_address_keeps_to_one_level_too(
    client: Client,
) -> None:
    outer = _top_level('Outer')
    inner = _sub(outer, 'Inner')
    other = _top_level('Other')

    response = _hx(
        client,
        reverse('anthias_app:playlist_nest', args=[inner.playlist_id]),
        {'child_playlist_id': other.playlist_id},
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': '“Inner” is inside a playlist, so it cannot hold '
        'another playlist',
    }
    assert _ids(inner) == []


@pytest.mark.django_db
def test_playlist_row_cannot_move_into_itself_or_be_copied(
    client: Client,
) -> None:
    default = get_default_playlist()
    outer = Playlist.objects.create(name='Outer')
    inner = Playlist.objects.create(name='Inner')
    outer_item = PlaylistItem.objects.create(
        playlist=default, child_playlist=outer, position=0
    )
    PlaylistItem.objects.create(
        playlist=outer, child_playlist=inner, position=0
    )

    looped = _items(
        client,
        action='move',
        item_ids=str(outer_item.id),
        target_playlist_id=inner.playlist_id,
    )
    copied = _items(
        client,
        action='copy',
        item_ids=str(outer_item.id),
        target_playlist_id=default.playlist_id,
    )

    assert 'cannot go inside itself' in looped.headers['HX-Trigger']
    assert 'not copied' in copied.headers['HX-Trigger']
    assert _ids(default) == [f'playlist:{outer.playlist_id}']
    assert _ids(inner) == []


@pytest.mark.django_db
@pytest.mark.parametrize('action', ['enable', 'disable'])
def test_items_action_no_longer_enables_or_disables(
    client: Client, action: str
) -> None:
    """There is no enable or disable on a slot any more: an asset is
    on when it has a slot and off when its last one is removed. The
    old actions are refused with an error toast and change nothing."""
    _make_asset('a')
    Asset.objects.filter(asset_id='a').update(is_enabled=action == 'disable')
    default = get_default_playlist()

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _items(
            client, action=action, item_ids=str(_item(default, 'a').id)
        )

    assert _toast(response)['kind'] == 'error'
    send.assert_not_called()
    assert Asset.objects.get(asset_id='a').is_enabled is (action == 'disable')
    assert _ids(default) == ['a']


# ---------------------------------------------------------------------------
# add: a library row gains a slot. This is how an asset is enabled.


@pytest.mark.django_db
def test_add_gives_assets_slots_before_a_row_in_the_order_sent(
    client: Client,
) -> None:
    for name in ('a', 'b', 'x', 'y'):
        _make_asset(name)
    default = get_default_playlist()
    target = _top_level('Target')
    for position, name in enumerate(('x', 'y')):
        PlaylistItem.objects.filter(asset_id=name).update(
            playlist=target, position=position
        )

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _items(
            client,
            action='add',
            ids='b,a',
            target_playlist_id=target.playlist_id,
            before_item_id=str(_item(target, 'y').id),
        )

    assert response.status_code == 200
    assert 'id="asset-table"' in response.content.decode()
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Added 2 items to “Target”',
    }
    send.assert_called_once_with('reload')
    assert _ids(target) == ['x', 'b', 'a', 'y']
    # A slot is added, not moved, and no asset is copied.
    assert _ids(default) == ['a', 'b', f'playlist:{target.playlist_id}']
    assert Asset.objects.count() == 4


@pytest.mark.django_db
def test_add_without_a_row_appends_and_the_same_asset_can_go_in_twice(
    client: Client,
) -> None:
    for name in ('a', 'b'):
        _make_asset(name)
    default = get_default_playlist()

    response = _items(
        client, action='add', ids='a', target_playlist_id=default.playlist_id
    )

    # The same asset may be in a list twice, so the repeat is allowed;
    # the answer says so, so that a second tap on + by accident does
    # not read like the first.
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Added “a” to Enabled again: it is there 2 times now',
    }
    assert _ids(default) == ['a', 'b', 'a']
    assert _library() == ['b', 'a']


@pytest.mark.django_db
def test_add_names_the_asset_and_the_list(client: Client) -> None:
    """One asset added for the first time is named, with the list it
    went to. Several at once are counted."""
    for name in ('a', 'b'):
        _make_asset(name)
    target = _top_level('Target')

    response = _items(
        client, action='add', ids='a', target_playlist_id=target.playlist_id
    )
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Added “a” to “Target”',
    }

    response = _items(
        client, action='add', ids='a,b', target_playlist_id=target.playlist_id
    )
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Added 2 items to “Target”',
    }
    assert _ids(target) == ['a', 'a', 'b']


@pytest.mark.django_db
def test_add_switches_a_disabled_asset_on(client: Client) -> None:
    """On the Assets tab an asset is enabled by giving it a slot, so
    the flag every API version reads follows: an asset that was taken
    out of every list (and so switched off) plays again once added."""
    off = _make_asset('off')
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'off').id])
    off.refresh_from_db()
    assert off.is_enabled is False
    assert evaluate_playlist()[0] == []

    _items(
        client, action='add', ids='off', target_playlist_id=default.playlist_id
    )

    off.refresh_from_db()
    assert off.is_enabled is True
    assert _ids(default) == ['off']
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == ['off']


@pytest.mark.django_db
def test_add_refuses_an_asset_that_is_still_processing(client: Client) -> None:
    """A slot switches the asset on. One that is still being processed
    has no file the screen can play yet, so it gets no new slot and is
    not switched on, by the row's + or by a drag or the bulk bar,
    which all post this."""
    busy = _make_asset('busy', is_processing=True, is_enabled=False)
    default = get_default_playlist()
    before = _ids(default)

    response = _items(
        client,
        action='add',
        ids='busy',
        target_playlist_id=default.playlist_id,
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': '“busy” is still processing',
    }
    assert _ids(default) == before
    busy.refresh_from_db()
    assert busy.is_enabled is False


@pytest.mark.django_db
def test_add_refuses_an_asset_whose_processing_failed(client: Client) -> None:
    """A failed conversion leaves the unplayable original on disk and
    the asset switched off. Adding it must not switch it back on."""
    broken = _make_asset(
        'broken',
        is_enabled=False,
        metadata={'error_message': 'No video stream'},
    )
    fine = _make_asset('fine')
    target = _top_level('Target')

    response = _items(
        client,
        action='add',
        ids='broken,fine',
        target_playlist_id=target.playlist_id,
    )

    toast = _toast(response)
    assert toast['kind'] == 'error'
    assert toast['message'] == (
        'Added 1 item to “Target”. “broken” failed to process: open it '
        'to see why'
    )
    assert _ids(target) == ['fine']
    broken.refresh_from_db()
    assert broken.is_enabled is False
    assert fine.asset_id == 'fine'


@pytest.mark.django_db
def test_items_action_names_an_unknown_action(client: Client) -> None:
    default = get_default_playlist()
    _make_asset('a')

    response = _items(
        client,
        action='park',
        item_ids=str(_item(default, 'a').id),
    )

    assert _toast(response) == {'kind': 'error', 'message': 'Unknown action'}
    assert _ids(default) == ['a']


@pytest.mark.django_db
def test_toggle_never_switches_enabled_itself_off(client: Client) -> None:
    """The Default playlist is Enabled. A hand-made request that
    switched it off would blank the screen, and the page has no switch
    to bring it back."""
    _make_asset('a')
    default = get_default_playlist()

    response = _hx(
        client,
        reverse('anthias_app:playlists_toggle', args=[default.playlist_id]),
        {},
    )

    assert _toast(response) == {
        'kind': 'error',
        'message': 'Enabled cannot be switched off',
    }
    default.refresh_from_db()
    assert default.is_enabled is True
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == ['a']


@pytest.mark.django_db
def test_runtime_totals_leave_out_what_is_switched_off() -> None:
    """The time shown beside Enabled and beside a playlist is how long
    one pass takes on screen, so a slot whose asset is off, and a
    sub-playlist that is off, add nothing."""
    from anthias_server.app import page_context

    _make_asset('on', duration=5)
    _make_asset('off', duration=40)
    Asset.objects.filter(asset_id='off').update(is_enabled=False)
    lunch = _top_level('Lunch')
    specials = Playlist.objects.create(name='Specials', is_enabled=False)
    PlaylistItem.objects.create(playlist=lunch, child_playlist=specials)
    PlaylistItem.objects.create(
        playlist=lunch, asset=Asset.objects.get(asset_id='on'), position=1
    )
    PlaylistItem.objects.create(
        playlist=lunch, asset=Asset.objects.get(asset_id='off'), position=2
    )
    PlaylistItem.objects.create(
        playlist=specials, asset=Asset.objects.get(asset_id='on')
    )

    context = page_context.assets()

    card = next(
        node
        for node in context['playlist_cards']
        if node['playlist'].name == 'Lunch'
    )
    assert card['total_seconds'] == 5
    # Enabled: the loose "on" slot plus Lunch's one playing slot.
    assert context['enabled_seconds'] == 10


@pytest.mark.django_db
def test_library_use_says_whether_that_playlist_plays() -> None:
    """An asset that is only in a playlist which is not in Enabled is
    kept there but is not on screen; its chip must not read as
    playing. A playlist inside a parked one does not play either."""
    from anthias_server.app import page_context

    _make_asset('a')
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'a').id])
    live = _top_level('Live')
    parked = _top_level('Parked', is_enabled=False)
    inner = Playlist.objects.create(name='Inner')
    PlaylistItem.objects.create(playlist=parked, child_playlist=inner)
    asset = Asset.objects.get(asset_id='a')
    for playlist in (live, parked, inner):
        PlaylistItem.objects.create(playlist=playlist, asset=asset)

    row = next(
        row
        for row in page_context.assets()['library']
        if row['asset'].asset_id == 'a'
    )

    assert {use['label']: use['plays'] for use in row['uses']} == {
        'Live': True,
        'Parked': False,
        'Inner': False,
    }


@pytest.mark.django_db
def test_add_to_a_playlist_switches_the_asset_on_and_leaves_others_alone(
    client: Client,
) -> None:
    _make_asset('off', is_enabled=False)
    _make_asset('bystander', is_enabled=False)
    target = _top_level('Target', is_enabled=False)

    _items(
        client, action='add', ids='off', target_playlist_id=target.playlist_id
    )

    assert Asset.objects.get(asset_id='off').is_enabled is True
    assert Asset.objects.get(asset_id='bystander').is_enabled is False
    # Adding to a playlist does not put the playlist in Enabled.
    target.refresh_from_db()
    assert target.is_enabled is False


@pytest.mark.django_db
def test_add_skips_ids_that_match_nothing(client: Client) -> None:
    """A library row deleted in another tab is still in the list this
    one posts. The assets that exist are added; the count says how
    many."""
    for name in ('a', 'b'):
        _make_asset(name)
    target = _top_level('Target')

    response = _items(
        client,
        action='add',
        ids='ghost, b ,also-gone,a',
        target_playlist_id=target.playlist_id,
    )

    assert _ids(target) == ['b', 'a']
    assert _toast(response) == {
        'kind': 'success',
        'message': 'Added 2 items to “Target”',
    }


@pytest.mark.django_db
def test_add_with_nothing_to_add_is_an_error_toast(client: Client) -> None:
    """Nothing matched, nothing sent, or nowhere to put it: each is an
    error toast (so the page keeps the selection), no slot is made
    and the viewer is not woken."""
    _make_asset('a')
    default = get_default_playlist()

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        stale = _items(
            client,
            action='add',
            ids='ghost',
            target_playlist_id=default.playlist_id,
        )
        empty = _items(
            client,
            action='add',
            ids='',
            target_playlist_id=default.playlist_id,
        )
        nowhere = _items(
            client, action='add', ids='a', target_playlist_id='no-such-list'
        )

    assert _toast(stale) == {'kind': 'error', 'message': 'Nothing to add'}
    assert _toast(empty) == {
        'kind': 'error',
        'message': 'Select at least one item first',
    }
    assert _toast(nowhere) == {
        'kind': 'error',
        'message': 'Choose a playlist first',
    }
    send.assert_not_called()
    assert _ids(default) == ['a']


# ---------------------------------------------------------------------------
# remove: a slot goes, the file stays; a playlist row is parked.


@pytest.mark.django_db
def test_removing_the_last_slot_switches_the_asset_off(client: Client) -> None:
    """Removing a slot is how an asset is disabled, but only its last
    one: while it still has a slot somewhere — even in a playlist that
    is not in Enabled — it stays on."""
    _make_asset('a')
    default = get_default_playlist()
    parked = _top_level('Parked', is_enabled=False)
    PlaylistItem.objects.create(playlist=parked, asset_id='a', position=0)
    _items(
        client, action='add', ids='a', target_playlist_id=default.playlist_id
    )
    first, second = default.items.filter(asset_id='a').order_by(
        'position', 'id'
    )

    _items(client, action='remove', item_ids=f'{first.id},{second.id}')

    assert _ids(default) == [f'playlist:{parked.playlist_id}']
    assert Asset.objects.get(asset_id='a').is_enabled is True

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _items(
            client, action='remove', item_ids=str(_item(parked, 'a').id)
        )

    asset = Asset.objects.get(asset_id='a')
    assert asset.is_enabled is False
    assert not PlaylistItem.objects.filter(asset=asset).exists()
    assert _toast(response) == {
        'kind': 'success',
        'message': '“a” removed from “Parked”. The file is kept.',
    }
    send.assert_called_once_with('reload')
    # Still in the library, now marked as used nowhere.
    row = _row(
        response.content.decode(), 'data-asset-id="a" data-kind="library"'
    )
    assert 'class="playlist-row library-row is-unused"' in row
    assert '>Not playing</span>' in row
    # No Off chip there: with no slot it is switched on by adding it.
    assert 'chip-button' not in row
    assert 'title="Add to Enabled"' in row


@pytest.mark.django_db
def test_removing_a_slot_keeps_the_asset_and_its_file(
    client: Client, tmp_path: Any
) -> None:
    """The x on a slot is not a delete. The Asset row stays and so
    does the uploaded file, even when that was the asset's last slot;
    only the x on its library row deletes."""
    from anthias_server.settings import settings as anthias_settings

    media = tmp_path / 'clip.png'
    media.write_bytes(b'\x89PNG')
    asset = _make_asset('kept', uri=str(media))
    default = get_default_playlist()
    item = _item(default, 'kept')

    with mock.patch.dict(anthias_settings, {'assetdir': str(tmp_path)}):
        response = _hx(
            client,
            reverse(
                'anthias_app:playlist_remove_item',
                args=[default.playlist_id, item.id],
            ),
            {},
        )

    assert _toast(response) == {
        'kind': 'success',
        'message': '“kept” removed from Enabled. The file is kept.',
    }
    assert _ids(default) == []
    asset.refresh_from_db()
    assert asset.is_enabled is False
    assert asset.uri == str(media)
    assert media.exists()
    assert _library() == ['kept']


@pytest.mark.django_db
def test_remove_item_ignores_a_slot_of_another_playlist(
    client: Client,
) -> None:
    """The row's x names its playlist and its slot. A pair that does
    not match (a stale page) removes nothing and says nothing."""
    _make_asset('a')
    default = get_default_playlist()
    other = _top_level('Other')

    response = _hx(
        client,
        reverse(
            'anthias_app:playlist_remove_item',
            args=[other.playlist_id, _item(default, 'a').id],
        ),
        {},
    )

    assert response.status_code == 200
    assert 'toast' not in json.loads(response.headers.get('HX-Trigger', '{}'))
    assert _ids(default) == ['a', f'playlist:{other.playlist_id}']
    assert Asset.objects.get(asset_id='a').is_enabled is True


@pytest.mark.django_db
def test_removing_a_top_level_playlist_row_parks_it(client: Client) -> None:
    """The x on a playlist's row in Enabled takes it out of Enabled
    and nothing more: it is switched off, stays a child of the Default
    playlist (so it keeps its card) and keeps everything in it."""
    lunch, specials = _nested_schedule()
    default = get_default_playlist()
    slot = lunch.parent_item

    response = _hx(
        client,
        reverse(
            'anthias_app:playlist_remove_item',
            args=[default.playlist_id, slot.id],
        ),
        {},
    )

    assert _toast(response) == {
        'kind': 'success',
        'message': '“Lunch” taken out of Enabled. It is still under '
        'Playlists.',
    }
    lunch.refresh_from_db()
    assert lunch.is_enabled is False
    assert lunch.parent_item == slot
    assert lunch.parent_item.playlist == default
    assert _ids(lunch) == ['soup', f'playlist:{specials.playlist_id}']
    assert _ids(specials) == ['fish']
    # Its assets keep their slots, so they are not switched off; they
    # just do not play while the playlist is out of Enabled.
    assert Asset.objects.filter(is_enabled=True).count() == 3
    assert (_enabled_playlists(), _cards()) == ([], ['Lunch'])
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == ['logo']


@pytest.mark.django_db
def test_removing_a_nested_playlist_row_makes_it_top_level_and_parked(
    client: Client,
) -> None:
    """Taken out of its parent, a sub-playlist is not deleted and does
    not start playing on its own: it moves to the end of the Default
    playlist, switched off, with its content."""
    lunch, specials = _nested_schedule()
    default = get_default_playlist()

    response = _items(
        client, action='remove', item_ids=str(specials.parent_item.id)
    )

    assert _toast(response) == {
        'kind': 'success',
        'message': '“Specials” taken out of “Lunch”. It is still under '
        'Playlists.',
    }
    specials.refresh_from_db()
    assert specials.is_enabled is False
    assert specials.parent_item.playlist == default
    assert _ids(default)[-1] == f'playlist:{specials.playlist_id}'
    assert _ids(lunch) == ['soup']
    assert _ids(specials) == ['fish']
    assert Playlist.objects.count() == 3
    assert (_enabled_playlists(), _cards()) == (
        ['Lunch'],
        ['Lunch', 'Specials'],
    )
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == [
        'soup',
        'logo',
    ]


@pytest.mark.django_db
def test_bulk_remove_takes_slots_out_and_parks_playlists(
    client: Client,
) -> None:
    """Remove on a mixed selection: each asset slot goes (and its
    asset is switched off when that was its only one), each playlist
    row is parked, and nothing is deleted."""
    lunch, specials = _nested_schedule()
    default = get_default_playlist()
    picked = [
        _item(default, 'logo').id,
        _item(lunch, 'soup').id,
        specials.parent_item.id,
    ]

    response = _items(
        client, action='remove', item_ids=','.join(str(i) for i in picked)
    )

    assert _toast(response) == {
        'kind': 'success',
        'message': 'Removed 2 items. The files are kept. 1 playlist '
        'switched off: still under Playlists.',
    }
    assert _ids(default) == [
        f'playlist:{lunch.playlist_id}',
        f'playlist:{specials.playlist_id}',
    ]
    assert _ids(lunch) == []
    assert _ids(specials) == ['fish']
    assert {a.asset_id: a.is_enabled for a in Asset.objects.all()} == {
        'logo': False,
        'soup': False,
        'fish': True,
    }
    assert Playlist.objects.filter(is_enabled=False).get() == specials


@pytest.mark.django_db
def test_remove_of_rows_already_gone_is_an_error_toast(client: Client) -> None:
    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _items(client, action='remove', item_ids='424242')

    assert _toast(response) == {
        'kind': 'error',
        'message': 'Those rows are already gone',
    }
    send.assert_not_called()


@pytest.mark.django_db
def test_items_action_without_a_selection_is_refused(client: Client) -> None:
    response = _items(client, action='move', item_ids='')

    assert 'Select at least one item' in response.headers['HX-Trigger']


def _nested_schedule() -> tuple[Playlist, Playlist]:
    """Default → Lunch (soup, Specials → fish) plus a loose 'logo'."""
    from anthias_server.app.models import append_playlist_to_default

    default = get_default_playlist()
    lunch = Playlist.objects.create(name='Lunch')
    specials = Playlist.objects.create(name='Specials')
    append_playlist_to_default(lunch)
    _make_asset('logo')
    PlaylistItem.objects.create(
        playlist=lunch, asset=_make_asset('soup'), position=0
    )
    PlaylistItem.objects.create(
        playlist=lunch, child_playlist=specials, position=1
    )
    PlaylistItem.objects.create(
        playlist=specials, asset=_make_asset('fish'), position=0
    )
    # A new asset lands in the Default playlist as well; take soup and
    # fish back out so they play through Lunch only.
    PlaylistItem.objects.filter(
        playlist=default, asset_id__in=['soup', 'fish']
    ).delete()
    return lunch, specials


@pytest.mark.django_db
def test_assets_context_keeps_playlist_content_in_its_card() -> None:
    lunch, specials = _nested_schedule()
    context = assets_context()

    # Assets that live only inside a playlist are not repeated as
    # loose rows of Enabled: the playlist is one reference row there.
    assert [
        entry['asset'].asset_id if entry['asset'] else 'playlist'
        for entry in context['enabled_entries']
    ] == ['playlist', 'logo']

    (card,) = context['playlist_cards']
    assert card['playlist'] == lunch
    assert card['item'] == lunch.parent_item
    soup, nested = card['entries']
    assert (soup['asset'].asset_id, soup['child']) == ('soup', None)
    assert (nested['asset'], nested['item']) == (None, specials.parent_item)
    assert nested['child']['playlist'] == specials
    assert nested['child']['depth'] == card['depth'] + 1
    assert [
        entry['asset'].asset_id for entry in nested['child']['entries']
    ] == ['fish']
    # A card counts its sub-playlists' assets and time too.
    assert (card['asset_count'], card['total_seconds']) == (2, 10)
    assert (
        nested['child']['asset_count'],
        nested['child']['total_seconds'],
    ) == (
        1,
        5,
    )


@pytest.mark.django_db
def test_assets_context_enabled_seconds_counts_what_is_in_enabled() -> None:
    """The Enabled header's runtime is one pass of what is in Enabled:
    loose slots at their own time and loops, plus each switched-on
    playlist's whole content. A parked playlist adds nothing there,
    while its card still shows its own runtime."""
    lunch, _specials = _nested_schedule()
    PlaylistItem.objects.filter(asset_id='soup').update(duration=20, loops=2)

    context = assets_context()
    assert context['enabled_seconds'] == 5 + (20 * 2 + 5)
    assert context['playlist_cards'][0]['total_seconds'] == 45

    lunch.is_enabled = False
    lunch.save()
    context = assets_context()
    assert context['enabled_seconds'] == 5
    assert context['playlist_cards'][0]['total_seconds'] == 45


@pytest.mark.django_db
def test_assets_context_lists_uses_enabled_first_with_counts() -> None:
    """Where an asset is used: Enabled first, whatever the playlists
    are called, then the playlists by name; a count where it is in a
    list more than once. An asset with no slot has no uses."""
    asset = _make_asset('a')
    default = get_default_playlist()
    PlaylistItem.objects.create(playlist=default, asset=asset, position=9)
    zebra = _top_level('Zebra')
    aardvark = _top_level('aardvark', is_enabled=False)
    PlaylistItem.objects.create(playlist=zebra, asset=asset, position=0)
    for position in (0, 1):
        PlaylistItem.objects.create(
            playlist=aardvark, asset=asset, position=position
        )
    spare = _make_asset('spare')
    PlaylistItem.objects.filter(asset=spare).delete()

    library = {
        row['asset'].asset_id: row for row in assets_context()['library']
    }
    assert library['a']['uses'] == [
        {
            'label': 'Enabled',
            'count': 2,
            'is_enabled_list': True,
            'plays': True,
        },
        # Switched off: the slots are kept there, but it is not on
        # screen.
        {
            'label': 'aardvark',
            'count': 2,
            'is_enabled_list': False,
            'plays': False,
        },
        {
            'label': 'Zebra',
            'count': 1,
            'is_enabled_list': False,
            'plays': True,
        },
    ]
    assert library['a']['use_summary'] == 'Enabled ×2, aardvark ×2, Zebra'
    assert library['spare']['uses'] == []
    assert library['spare']['use_summary'] == ''


@pytest.mark.django_db
def test_assets_context_playlist_options_start_with_enabled() -> None:
    """The bulk bar's "move / add to" list: Enabled first, then every
    playlist in the cards' order with sub-playlists under their
    parent, switched on or not."""
    lunch, specials = _nested_schedule()
    breakfast = _top_level('Breakfast', is_enabled=False)

    assert assets_context()['playlist_options'] == [
        {
            'playlist_id': get_default_playlist().playlist_id,
            'label': 'Enabled',
            'depth': 0,
        },
        {
            'playlist_id': breakfast.playlist_id,
            'label': 'Breakfast',
            'depth': 0,
        },
        {'playlist_id': lunch.playlist_id, 'label': 'Lunch', 'depth': 0},
        {'playlist_id': specials.playlist_id, 'label': 'Specials', 'depth': 1},
    ]


@pytest.mark.django_db
def test_assets_context_gives_a_parentless_playlist_a_card() -> None:
    """A playlist with no parent (a restored or hand-edited database)
    would play, as a root, with no row anywhere on the page. Building
    the page gives it a slot at the end of the Default playlist, so it
    has a card and, being switched on, a row in Enabled."""
    _make_asset('a')
    stray = Playlist.objects.create(name='Stray')
    assert not PlaylistItem.objects.filter(child_playlist=stray).exists()

    assert (_enabled_playlists(), _cards()) == (['Stray'], ['Stray'])

    default = get_default_playlist()
    assert _ids(default) == ['a', f'playlist:{stray.playlist_id}']


@pytest.mark.django_db
def test_playing_sequence_nests_playlist_content_under_its_row() -> None:
    lunch, specials = _nested_schedule()
    context = playing_context()

    # Assets that live only inside a playlist are not repeated as
    # loose top-level rows.
    lunch_row, logo_row = context['sequence']
    assert (logo_row['kind'], logo_row['asset'].asset_id) == ('asset', 'logo')
    assert (lunch_row['kind'], lunch_row['playlist']) == ('playlist', lunch)
    assert lunch_row['item'] == lunch.parent_item
    assert (lunch_row['count'], lunch_row['seconds']) == (2, 10)

    soup_row, specials_row = lunch_row['children']
    assert (soup_row['kind'], soup_row['asset'].asset_id) == ('asset', 'soup')
    assert (specials_row['kind'], specials_row['playlist']) == (
        'playlist',
        specials,
    )
    (fish_row,) = specials_row['children']
    assert fish_row['asset'].asset_id == 'fish'
    assert fish_row['children'] == []
    for row in (lunch_row, logo_row, soup_row, specials_row, fish_row):
        assert (row['note'], row['dimmed']) == ('', False)
    assert context['sequence_seconds'] == 15


@pytest.mark.django_db
def test_playing_sequence_leaves_out_and_dims_what_is_switched_off() -> None:
    """A top-level playlist that is switched off is not in Enabled, so
    it is not in the sequence at all. A sub-playlist that is switched
    off (only an API client leaves one like that) is still listed
    where it sits, marked Off, with everything under it dimmed."""
    lunch, specials = _nested_schedule()
    specials.is_enabled = False
    specials.save()

    lunch_row, logo_row = playing_context()['sequence']
    soup_row, specials_row = lunch_row['children']
    assert (lunch_row['note'], lunch_row['dimmed']) == ('', False)
    assert soup_row['dimmed'] is False
    assert (specials_row['note'], specials_row['dimmed']) == ('Off', True)
    assert all(child['dimmed'] for child in specials_row['children'])
    assert logo_row['dimmed'] is False

    lunch.is_enabled = False
    lunch.save()

    context = playing_context()
    assert [row['asset'].asset_id for row in context['sequence']] == ['logo']
    assert context['sequence_seconds'] == 5


@pytest.mark.django_db
def test_playing_sequence_notes_a_playlist_outside_its_hours() -> None:
    lunch, _specials = _nested_schedule()
    today = timezone.localtime().isoweekday()
    lunch.play_days = json.dumps([d for d in range(1, 8) if d != today])
    lunch.save()

    context = playing_context()
    lunch_row, logo_row = context['sequence']
    assert (lunch_row['note'], lunch_row['dimmed']) == (
        'Outside its hours',
        True,
    )
    assert all(child['dimmed'] for child in lunch_row['children'])
    assert logo_row['dimmed'] is False
    # Only what can play right now counts towards the total.
    assert context['sequence_seconds'] == 5


@pytest.mark.django_db
def test_playing_page_renders_nested_playlists_behind_a_chevron(
    client: Client,
) -> None:
    """On the Playing tab a playlist row is a button with a chevron
    that opens its content in place, to any depth. Each is keyed by
    its slot so the rows the operator opened stay open across the
    5 s swap."""
    lunch, specials = _nested_schedule()
    _top_level('Empty')
    body = client.get(reverse('anthias_app:home')).content.decode()

    assert _playing_rows(body) == [
        ('playing-row--playlist', 'Lunch'),
        ('playing-row--asset', 'soup'),
        ('playing-row--playlist', 'Specials'),
        ('playing-row--asset', 'fish'),
        ('playing-row--asset', 'logo'),
        ('playing-row--playlist', 'Empty'),
    ]
    for playlist in (lunch, specials):
        assert f'x-data="playingRow(\'{playlist.parent_item.id}\')"' in body
    assert body.count('playing-row__line--toggle" @click="open = !open"') == 3
    assert (
        body.count(
            '<ol class="playing-list playing-list--nested" x-show="open" '
            'x-cloak>'
        )
        == 3
    )
    # fish sits inside Specials' list, which sits inside Lunch's.
    lunch_list = body.split(f"playingRow('{lunch.parent_item.id}')", 1)[1]
    specials_list = lunch_list.split(
        f"playingRow('{specials.parent_item.id}')", 1
    )[1]
    assert specials_list.index('>fish</span>') < specials_list.index('</ol>')
    assert 'Playlist · 2 items</span>' in body
    assert 'Playlist · 1 item</span>' in body
    assert (
        '<li class="playing-row playing-row--empty">This playlist is empty.'
        '</li>'
    ) in body


@pytest.mark.django_db
def test_board_playlist_rows_and_cards_have_the_right_controls(
    client: Client,
) -> None:
    """A top-level playlist's card has the switch and a delete button
    and no tickbox (its row in Enabled is what gets ticked). A
    sub-playlist is a row of its parent: a tickbox, an x that takes it
    out of the parent, no delete and — while it is on — no switch."""
    lunch, specials = _nested_schedule()
    default = get_default_playlist()
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    card = _card(body, lunch)
    inner = card[
        card.index(
            f'x-data="playlistCard(\'{specials.playlist_id}\', false)"'
        ) :
    ]
    outer = card[: len(card) - len(inner)]
    lunch_slot, specials_slot = lunch.parent_item, specials.parent_item

    def url(name: str, *args: Any) -> str:
        return 'hx-post="' + reverse(f'anthias_app:{name}', args=args) + '"'

    assert (
        f'data-item-id="{lunch_slot.id}" data-kind="playlist" data-card'
        in (outer)
    )
    assert f'data-select-item="{lunch_slot.id}"' not in card
    assert f'data-select-item="{lunch_slot.id}"' in _section(
        body, 'enabled-section'
    )
    assert url('playlists_toggle', lunch.playlist_id) in outer
    assert url('playlists_delete', lunch.playlist_id) in outer
    assert url('playlists_schedule', lunch.playlist_id) in outer
    assert url('playlists_toggle_repeat', lunch.playlist_id) in outer
    assert 'hx-confirm="Delete playlist “Lunch”?' in outer
    assert 'name="name" value="Lunch" required' in outer

    assert f'data-select-item="{specials_slot.id}"' in inner
    assert url(
        'playlist_remove_item', lunch.playlist_id, specials_slot.id
    ) in (inner)
    assert url('playlists_delete', specials.playlist_id) not in body
    assert url('playlists_toggle', specials.playlist_id) not in body
    assert url('playlists_schedule', specials.playlist_id) in inner
    # The Enabled row's x parks the playlist; it is not a delete.
    ref = _row(body, f'data-playlist="{lunch.playlist_id}"')
    assert (
        url('playlist_remove_item', default.playlist_id, lunch_slot.id) in ref
    )
    assert (
        'title="Take out of Enabled. The playlist is kept under Playlists."'
        in ref
    )


@pytest.mark.django_db
def test_switched_off_sub_playlist_offers_its_switch(client: Client) -> None:
    """A sub-playlist plays whenever its parent does, so it has no
    switch — unless an API client switched it off, in which case its
    row says Off and offers the switch to put that right."""
    _lunch, specials = _nested_schedule()
    specials.is_enabled = False
    specials.save()

    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    toggle = reverse(
        'anthias_app:playlists_toggle', args=[specials.playlist_id]
    )
    assert f'hx-post="{toggle}"' in body
    group = body.split(
        f'x-data="playlistCard(\'{specials.playlist_id}\', false)"', 1
    )[1]
    head = group.split('</header>', 1)[0]
    assert '>Off</span>' in head
    assert 'Not playing' not in head


# ---------------------------------------------------------------------------
# All assets: the library and its order.


@pytest.mark.django_db
def test_new_assets_go_to_the_top_of_the_library() -> None:
    """Newest first: an upload shows where the operator is looking,
    without changing where anything plays."""
    for name in ('a', 'b', 'c'):
        _make_asset(name)

    assert _library() == ['c', 'b', 'a']
    orders = dict(Asset.objects.values_list('asset_id', 'library_order'))
    assert orders['c'] < orders['b'] < orders['a']
    assert _ids(get_default_playlist()) == ['a', 'b', 'c']


@pytest.mark.django_db
def test_library_order_endpoint_persists_the_order(client: Client) -> None:
    """A drag in All assets posts the wanted order. The assets it
    names lead, the ones it leaves out (a filtered or stale page) keep
    their order after them, and none of this is a playback change:
    the play order is untouched and the viewer is not woken."""
    for name in ('a', 'b', 'c', 'd'):
        _make_asset(name)
    default = get_default_playlist()
    assert _library() == ['d', 'c', 'b', 'a']

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _hx(
            client, reverse('anthias_app:assets_library_order'), {'ids': 'a,c'}
        )

    assert response.status_code == 200
    assert _library() == ['a', 'c', 'd', 'b']
    send.assert_not_called()
    assert _ids(default) == ['a', 'b', 'c', 'd']
    assert list(
        Asset.objects.order_by('asset_id').values_list('play_order', flat=True)
    ) == [0, 0, 0, 0]
    body = _section(response.content.decode(), 'library-section')
    positions = [
        body.index(f'data-asset-id="{name}" data-kind="library"')
        for name in ('a', 'c', 'd', 'b')
    ]
    assert positions == sorted(positions)

    # The next upload still lands on top of the order just saved.
    _make_asset('e')
    assert _library() == ['e', 'a', 'c', 'd', 'b']


@pytest.mark.django_db
def test_library_order_ignores_unknown_and_repeated_ids(
    client: Client,
) -> None:
    for name in ('a', 'b', 'c'):
        _make_asset(name)

    response = client.post(
        reverse('anthias_app:assets_library_order'),
        {'ids': 'b, ghost ,b,a'},
    )

    assert response.status_code == 302
    assert response['Location'] == reverse('anthias_app:assets')
    assert _library() == ['b', 'a', 'c']


# ---------------------------------------------------------------------------
# The model under the page: is_enabled follows slots in the web UI,
# and a slot follows is_enabled for an API client.


@pytest.mark.django_db
def test_new_disabled_asset_still_gets_its_default_slot() -> None:
    """Unchanged for every creator, API clients included: a new asset
    lands in the Default playlist whether or not it is enabled. On
    the board that is a slot with an Off chip."""
    asset = _make_asset('new', is_enabled=False)

    assert _ids(get_default_playlist()) == ['new']
    asset.refresh_from_db()
    assert asset.is_enabled is False


@pytest.mark.django_db
def test_unrelated_save_gives_a_slotless_enabled_asset_no_slot() -> None:
    """Only creation and switching on give an asset a slot. An asset
    that is enabled and in no list (its last slot went by some path
    that did not switch it off) is not put back into Enabled because
    something renamed it or stamped its metadata."""
    asset = _make_asset('a')
    PlaylistItem.objects.filter(asset=asset).delete()

    asset.name = 'renamed'
    asset.save()
    asset.metadata = {'thumb_at': 1734500000}
    asset.save(update_fields=['metadata'])
    Asset.objects.get(asset_id='a').save()

    assert not PlaylistItem.objects.filter(asset=asset).exists()
    assert Asset.objects.get(asset_id='a').is_enabled is True


@pytest.mark.django_db
def test_saving_an_asset_the_operator_took_off_screen_does_not_put_it_back() -> (
    None
):
    asset = _make_asset('a')
    remove_playlist_items([_item(get_default_playlist(), 'a').id])
    asset.refresh_from_db()
    assert asset.is_enabled is False

    asset.name = 'renamed'
    asset.save()
    asset.duration = 9
    asset.save(update_fields=['duration'])

    assert not PlaylistItem.objects.filter(asset=asset).exists()
    assert Asset.objects.get(asset_id='a').is_enabled is False


@pytest.mark.django_db
def test_switching_a_slotless_asset_on_gives_it_a_slot_at_the_end() -> None:
    """What an API client sees: it sets is_enabled on an asset the
    operator had taken out of every list, and the asset plays again —
    the save that flips the flag appends a slot to Enabled."""
    for name in ('first', 'off', 'last'):
        _make_asset(name)
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'off').id])
    assert _ids(default) == ['first', 'last']

    asset = Asset.objects.get(asset_id='off')
    asset.is_enabled = True
    asset.save()

    assert _ids(default) == ['first', 'last', 'off']
    assert [o.asset.asset_id for o in evaluate_playlist()[0]] == [
        'first',
        'last',
        'off',
    ]
    # Saving it again adds nothing more.
    asset.save()
    assert _ids(default) == ['first', 'last', 'off']


@pytest.mark.django_db
def test_switched_on_asset_takes_its_play_order_place() -> None:
    """The slot is appended and the play-order mirror then runs as for
    any save, so an asset whose play_order puts it earlier ends up
    there: the API's ordering field keeps meaning what it meant."""
    for order, name in enumerate(('first', 'off', 'last')):
        _make_asset(name, play_order=order)
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'off').id])

    asset = Asset.objects.get(asset_id='off')
    asset.is_enabled = True
    asset.save()

    assert _ids(default) == ['first', 'off', 'last']


@pytest.mark.django_db
def test_switching_on_needs_the_save_to_write_is_enabled() -> None:
    """A save limited to other fields does not switch the asset on in
    the database, so it must not hand out a slot either."""
    _make_asset('off')
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'off').id])

    asset = Asset.objects.get(asset_id='off')
    asset.is_enabled = True
    asset.name = 'renamed'
    asset.save(update_fields=['name'])

    assert Asset.objects.get(asset_id='off').is_enabled is False
    assert _ids(default) == []

    asset.save(update_fields=['is_enabled'])

    assert Asset.objects.get(asset_id='off').is_enabled is True
    assert _ids(default) == ['off']


@pytest.mark.django_db
def test_switching_on_an_asset_that_has_a_slot_adds_none(
    client: Client,
) -> None:
    """Disabled through the API, an asset keeps its slots. Switching
    it back on — the Off chip does exactly this — plays those; it does
    not add one."""
    _make_asset('a')
    default = get_default_playlist()
    target = _top_level('Target')
    PlaylistItem.objects.create(playlist=target, asset_id='a', position=0)
    asset = Asset.objects.get(asset_id='a')
    asset.is_enabled = False
    asset.save()

    _hx(client, reverse('anthias_app:assets_toggle', args=['a']), {})

    assert Asset.objects.get(asset_id='a').is_enabled is True
    assert _ids(default) == ['a', f'playlist:{target.playlist_id}']
    assert _ids(target) == ['a']


@pytest.mark.django_db
def test_off_chip_toggle_on_a_slotless_asset_gives_it_a_slot(
    client: Client,
) -> None:
    """The toggle endpoint saves the asset, so it follows the same
    rule as an API client: switching on an asset with no slot puts it
    at the end of Enabled."""
    for name in ('a', 'off'):
        _make_asset(name)
    default = get_default_playlist()
    remove_playlist_items([_item(default, 'off').id])

    response = _hx(
        client, reverse('anthias_app:assets_toggle', args=['off']), {}
    )

    assert _toast(response) == {'kind': 'success', 'message': 'Asset enabled'}
    assert _ids(default) == ['a', 'off']


@pytest.mark.django_db
def test_a_second_slot_keeps_its_place_through_an_asset_save(
    client: Client,
) -> None:
    """Enabled is [a, b, a]. Every asset save re-syncs the Default
    playlist with play_order, and an asset has one play_order however
    many slots it holds — the re-sync must see that the order already
    agrees and leave the second a third, not pull it up beside the
    first."""
    for name in ('a', 'b'):
        _make_asset(name)
    default = get_default_playlist()
    _items(
        client, action='add', ids='a', target_playlist_id=default.playlist_id
    )
    assert _ids(default) == ['a', 'b', 'a']
    assert [
        Asset.objects.get(asset_id=name).play_order for name in ('a', 'b')
    ] == [0, 1]

    renamed = Asset.objects.get(asset_id='b')
    renamed.name = 'renamed'
    renamed.save()
    Asset.objects.get(asset_id='a').save()
    _make_asset('c', play_order=2)

    assert _ids(default) == ['a', 'b', 'a', 'c']


@pytest.mark.django_db
def test_a_play_order_change_still_reorders_a_list_with_repeats(
    client: Client,
) -> None:
    """Leaving an agreeing order alone must not swallow a real
    reorder: an API client that moves b ahead of a by play_order
    still gets b first."""
    for name in ('a', 'b'):
        _make_asset(name)
    default = get_default_playlist()
    _items(
        client, action='add', ids='a', target_playlist_id=default.playlist_id
    )

    first = Asset.objects.get(asset_id='a')
    first.play_order = 5
    first.save()

    assert _ids(default)[0] == 'b'
    assert sorted(_ids(default)) == ['a', 'a', 'b']


# ---------------------------------------------------------------------------
# Shuffle: one button on Enabled and one on every playlist.


def _shuffle_url(playlist: Playlist) -> str:
    return reverse(
        'anthias_app:playlists_toggle_shuffle', args=[playlist.playlist_id]
    )


def _shuffle_button(markup: str) -> str:
    """The shuffle button in ``markup``: its tag, up to the ``>``."""
    start = markup.index('shuffle-toggle')
    return markup[
        markup.rindex('<button', 0, start) : markup.index('>', start)
    ]


@pytest.mark.django_db
def test_each_playlist_has_its_own_shuffle_switch(client: Client) -> None:
    """Pressing a playlist's button shuffles that playlist and no
    other list, the board shows the button lit, and the viewer is told
    to rebuild."""
    menus = _top_level('Menus')
    lobby = _top_level('Lobby')
    body = client.get(reverse('anthias_app:assets_table')).content.decode()
    assert 'aria-pressed="false"' in _shuffle_button(_card(body, menus))

    with mock.patch(
        'anthias_server.settings.ViewerPublisher.send_to_viewer'
    ) as send:
        response = _hx(client, _shuffle_url(menus), {'on': '1'})

    send.assert_called_once_with('reload')
    assert _toast(response)['message'] == '“Menus” plays in a random order'
    menus.refresh_from_db()
    lobby.refresh_from_db()
    assert (menus.shuffle, lobby.shuffle) == (True, False)
    body = response.content.decode()
    assert 'aria-pressed="true"' in _shuffle_button(_card(body, menus))
    assert 'aria-pressed="false"' in _shuffle_button(_card(body, lobby))
    enabled = _section(body, 'enabled-section')
    assert 'aria-pressed="false"' in _shuffle_button(enabled)
    # Its row in Enabled says so too.
    assert 'Its items play in a random order' in enabled


@pytest.mark.django_db
def test_shuffle_button_asks_for_a_state_so_a_double_click_is_safe(
    client: Client,
) -> None:
    menus = _top_level('Menus')

    _hx(client, _shuffle_url(menus), {'on': '1'})
    response = _hx(client, _shuffle_url(menus), {'on': '1'})
    menus.refresh_from_db()
    assert menus.shuffle is True
    # The lit button now asks for "off".
    card = _card(response.content.decode(), menus)
    form = card[: card.index('shuffle-toggle')]
    assert 'name="on" value="0"' in form[form.rindex('<form') :]

    response = _hx(client, _shuffle_url(menus), {'on': '0'})
    menus.refresh_from_db()
    assert menus.shuffle is False
    assert _toast(response)['message'] == '“Menus” plays in the order shown'

    # Without a state (a script, an old page) the switch flips.
    _hx(client, _shuffle_url(menus), {})
    menus.refresh_from_db()
    assert menus.shuffle is True


@pytest.mark.django_db
def test_a_sub_playlist_has_a_shuffle_switch_of_its_own(
    client: Client,
) -> None:
    menus = _top_level('Menus')
    specials = _sub(menus, 'Specials')

    response = _hx(client, _shuffle_url(specials), {'on': '1'})

    menus.refresh_from_db()
    specials.refresh_from_db()
    assert (menus.shuffle, specials.shuffle) == (False, True)
    card = _card(response.content.decode(), menus)
    inner = card[card.index(f'data-playlist-id="{specials.playlist_id}"') :]
    assert 'aria-pressed="false"' in _shuffle_button(card)
    assert 'aria-pressed="true"' in _shuffle_button(inner)


@pytest.mark.django_db
def test_enabled_shuffle_is_the_device_setting(
    client: Client, _isolated_settings_conf: None
) -> None:
    """Enabled's button and "Shuffle playlist" in Settings are one
    switch: the button writes the device setting, which is also what
    every API version reads, and no playlist's own switch moves."""
    from anthias_server.settings import settings

    default = get_default_playlist()
    menus = _top_level('Menus')
    assert settings['shuffle_playlist'] is False

    response = _hx(client, _shuffle_url(default), {'on': '1'})

    assert settings['shuffle_playlist'] is True
    settings.load()
    assert settings['shuffle_playlist'] is True
    default.refresh_from_db()
    menus.refresh_from_db()
    assert (default.shuffle, menus.shuffle) == (False, False)
    assert _toast(response)['message'] == 'Enabled plays in a random order'
    body = response.content.decode()
    enabled = _section(body, 'enabled-section')
    assert 'aria-pressed="true"' in _shuffle_button(enabled)
    assert 'in a random order. A playlist stays together.' in enabled
    assert 'aria-pressed="false"' in _shuffle_button(_card(body, menus))
    assert client.get('/api/v2/device_settings').json()['shuffle_playlist']

    response = _hx(client, _shuffle_url(default), {'on': '0'})
    assert settings['shuffle_playlist'] is False
    assert _toast(response)['message'] == 'Enabled plays in the order shown'
    enabled = _section(response.content.decode(), 'enabled-section')
    assert 'Plays on the screen, top to bottom.' in enabled


@pytest.mark.django_db
def test_playing_tab_marks_what_is_shuffled(client: Client) -> None:
    """The Playing tab edits nothing; it says which lists shuffle."""
    from anthias_server.settings import settings

    menus = _top_level('Menus', shuffle=True)
    _top_level('Lobby')
    _make_asset('a')

    body = client.get(reverse('anthias_app:playing_partial')).content.decode()
    assert body.count('aria-hidden="true"></i> shuffled') == 1
    assert 'Shuffle is on for Enabled' not in body
    assert menus.name in body

    with mock.patch.dict(settings, {'shuffle_playlist': True}):
        body = client.get(
            reverse('anthias_app:playing_partial')
        ).content.decode()
    assert 'Shuffle is on for Enabled' in body


@pytest.mark.django_db
def test_assets_page_uses_consistent_controls_and_mid_batch_drop_copy(
    client: Client,
) -> None:
    """Playlist active-hours pickers use the shared .weekday-picker
    pills, bulk-bar destination dropdowns use .app-select, the header
    action uses sentence case, and the mid-batch drop overlay reflects
    upload queueing rather than telling the operator to wait."""
    lobby = _top_level('Lobby')
    body = client.get(reverse('anthias_app:assets')).content.decode()

    card = _card(body, lobby)
    assert 'weekday-picker weekday-picker--compact' in card
    assert '<label class="weekday">' in card
    assert 'id="bulk-move-target" class="app-select"' in body
    assert 'id="bulk-add-target" class="app-select"' in body
    assert '<span>Add asset</span>' in body
    assert 'Drop to add to this upload' in body
    assert 'Upload already in progress' not in body
