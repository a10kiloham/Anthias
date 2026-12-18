// Playlist rows in the Schedule table: tree selection, section
// select-all and expand/collapse. Run with
// `bun test src/anthias_server/app/static/src/home-playlists.test.ts`.

import { beforeEach, describe, expect, test } from 'bun:test'

import './home'

// Lunch holds two assets and a nested playlist (Specials) with one
// more; Lunch is disabled, Specials enabled.
const scope = {
  active: ['specials'],
  inactive: ['lunch'],
  tree: {
    lunch: { assets: ['soup', 'salad', 'fish'], playlists: ['specials'] },
    specials: { assets: ['fish'], playlists: [] },
  },
}

function app() {
  const component = window.homeApp()
  component.syncVisibleIds(['fish', 'logo'], ['soup', 'salad'])
  component.syncPlaylistScope(scope)
  return component
}

beforeEach(() => {
  window.sessionStorage.clear()
})

describe('playlist selection', () => {
  test('ticking a playlist ticks everything inside it', () => {
    const component = app()
    component.togglePlaylistSelect('lunch')
    expect(component.selectedPlaylists.sort()).toEqual(['lunch', 'specials'])
    expect(component.selectedIds.sort()).toEqual(['fish', 'salad', 'soup'])
    expect(component.selectionLabel()).toBe('3 assets, 2 playlists')
  })

  test('unticking a playlist clears its contents again', () => {
    const component = app()
    component.toggleSelect('logo')
    component.togglePlaylistSelect('lunch')
    component.togglePlaylistSelect('lunch')
    expect(component.selectedPlaylists).toEqual([])
    expect(component.selectedIds).toEqual(['logo'])
  })

  test('a child can be unticked on its own', () => {
    const component = app()
    component.togglePlaylistSelect('lunch')
    component.toggleSelect('soup')
    expect(component.isPlaylistSelected('lunch')).toBe(true)
    expect(component.selectedIds.sort()).toEqual(['fish', 'salad'])
  })

  test('select-all inactive takes disabled assets and playlists', () => {
    const component = app()
    expect(component.sectionAllSelected('inactive')).toBe(false)
    component.toggleSection('inactive', true)
    expect(component.selectedIds.sort()).toEqual(['salad', 'soup'])
    expect(component.selectedPlaylists).toEqual(['lunch'])
    expect(component.sectionAllSelected('inactive')).toBe(true)
    expect(component.sectionSomeSelected('active')).toBe(false)
    component.toggleSection('inactive', false)
    expect(component.selectionCount()).toBe(0)
  })

  test('a playlist that left the page is pruned from the selection', () => {
    const component = app()
    component.togglePlaylistSelect('lunch')
    component.syncPlaylistScope({
      active: ['specials'],
      inactive: [],
      tree: { specials: { assets: ['fish'], playlists: [] } },
    })
    expect(component.selectedPlaylists).toEqual(['specials'])
  })
})

describe('playlist expansion', () => {
  test('a nested row shows only while every playlist above is open', () => {
    const component = app()
    expect(component.allExpanded(['lunch'])).toBe(false)
    component.toggleExpand('lunch')
    expect(component.allExpanded(['lunch'])).toBe(true)
    expect(component.allExpanded(['lunch', 'specials'])).toBe(false)
    component.toggleExpand('specials')
    expect(component.allExpanded(['lunch', 'specials'])).toBe(true)
    component.toggleExpand('lunch')
    expect(component.allExpanded(['lunch', 'specials'])).toBe(false)
  })

  test('open rows survive a full page load', () => {
    app().toggleExpand('lunch')
    expect(app().isExpanded('lunch')).toBe(true)
  })
})
