"""Tests for the server-rendered /playlists/ page and its htmx write
endpoints (thin wrappers over the same model operations as the v2
API — these pin the form-side behaviour and the partial contract)."""

from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from anthias_server.app.models import (
    Asset,
    Playlist,
    PlaylistItem,
    get_default_playlist,
)


@pytest.fixture
def client() -> Client:
    return Client()


def _hx(client: Client, url: str, data: dict[str, Any]) -> Any:
    return client.post(url, data, headers={'HX-Request': 'true'})


def _make_asset(asset_id: str) -> Asset:
    now = timezone.now()
    return Asset.objects.create(
        asset_id=asset_id,
        name=asset_id,
        uri=f'https://example.com/{asset_id}.png',
        mimetype='image',
        duration=5,
        is_enabled=True,
        start_date=now - timedelta(days=1),
        end_date=now + timedelta(days=30),
    )


@pytest.mark.django_db
def test_playlists_page_shows_the_root_as_home(client: Client) -> None:
    response = client.get(reverse('anthias_app:playlists'))
    assert response.status_code == 200
    html = response.content.decode()
    assert '<h2>Home</h2>' in html
    assert 'Default' not in html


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
    assert not Playlist.objects.filter(name='Lobby loop').exists()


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

    _hx(
        client,
        reverse(
            'anthias_app:playlist_remove_item',
            args=[playlist.playlist_id, items[0].id],
        ),
        {},
    )
    assert list(playlist.items.values_list('asset_id', flat=True)) == ['a']
    # Removing an occurrence never deletes the asset.
    assert Asset.objects.filter(asset_id='b').exists()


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
            'play_time_from': '09:00',
            'play_time_to': '',
            'play_days': ['1'],
        },
    )
    playlist.refresh_from_db()
    assert playlist.play_time_from is None


@pytest.mark.django_db
def test_nested_playlist_renders_recursively(client: Client) -> None:
    asset = _make_asset('deep-asset')
    outer = Playlist.objects.create(name='OuterList')
    inner = Playlist.objects.create(name='InnerList')
    PlaylistItem.objects.create(
        playlist=outer, child_playlist=inner, position=0
    )
    PlaylistItem.objects.create(playlist=inner, asset=asset, position=0)

    response = client.get(reverse('anthias_app:playlists'))
    assert response.status_code == 200
    assert b'OuterList' in response.content
    assert b'InnerList' in response.content
    assert b'deep-asset' in response.content


@pytest.mark.django_db
def test_playlist_order_endpoint_reorders_items(client: Client) -> None:
    """The drag handler POSTs the tbody's item-id sequence as a comma
    CSV — same contract as the home page's assets_order."""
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
def test_created_playlist_lands_at_the_top(client: Client) -> None:
    """Create puts the new playlist first in the Default playlist, so
    its card is the first one under Default on the Playlists page (and
    the first Schedule row) instead of rendering below every existing
    item, and names it in HX-Trigger so the page can scroll to it."""
    import json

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
    assert items[0].child_playlist_id == newest.playlist_id
    assert items[1].child_playlist_id == older.playlist_id
    assert len(items) == 4

    triggers = json.loads(response.headers['HX-Trigger'])
    assert triggers['playlist-created'] == {'id': newest.playlist_id}
    assert triggers['toast']['kind'] == 'success'

    body = response.content.decode()
    assert f'data-playlist-id="{newest.playlist_id}"' in body
    assert body.index('>Newest<') < body.index('>Older<')


@pytest.mark.django_db
def test_create_without_a_name_announces_no_new_playlist(
    client: Client,
) -> None:
    import json

    response = _hx(client, reverse('anthias_app:playlists_create'), {})

    assert 'playlist-created' not in json.loads(response.headers['HX-Trigger'])


@pytest.mark.django_db
def test_created_playlist_is_a_schedule_row(client: Client) -> None:
    """A new playlist lands as a child item of the Default playlist —
    i.e. a row in the Schedule list — and renders on the home page."""
    _hx(
        client,
        reverse('anthias_app:playlists_create'),
        {'name': 'Lobby loop'},
    )
    playlist = Playlist.objects.get(name='Lobby loop')
    parent_item = playlist.parent_item
    assert parent_item is not None
    assert parent_item.playlist.is_default

    response = client.get(reverse('anthias_app:home'))
    assert response.status_code == 200
    assert b'Lobby loop' in response.content
    assert f'playlist:{playlist.playlist_id}'.encode() in response.content


@pytest.mark.django_db
def test_disabled_playlist_renders_in_inactive_section(
    client: Client,
) -> None:
    playlist = Playlist.objects.create(name='Off air', is_enabled=False)
    from anthias_server.app.models import append_playlist_to_default

    append_playlist_to_default(playlist)

    from anthias_server.app.page_context import assets as assets_context

    context = assets_context()
    active_names = [
        row['playlist'].name
        for row in context['active_rows']
        if row['kind'] == 'playlist'
    ]
    inactive_names = [
        row['playlist'].name
        for row in context['inactive_rows']
        if row['kind'] == 'playlist'
    ]
    assert 'Off air' not in active_names
    assert 'Off air' in inactive_names


@pytest.mark.django_db
def test_schedule_order_interleaves_assets_and_playlists(
    client: Client,
) -> None:
    """The home drag POSTs a mixed sequence; the Default playlist's
    items land in exactly that order and the viewer plays it."""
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
    from anthias_server.app.models import append_playlist_to_default

    playlist = Playlist.objects.create(name='p')
    append_playlist_to_default(playlist)
    response = _hx(
        client,
        reverse('anthias_app:playlists_toggle', args=[playlist.playlist_id]),
        {'return': 'schedule'},
    )
    assert response.status_code == 200
    assert b'id="asset-table"' in response.content
    playlist.refresh_from_db()
    assert playlist.is_enabled is False


@pytest.mark.django_db
def test_deleting_parent_rehomes_children_to_schedule(
    client: Client,
) -> None:
    from anthias_server.app.models import append_playlist_to_default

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
def test_playlist_schedule_lifecycle(client: Client) -> None:
    """The full operator journey from the Schedule tab: create a
    playlist, fill it with existing assets, schedule it for right now
    (it becomes an Active row and its occurrences play), push its
    window into the past and disable it (it stops and moves to
    Inactive), then delete it — the underlying assets must survive and
    keep playing through the Default playlist."""
    from anthias_server.app.page_context import assets as assets_context
    from anthias_server.app.playlist_eval import evaluate_playlist

    def playing_via(playlist_id: str) -> list[str]:
        active, _ = evaluate_playlist()
        return [
            occurrence.asset.asset_id
            for occurrence in active
            if any(p.playlist_id == playlist_id for p in occurrence.path)
        ]

    def schedule_rows(section: str) -> list[str]:
        return [
            row['playlist'].name
            for row in assets_context()[section]
            if row['kind'] == 'playlist'
        ]

    first, second = _make_asset('first'), _make_asset('second')

    # Create — the new playlist is a Schedule row (child of Default).
    _hx(
        client,
        reverse('anthias_app:playlists_create'),
        {'name': 'Lunch loop'},
    )
    playlist = Playlist.objects.get(name='Lunch loop')
    assert playlist.parent_item is not None
    assert playlist.parent_item.playlist.is_default

    for asset in (first, second):
        _hx(
            client,
            reverse(
                'anthias_app:playlist_add_asset',
                args=[playlist.playlist_id],
            ),
            {'asset_id': asset.asset_id},
        )

    # Schedule for now: every weekday, all day.
    local_now = timezone.localtime()
    all_days = [str(day) for day in range(1, 8)]
    response = _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'play_time_from': '',
            'play_time_to': '',
            'play_days': all_days,
            'return': 'schedule',
        },
    )
    assert response.status_code == 200
    playlist.refresh_from_db()
    assert playlist.admits()
    assert 'Lunch loop' in schedule_rows('active_rows')
    assert playing_via(playlist.playlist_id) == ['first', 'second']

    # Off-window — a day filter that excludes today stops playback...
    other_days = [
        str(day) for day in range(1, 8) if day != local_now.isoweekday()
    ]
    _hx(
        client,
        reverse('anthias_app:playlists_schedule', args=[playlist.playlist_id]),
        {
            'play_days': other_days,
            'return': 'schedule',
        },
    )
    playlist.refresh_from_db()
    assert not playlist.admits()
    assert playing_via(playlist.playlist_id) == []

    # ...and disabling moves the row to the Inactive section.
    _hx(
        client,
        reverse('anthias_app:playlists_toggle', args=[playlist.playlist_id]),
        {'return': 'schedule'},
    )
    playlist.refresh_from_db()
    assert playlist.is_enabled is False
    assert 'Lunch loop' not in schedule_rows('active_rows')
    assert 'Lunch loop' in schedule_rows('inactive_rows')

    # Delete — the playlist and its items go; the assets stay and keep
    # playing through the Default playlist.
    _hx(
        client,
        reverse('anthias_app:playlists_delete', args=[playlist.playlist_id]),
        {'return': 'schedule'},
    )
    assert not Playlist.objects.filter(
        playlist_id=playlist.playlist_id
    ).exists()
    assert not PlaylistItem.objects.filter(
        playlist_id=playlist.playlist_id
    ).exists()
    assert Asset.objects.filter(asset_id__in=['first', 'second']).count() == 2
    active, _ = evaluate_playlist()
    assert {'first', 'second'} <= {o.asset.asset_id for o in active}


# ---------------------------------------------------------------------------
# The outline (a nested playlist appears once, as a row of its parent)
# and the items endpoint behind drag and drop and the bulk bar.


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
def test_nested_playlist_is_listed_once_in_its_place(client: Client) -> None:
    _make_asset('first')
    _make_asset('last')
    inner = Playlist.objects.create(name='InnerList')
    default = get_default_playlist()
    PlaylistItem.objects.filter(asset_id='first').update(position=0)
    PlaylistItem.objects.create(
        playlist=default, child_playlist=inner, position=1
    )
    PlaylistItem.objects.filter(asset_id='last').update(position=2)

    html = client.get(reverse('anthias_app:playlists')).content.decode()

    title = 'class="playlist-row__title">'
    assert html.count('InnerList</h2>') == 1
    assert (
        html.index(f'{title}first</span>')
        < html.index('InnerList</h2>')
        < html.index(f'{title}last</span>')
    )


@pytest.mark.django_db
def test_disabled_rows_can_be_selected_and_dragged(client: Client) -> None:
    asset = _make_asset('paused')
    asset.is_enabled = False
    asset.save()
    item = _item(get_default_playlist(), 'paused')

    html = client.get(reverse('anthias_app:playlists')).content.decode()

    row = html[html.index(f'data-item-id="{item.id}"') :]
    row = row[: row.index('</li>')]
    assert 'data-drag-handle' in row
    assert f'data-select-item="{item.id}"' in row
    assert 'Disabled' in row


@pytest.mark.django_db
def test_move_puts_rows_before_a_row_of_another_playlist(
    client: Client,
) -> None:
    for name in ('a', 'b', 'c', 'x', 'y'):
        _make_asset(name)
    default = get_default_playlist()
    target = Playlist.objects.create(name='Target')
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
    assert _ids(target) == ['x', 'c', 'a', 'y']
    assert _ids(default) == ['b']


@pytest.mark.django_db
def test_move_inside_home_survives_the_next_asset_save(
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

    # Any asset save re-sorts Home by play_order; the move has to have
    # written that field too.
    Asset.objects.get(asset_id='b').save()
    assert _ids(default) == ['c', 'a', 'b']


@pytest.mark.django_db
def test_copy_adds_an_occurrence_and_keeps_the_original(
    client: Client,
) -> None:
    _make_asset('a')
    default = get_default_playlist()
    target = Playlist.objects.create(name='Target')

    _items(
        client,
        action='copy',
        item_ids=str(_item(default, 'a').id),
        target_playlist_id=target.playlist_id,
    )

    assert _ids(default) == ['a']
    assert _ids(target) == ['a']
    assert Asset.objects.count() == 1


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
def test_enable_disable_and_remove_act_on_the_selection(
    client: Client,
) -> None:
    for name in ('a', 'b', 'c'):
        _make_asset(name)
    default = get_default_playlist()
    picked = f'{_item(default, "a").id},{_item(default, "b").id}'

    _items(client, action='disable', item_ids=picked)
    assert [
        Asset.objects.get(asset_id=n).is_enabled for n in ('a', 'b', 'c')
    ] == [False, False, True]

    _items(client, action='enable', item_ids=picked)
    assert Asset.objects.filter(is_enabled=True).count() == 3

    _items(client, action='remove', item_ids=picked)
    assert _ids(default) == ['c']
    assert Asset.objects.count() == 3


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
def test_schedule_nests_playlist_content_under_its_row() -> None:
    from anthias_server.app.page_context import assets as assets_context

    lunch, specials = _nested_schedule()
    context = assets_context()

    # Assets that live only inside a playlist are not repeated as
    # loose top-level rows.
    top_level = [
        row['asset'].asset_id if row['kind'] == 'asset' else 'playlist'
        for row in context['active_rows']
    ]
    assert sorted(top_level) == ['logo', 'playlist']

    lunch_row = next(
        row for row in context['active_rows'] if row['kind'] == 'playlist'
    )
    children = [
        (
            child['kind'],
            (
                child['asset'].asset_id
                if child['kind'] == 'asset'
                else child['playlist'].name
            ),
            child['depth'],
            child['ancestors'],
        )
        for child in lunch_row['children']
    ]
    assert children == [
        ('asset', 'soup', 1, [lunch.playlist_id]),
        ('playlist', 'Specials', 1, [lunch.playlist_id]),
        ('asset', 'fish', 2, [lunch.playlist_id, specials.playlist_id]),
    ]

    scope = context['playlist_scope']
    assert scope['tree'][lunch.playlist_id] == {
        'assets': ['soup', 'fish'],
        'playlists': [specials.playlist_id],
    }
    assert set(scope['active']) == {lunch.playlist_id, specials.playlist_id}
    assert scope['inactive'] == []


@pytest.mark.django_db
def test_schedule_dims_rows_under_a_disabled_playlist() -> None:
    from anthias_server.app.page_context import assets as assets_context

    lunch, _specials = _nested_schedule()
    lunch.is_enabled = False
    lunch.save()

    context = assets_context()
    lunch_row = next(
        row for row in context['inactive_rows'] if row['kind'] == 'playlist'
    )
    assert all(child['dimmed'] for child in lunch_row['children'])
    assert context['playlist_scope']['inactive'] == [lunch.playlist_id]


@pytest.mark.django_db
def test_schedule_table_renders_nested_rows(client: Client) -> None:
    lunch, specials = _nested_schedule()
    body = client.get(reverse('anthias_app:assets_table')).content.decode()

    assert f"toggleExpand('{lunch.playlist_id}')" in body
    assert f"togglePlaylistSelect('{lunch.playlist_id}')" in body
    # The deepest row waits on both playlists above it.
    assert (
        f'allExpanded([&quot;{lunch.playlist_id}&quot;,'
        f'&quot;{specials.playlist_id}&quot;])'
    ) in body
    assert 'style="--nest-depth: 2"' in body
    assert 'syncPlaylistScope({&quot;active&quot;' in body
    assert body.count('data-nested="true"') == 3


@pytest.mark.django_db
def test_bulk_enable_reaches_a_playlist_and_its_children(
    client: Client,
) -> None:
    """Select All then Enable on a switched-off playlist: the client
    sends the playlist, its nested playlist and their assets, and all
    of them come back on — not just the top-level row."""
    lunch, specials = _nested_schedule()
    Playlist.objects.filter(
        playlist_id__in=[lunch.playlist_id, specials.playlist_id]
    ).update(is_enabled=False)
    Asset.objects.filter(asset_id__in=['soup', 'fish']).update(
        is_enabled=False
    )

    response = _hx(
        client,
        reverse('anthias_app:assets_bulk_action'),
        {
            'action': 'enable',
            'ids': 'soup,fish',
            'playlist_ids': f'{lunch.playlist_id},{specials.playlist_id}',
        },
    )
    assert response.status_code == 200
    assert '2 assets and 2 playlists enabled' in response.headers['HX-Trigger']
    assert Playlist.objects.filter(is_enabled=False).count() == 0
    assert Asset.objects.filter(is_enabled=False).count() == 0


@pytest.mark.django_db
def test_bulk_disable_playlists_only_and_never_the_default(
    client: Client,
) -> None:
    lunch, _specials = _nested_schedule()
    default = get_default_playlist()

    response = _hx(
        client,
        reverse('anthias_app:assets_bulk_action'),
        {
            'action': 'disable',
            'ids': '',
            'playlist_ids': f'{lunch.playlist_id},{default.playlist_id}',
        },
    )
    assert response.status_code == 200
    assert '1 playlist disabled' in response.headers['HX-Trigger']
    lunch.refresh_from_db()
    default.refresh_from_db()
    assert lunch.is_enabled is False
    assert default.is_enabled is True
    assert Asset.objects.filter(is_enabled=False).count() == 0
