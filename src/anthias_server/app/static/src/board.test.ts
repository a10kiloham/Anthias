// The Assets tab's tables: what a drop means, the ticked rows that
// drive the bulk bar, and the requests the bar and the keyboard send.
// Run with `bun test src/anthias_server/app/static/src/board.test.ts`.
//
// Pointer drags are not exercised here (happy-dom has no layout, so
// elementFromPoint cannot find a row); tests/test_app.py drags real
// rows in a browser.

import { afterEach, beforeEach, describe, expect, test } from 'bun:test'

import './home'
import {
  assetBoardIdle,
  boardBulk,
  bootBoard,
  clearBoardSelection,
  dropAction,
  planLibraryOrder,
  playlistCard,
  resetBoardState,
  syncSelection,
  type DragSource,
} from './board'

interface Posted {
  url: string
  values: Record<string, string>
}

let posted: Posted[] = []
let published: { items: string[]; assets: string[] }[] = []

function onSelection(event: Event): void {
  published.push(
    (event as CustomEvent<{ items: string[]; assets: string[] }>).detail,
  )
}

// Enabled holds two asset slots and the Lunch playlist; Lunch's card
// (same item id as its Enabled row) holds one slot; the library has
// three assets.
const BOARD = `
<div id="asset-table" data-items-url="/playlists/items/"
     data-library-order-url="/assets/library-order/" data-enabled-id="default">
  <section id="enabled-section" class="board-section">
    <header data-drop-into="default">
      <input type="checkbox" data-select-all="enabled">
    </header>
    <ul class="playlist-items" data-playlist-id="default" data-list="enabled">
      <li class="playlist-row" data-item-id="1" data-kind="asset" data-asset-id="soup">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-item="1">
        <span class="playlist-row__title">Soup</span>
      </li>
      <li class="playlist-row" data-item-id="2" data-kind="asset" data-asset-id="fish">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-item="2">
        <span class="playlist-row__title">Fish</span>
      </li>
      <li class="playlist-row" data-item-id="3" data-kind="playlist" data-playlist="lunch">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-item="3">
        <span class="playlist-row__title">Lunch</span>
      </li>
    </ul>
  </section>
  <section id="playlists" class="board-section">
    <ul class="playlist-items" data-list="playlists">
      <li class="playlist-row" data-item-id="3" data-kind="playlist" data-card="true">
        <ul class="playlist-items" data-playlist-id="lunch">
          <li class="playlist-row" data-item-id="4" data-kind="asset" data-asset-id="soup">
            <button data-drag-handle></button>
            <input type="checkbox" data-select-item="4">
            <span class="playlist-row__title">Soup</span>
          </li>
        </ul>
      </li>
    </ul>
  </section>
  <section id="library-section" class="board-section">
    <header><input type="checkbox" data-select-all="library"></header>
    <ul class="playlist-items" data-list="library">
      <li class="playlist-row" data-kind="library" data-asset-id="soup">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-asset="soup">
        <span class="playlist-row__title"><input type="text" name="name"></span>
      </li>
      <li class="playlist-row" data-kind="library" data-asset-id="fish">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-asset="fish">
      </li>
      <li class="playlist-row" data-kind="library" data-asset-id="salad">
        <button data-drag-handle></button>
        <input type="checkbox" data-select-asset="salad">
      </li>
    </ul>
  </section>
</div>`

function box(selector: string): HTMLInputElement {
  const el = document.querySelector<HTMLInputElement>(selector)
  if (!el) throw new Error(`no ${selector}`)
  return el
}

function last(): { items: string[]; assets: string[] } {
  return published[published.length - 1]
}

beforeEach(() => {
  window.sessionStorage.clear()
  resetBoardState()
  document.body.innerHTML = BOARD
  posted = []
  published = []
  ;(window as unknown as { htmx: unknown }).htmx = {
    ajax: (
      _verb: string,
      url: string,
      context: { values: Record<string, string> },
    ) => {
      posted.push({ url, values: context.values })
      return Promise.resolve()
    },
  }
  window.addEventListener('board-selection', onSelection)
  bootBoard()
  syncSelection()
})

afterEach(() => {
  window.removeEventListener('board-selection', onSelection)
})

describe('what a drop means', () => {
  const slot: DragSource = {
    kind: 'items',
    hasAssetSlot: true,
    hasPlaylist: false,
    fromCard: false,
  }
  const subPlaylist: DragSource = { ...slot, hasAssetSlot: false, hasPlaylist: true }
  const card: DragSource = { ...subPlaylist, fromCard: true }
  const library: DragSource = { ...slot, kind: 'assets', hasAssetSlot: false }

  test('a library row adds a slot to a list and reorders the library', () => {
    expect(dropAction(library, { type: 'list', playlistId: 'p' })).toBe('add')
    expect(dropAction(library, { type: 'library' })).toBe('library-order')
    expect(dropAction(library, { type: 'playlists' })).toBeNull()
  })

  test('a slot moves between lists and is removed over All assets', () => {
    expect(dropAction(slot, { type: 'list', playlistId: 'p' })).toBe('place')
    expect(dropAction(slot, { type: 'library' })).toBe('remove')
    expect(dropAction(slot, { type: 'playlists' })).toBeNull()
  })

  test('a sub-playlist dropped on Playlists becomes top-level', () => {
    expect(dropAction(subPlaylist, { type: 'playlists' })).toBe('remove')
    // A playlist is not a file: All assets is not somewhere it can go.
    expect(dropAction(subPlaylist, { type: 'library' })).toBeNull()
  })

  test('a card dropped back on Playlists does nothing', () => {
    // Letting go over the section the card came from is a change of
    // mind. It must not switch the playlist off.
    expect(dropAction(card, { type: 'playlists' })).toBeNull()
    expect(dropAction(card, { type: 'list', playlistId: 'p' })).toBe('place')
  })
})

describe('library order', () => {
  test('rows land before the target, keeping their own order', () => {
    expect(planLibraryOrder(['a', 'b', 'c', 'd'], ['d', 'b'], 'a')).toEqual([
      'b',
      'd',
      'a',
      'c',
    ])
  })

  test('no target means the end', () => {
    expect(planLibraryOrder(['a', 'b', 'c'], ['a'], null)).toEqual([
      'b',
      'c',
      'a',
    ])
  })

  test('a target that is itself being moved falls back to the end', () => {
    expect(planLibraryOrder(['a', 'b', 'c'], ['b'], 'b')).toEqual([
      'a',
      'c',
      'b',
    ])
  })
})

describe('ticking rows', () => {
  test('a ticked slot is published in page order', () => {
    box('[data-select-item="2"]').click()
    box('[data-select-item="1"]').click()
    expect(last()).toEqual({ items: ['1', '2'], assets: [] })
    expect(
      document
        .querySelector('li[data-item-id="1"]')
        ?.classList.contains('is-selected'),
    ).toBe(true)
  })

  test('ticking a library row clears ticked slots, and the reverse', () => {
    box('[data-select-item="1"]').click()
    box('[data-select-asset="fish"]').click()
    expect(last()).toEqual({ items: [], assets: ['fish'] })
    expect(box('[data-select-item="1"]').checked).toBe(false)

    box('[data-select-item="2"]').click()
    expect(last()).toEqual({ items: ['2'], assets: [] })
    expect(box('[data-select-asset="fish"]').checked).toBe(false)
  })

  test('select-all takes the section, not rows inside a playlist', () => {
    box('[data-select-all="enabled"]').click()
    expect(last().items).toEqual(['1', '2', '3'])
    box('[data-select-all="enabled"]').click()
    expect(last().items).toEqual([])
  })

  test('select-all shows a partial selection as indeterminate', () => {
    box('[data-select-asset="soup"]').click()
    const all = box('[data-select-all="library"]')
    expect(all.checked).toBe(false)
    expect(all.indeterminate).toBe(true)
    box('[data-select-asset="fish"]').click()
    box('[data-select-asset="salad"]').click()
    expect(all.checked).toBe(true)
    expect(all.indeterminate).toBe(false)
  })

  test("a playlist's card is never a selected row", () => {
    // The card and the playlist's row in Enabled share one slot id.
    box('[data-select-item="3"]').click()
    expect(last().items).toEqual(['3'])
    expect(
      document
        .querySelector('li[data-card="true"]')
        ?.classList.contains('is-selected'),
    ).toBe(false)
  })

  test('shift-click ticks the rows in between', () => {
    box('[data-select-asset="soup"]').click()
    // A dispatched click ticks the box itself, as a real one does.
    box('[data-select-asset="salad"]').dispatchEvent(
      new MouseEvent('click', { bubbles: true, shiftKey: true }),
    )
    expect(last().assets).toEqual(['soup', 'fish', 'salad'])
  })

  test('the ticks survive a swap, minus rows that are gone', () => {
    box('[data-select-item="1"]').click()
    box('[data-select-item="2"]').click()
    // A swap replaces the markup: every checkbox comes back unticked
    // and row 2 has been removed by someone else.
    document.body.innerHTML = BOARD
    document.querySelector('li[data-item-id="2"]')?.remove()
    syncSelection()
    expect(box('[data-select-item="1"]').checked).toBe(true)
    expect(last().items).toEqual(['1'])
  })

  test('clearing unticks everything', () => {
    box('[data-select-asset="soup"]').click()
    clearBoardSelection()
    expect(last()).toEqual({ items: [], assets: [] })
    expect(box('[data-select-asset="soup"]').checked).toBe(false)
  })
})

describe('the bulk bar', () => {
  test('Add to posts the ticked assets and the chosen list', () => {
    box('[data-select-asset="salad"]').click()
    box('[data-select-asset="soup"]').click()
    boardBulk('add', 'lunch')
    expect(posted).toHaveLength(1)
    expect(posted[0].url).toBe('/playlists/items/')
    expect(posted[0].values).toMatchObject({
      action: 'add',
      ids: 'soup,salad',
      target_playlist_id: 'lunch',
    })
    expect(last()).toEqual({ items: [], assets: [] })
  })

  test('Remove posts the ticked slots', () => {
    box('[data-select-item="4"]').click()
    box('[data-select-item="1"]').click()
    boardBulk('remove')
    expect(posted[0].values).toMatchObject({
      action: 'remove',
      item_ids: '1,4',
    })
  })

  test('Move needs somewhere to go', () => {
    box('[data-select-item="1"]').click()
    boardBulk('move', '')
    expect(posted).toHaveLength(0)
    boardBulk('move', 'lunch')
    expect(posted[0].values).toMatchObject({
      action: 'move',
      item_ids: '1',
      target_playlist_id: 'lunch',
    })
  })

  test('nothing ticked sends nothing', () => {
    boardBulk('remove')
    boardBulk('add', 'default')
    expect(posted).toHaveLength(0)
  })
})

describe('arrow keys on a handle', () => {
  function press(row: string, key: string): void {
    document
      .querySelector(`${row} [data-drag-handle]`)
      ?.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
  }

  test('a slot moves one place down inside its list', () => {
    press('li[data-item-id="1"]', 'ArrowDown')
    expect(posted[0].values).toMatchObject({
      action: 'move',
      item_ids: '1',
      target_playlist_id: 'default',
      before_item_id: '3',
    })
  })

  test('the first row cannot move up', () => {
    press('li[data-item-id="1"]', 'ArrowUp')
    expect(posted).toHaveLength(0)
  })

  test('a library row rearranges the library', () => {
    press('li[data-kind="library"][data-asset-id="salad"]', 'ArrowUp')
    expect(posted[0].url).toBe('/assets/library-order/')
    expect(posted[0].values.ids).toBe('soup,salad,fish')
  })

  test("a card's handle is for dragging only", () => {
    const card = document.querySelector('li[data-card="true"]')
    const handle = document.createElement('button')
    handle.setAttribute('data-drag-handle', '')
    card?.prepend(handle)
    handle.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }),
    )
    expect(posted).toHaveLength(0)
  })
})

describe('open playlists', () => {
  function watched(id: string) {
    const component = playlistCard(id, false)
    let onChange: (value: boolean) => void = () => {}
    component.init.call(
      Object.assign(component, {
        $watch: (_key: string, cb: (value: boolean) => void) => {
          onChange = cb
        },
      }),
    )
    return { component, set: (value: boolean) => onChange(value) }
  }

  test('a playlist starts closed and stays open once opened', () => {
    const first = watched('lunch')
    expect(first.component.open).toBe(false)
    first.set(true)
    // The swap tears the component down; the next one reads the state.
    expect(playlistCard('lunch', false).open).toBe(true)
    expect(playlistCard('dinner', false).open).toBe(false)
  })

  test('closing it again is remembered too', () => {
    const card = watched('lunch')
    card.set(true)
    card.set(false)
    expect(playlistCard('lunch', false).open).toBe(false)
  })
})

describe('the background poll', () => {
  test('waits while a value is being typed in the tables', () => {
    expect(assetBoardIdle()).toBe(true)
    box('input[name="name"]').focus()
    expect(assetBoardIdle()).toBe(false)
  })

  test('is not held up by a ticked checkbox', () => {
    box('[data-select-item="1"]').click()
    box('[data-select-item="1"]').focus()
    expect(assetBoardIdle()).toBe(true)
  })
})

describe('the page component', () => {
  test('mirrors the ticked rows for the bulk bar', () => {
    const component = window.homeApp()
    component.onBoardSelection(
      new CustomEvent('board-selection', {
        detail: { items: ['1', '2'], assets: [] },
      }),
    )
    expect(component.selectionCount()).toBe(2)
    expect(component.selectionLabel()).toBe('2 rows')
    component.onBoardSelection(
      new CustomEvent('board-selection', {
        detail: { items: [], assets: ['soup'] },
      }),
    )
    expect(component.selectionLabel()).toBe('1 asset')
  })

  test('offers Enabled first and keeps a still-valid choice', () => {
    const component = window.homeApp()
    const targets = [
      { playlist_id: 'default', label: 'Enabled', depth: 0 },
      { playlist_id: 'lunch', label: 'Lunch', depth: 0 },
    ]
    component.syncTargets(targets)
    expect(component.bulkTarget).toBe('default')
    component.bulkTarget = 'lunch'
    component.syncTargets(targets)
    expect(component.bulkTarget).toBe('lunch')
    // The chosen playlist was deleted: fall back to Enabled.
    component.syncTargets(targets.slice(0, 1))
    expect(component.bulkTarget).toBe('default')
  })

  test('the library search matches on the lower-cased name', () => {
    const component = window.homeApp()
    expect(component.libraryMatches('lake loop')).toBe(true)
    component.libraryQuery = ' LAKE '
    expect(component.libraryMatches('lake loop')).toBe(true)
    expect(component.libraryMatches('menu promo')).toBe(false)
    expect(component.libraryMatches(undefined)).toBe(false)
  })

  test('delete asks with where the asset is still used', () => {
    const component = window.homeApp()
    component.openDelete('soup', 'Soup', 'Enabled ×2, Lunch')
    expect(component.pendingDeleteUses).toBe('Enabled ×2, Lunch')
    component.openDelete('fish', 'Fish')
    expect(component.pendingDeleteUses).toBe('')
  })
})
