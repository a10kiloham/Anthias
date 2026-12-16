// The /playlists page: one outline of playlists (the root is Home, a
// nested playlist is a row of its parent), with a selection that
// drives the bulk bar and a drag that moves rows inside a playlist or
// into another one.
//
// Vanilla pointer events, as in home.ts (see the rationale there for
// why not SortableJS). Every change is one POST to the items endpoint
// (data-items-url on #playlist-tree), which answers with the redrawn
// tree; the server re-validates nesting, so the page never has to
// know the rules.

// ---------------------------------------------------------------------------
// State that has to outlive a swap.
//
// The tree is swapped wholesale (hx-swap="outerHTML") by the 10 s
// background poll and after every write, which tears down the Alpine
// components and the checkboxes with them. What the operator opened
// and what they selected therefore live in this module.

const TOGGLED_KEY = 'anthias.playlists.toggled'

function loadToggled(): Set<string> {
  try {
    const raw = window.sessionStorage.getItem(TOGGLED_KEY)
    return new Set<string>(raw ? (JSON.parse(raw) as string[]) : [])
  } catch {
    return new Set<string>()
  }
}

// Playlists whose open state differs from its default (Home starts
// open, every other playlist starts closed).
const toggled = loadToggled()
const selected = new Set<string>()
let lastChecked: string | null = null
let dragging = false
let refocusItem: string | null = null

function saveToggled(): void {
  try {
    window.sessionStorage.setItem(TOGGLED_KEY, JSON.stringify([...toggled]))
  } catch {
    // Private mode or a full store: the state just lasts until reload.
  }
}

interface PlaylistCardData {
  open: boolean
  scheduleOpen: boolean
  addOpen: boolean
  q: string
  sel: number
  init(): void
}

function playlistCard(
  playlistId: string,
  startOpen: boolean,
): PlaylistCardData {
  return {
    open: startOpen !== toggled.has(playlistId),
    scheduleOpen: false,
    addOpen: false,
    q: '',
    sel: 0,
    init(
      this: PlaylistCardData & {
        $watch: (key: string, cb: (value: boolean) => void) => void
      },
    ) {
      this.$watch('open', (value) => {
        if (value === startOpen) {
          toggled.delete(playlistId)
        } else {
          toggled.add(playlistId)
        }
        saveToggled()
      })
    },
  }
}

function tree(): HTMLElement | null {
  return document.getElementById('playlist-tree')
}

// Gate for the background poll (the `[window.playlistTreeIdle()]`
// condition on #playlist-tree's hx-trigger): skip the refresh while
// the operator is working in the tree. A drag, a selection, focus
// inside the tree or an open schedule/add panel all mean a swap would
// pull the page from under them. Event-driven refreshes
// (refresh-assets) are not gated.
function playlistTreeIdle(): boolean {
  const root = tree()
  if (!root) return true
  if (dragging || selected.size > 0) return false
  const active = document.activeElement
  if (active && active !== document.body && root.contains(active)) {
    return false
  }
  const panels = root.querySelectorAll<HTMLElement>('.playlist-card__panel')
  // offsetParent is null while an x-show has the panel display:none.
  return !Array.from(panels).some((panel) => panel.offsetParent !== null)
}

declare global {
  interface Window {
    playlistCard: (playlistId: string, startOpen: boolean) => PlaylistCardData
    playlistTreeIdle: () => boolean
  }
}

window.playlistCard = playlistCard
window.playlistTreeIdle = playlistTreeIdle

function csrfToken(): string {
  const fromForm = document.querySelector<HTMLInputElement>(
    'input[name=csrfmiddlewaretoken]',
  )
  if (fromForm) return fromForm.value
  const cookieMatch = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/)
  return cookieMatch ? decodeURIComponent(cookieMatch[1]) : ''
}

type HtmxLike = {
  ajax: (
    verb: string,
    url: string,
    context: { target: string; swap: string; values: Record<string, string> },
  ) => Promise<void>
}

function postItems(values: Record<string, string>): void {
  const url = tree()?.dataset.itemsUrl
  if (!url) return
  void (window as unknown as { htmx: HtmxLike }).htmx.ajax('POST', url, {
    target: '#playlist-tree',
    swap: 'outerHTML',
    values: { ...values, csrfmiddlewaretoken: csrfToken() },
  })
}

// ---------------------------------------------------------------------------
// Rows.

function rowOf(el: Element | null): HTMLElement | null {
  return el ? el.closest<HTMLElement>('li.playlist-row') : null
}

function rows(): HTMLElement[] {
  const root = tree()
  return root
    ? Array.from(root.querySelectorAll<HTMLElement>('li.playlist-row'))
    : []
}

function itemId(row: HTMLElement): string {
  return row.dataset.itemId ?? ''
}

// The checkbox that selects this row, not one of a row nested in it.
function checkboxOf(row: HTMLElement): HTMLInputElement | null {
  return row.querySelector<HTMLInputElement>(
    `input[data-select-item="${itemId(row)}"]`,
  )
}

function siblingRows(list: Element): HTMLElement[] {
  return Array.from(list.children).filter(
    (el): el is HTMLElement =>
      el instanceof HTMLElement && el.matches('li.playlist-row'),
  )
}

// ---------------------------------------------------------------------------
// Selection and the bulk bar.

function syncSelection(): void {
  const present = new Set<string>()
  for (const row of rows()) {
    const id = itemId(row)
    present.add(id)
    const on = selected.has(id)
    row.classList.toggle('is-selected', on)
    const box = checkboxOf(row)
    if (box) box.checked = on
  }
  for (const id of [...selected]) {
    if (!present.has(id)) selected.delete(id)
  }
  const bar = document.getElementById('playlist-bulk')
  if (!bar) return
  bar.hidden = selected.size === 0
  const count = bar.querySelector('.playlist-bulk__count')
  if (count) count.textContent = `${selected.size} selected`
}

function selectedInOrder(): string[] {
  return rows()
    .map(itemId)
    .filter((id) => selected.has(id))
}

function onCheckboxClick(ev: MouseEvent): void {
  const box = ev.target
  if (!(box instanceof HTMLInputElement) || !box.dataset.selectItem) return
  const id = box.dataset.selectItem
  const row = rowOf(box)
  if (ev.shiftKey && lastChecked && row && row.parentElement) {
    // Shift-click extends from the last ticked row to this one, when
    // both sit in the same playlist.
    const siblings = siblingRows(row.parentElement)
    const from = siblings.findIndex((r) => itemId(r) === lastChecked)
    const to = siblings.indexOf(row)
    if (from !== -1 && to !== -1) {
      const [lo, hi] = from < to ? [from, to] : [to, from]
      for (const r of siblings.slice(lo, hi + 1)) {
        if (box.checked) selected.add(itemId(r))
        else selected.delete(itemId(r))
      }
    }
  }
  if (box.checked) selected.add(id)
  else selected.delete(id)
  lastChecked = id
  syncSelection()
}

function selectAllSiblings(): void {
  for (const row of rows()) {
    if (!selected.has(itemId(row)) || !row.parentElement) continue
    for (const sibling of siblingRows(row.parentElement)) {
      selected.add(itemId(sibling))
    }
  }
  syncSelection()
}

function onBulkClick(ev: MouseEvent): void {
  const button = (ev.target as Element).closest<HTMLElement>('[data-bulk]')
  if (!button) return
  const action = button.dataset.bulk ?? ''
  if (action === 'clear') {
    selected.clear()
    syncSelection()
    return
  }
  if (action === 'all') {
    selectAllSiblings()
    return
  }
  const ids = selectedInOrder()
  if (!ids.length) return
  const values: Record<string, string> = { action, item_ids: ids.join(',') }
  if (action === 'move' || action === 'copy') {
    const target = document.getElementById('playlist-bulk-target')
    if (!(target instanceof HTMLSelectElement) || !target.value) return
    values.target_playlist_id = target.value
  }
  if (
    action === 'remove' &&
    !window.confirm(
      `Remove ${ids.length} selected item${ids.length === 1 ? '' : 's'} ` +
        'from their playlists? The files are kept.',
    )
  ) {
    return
  }
  postItems(values)
}

// ---------------------------------------------------------------------------
// Drag and drop.
//
// A drag starts on a row's handle. It carries that row, or the whole
// selection when the row is part of it. The drop point is a place in
// a list (before a row, or the end) or a playlist's header (the end
// of that playlist). Holding Alt or Ctrl at the drop copies.

interface DropPoint {
  playlistId: string
  beforeId: string | null
  // Where to draw: a line across `box` at `y`, or the header itself.
  into: HTMLElement | null
  box: DOMRect | null
  y: number
}

const DRAG_THRESHOLD = 4
const EDGE = 64
const HOVER_OPEN_MS = 700

let dragRows: HTMLElement[] = []
let dragPointer = -1
let dragStart = { x: 0, y: 0 }
let dragPoint: DropPoint | null = null
let dragGhost: HTMLElement | null = null
let dragLine: HTMLElement | null = null
let dragY = 0
let scrollTimer = 0
let hoverTimer = 0
let hoverHead: HTMLElement | null = null

function isDragged(el: Element): boolean {
  return dragRows.some((row) => row.contains(el))
}

function nextFreeId(row: HTMLElement): string | null {
  let next = row.nextElementSibling
  while (next) {
    if (
      next instanceof HTMLElement &&
      next.matches('li.playlist-row') &&
      !dragRows.includes(next)
    ) {
      return itemId(next)
    }
    next = next.nextElementSibling
  }
  return null
}

function pointAt(x: number, y: number): DropPoint | null {
  const el = document.elementFromPoint(x, y)
  const root = tree()
  if (!el || !root || !root.contains(el) || isDragged(el)) return null

  const head = el.closest<HTMLElement>('.playlist-head')
  const row = rowOf(el)
  if (head && head.dataset.dropInto) {
    const rect = head.getBoundingClientRect()
    const holder = rowOf(head)
    const list = holder?.parentElement
    const edge = rect.height * 0.28
    // The top edge of a nested playlist's header means "before it" in
    // its parent; the rest of the header means "into it".
    if (holder && list instanceof HTMLElement && y < rect.top + edge) {
      return {
        playlistId: list.dataset.playlistId ?? '',
        beforeId: itemId(holder),
        into: null,
        box: list.getBoundingClientRect(),
        y: rect.top,
      }
    }
    return {
      playlistId: head.dataset.dropInto,
      beforeId: null,
      into: head,
      box: null,
      y: 0,
    }
  }
  if (row && row.parentElement instanceof HTMLElement) {
    const list = row.parentElement
    const rect = row.getBoundingClientRect()
    const before = y < rect.top + rect.height / 2
    return {
      playlistId: list.dataset.playlistId ?? '',
      beforeId: before ? itemId(row) : nextFreeId(row),
      into: null,
      box: list.getBoundingClientRect(),
      y: before ? rect.top : rect.bottom,
    }
  }
  const list = el.closest<HTMLElement>('ul.playlist-items')
  if (list) {
    const rect = list.getBoundingClientRect()
    return {
      playlistId: list.dataset.playlistId ?? '',
      beforeId: null,
      into: null,
      box: rect,
      y: rect.bottom,
    }
  }
  return null
}

function clearHover(): void {
  window.clearTimeout(hoverTimer)
  hoverHead?.classList.remove('is-drop-into')
  hoverHead = null
}

function showPoint(point: DropPoint | null, copy: boolean): void {
  dragPoint = point
  if (dragGhost) dragGhost.classList.toggle('is-copy', copy)
  if (!dragLine) return
  if (point && point.box) {
    dragLine.hidden = false
    dragLine.style.top = `${point.y}px`
    dragLine.style.left = `${point.box.left}px`
    dragLine.style.width = `${point.box.width}px`
  } else {
    dragLine.hidden = true
  }
  const head = point ? point.into : null
  if (head === hoverHead) return
  clearHover()
  if (!head) return
  hoverHead = head
  head.classList.add('is-drop-into')
  // Resting on a closed playlist opens it, so a row can be placed
  // inside it and not only at its end.
  hoverTimer = window.setTimeout(() => {
    const title = head.querySelector<HTMLElement>('.playlist-card__title')
    if (title && title.getAttribute('aria-expanded') === 'false') {
      title.click()
    }
  }, HOVER_OPEN_MS)
}

function endDrag(): void {
  document.removeEventListener('pointermove', onDragMove)
  document.removeEventListener('pointerup', onDragUp)
  document.removeEventListener('pointercancel', onDragCancel)
  document.removeEventListener('keydown', onDragKey)
  window.clearInterval(scrollTimer)
  clearHover()
  for (const row of dragRows) row.classList.remove('is-dragging')
  dragGhost?.remove()
  dragLine?.remove()
  dragGhost = null
  dragLine = null
  dragRows = []
  dragPoint = null
  dragging = false
  document.body.classList.remove('is-playlist-dragging')
}

function beginDrag(): void {
  dragging = true
  document.body.classList.add('is-playlist-dragging')
  for (const row of dragRows) row.classList.add('is-dragging')
  dragGhost = document.createElement('div')
  dragGhost.className = 'playlist-drag-ghost'
  const first = dragRows[0].querySelector(
    '.playlist-row__title, .playlist-card__title h2',
  )
  const name = first?.textContent?.trim() || 'item'
  dragGhost.textContent =
    dragRows.length > 1 ? `${dragRows.length} items` : name
  dragLine = document.createElement('div')
  dragLine.className = 'playlist-drop-line'
  dragLine.hidden = true
  document.body.append(dragGhost, dragLine)
  scrollTimer = window.setInterval(() => {
    if (dragY < EDGE) window.scrollBy(0, -14)
    else if (dragY > window.innerHeight - EDGE) window.scrollBy(0, 14)
  }, 16)
}

function onDragMove(ev: PointerEvent): void {
  if (ev.pointerId !== dragPointer) return
  if (!dragging) {
    const far =
      Math.abs(ev.clientX - dragStart.x) + Math.abs(ev.clientY - dragStart.y)
    if (far < DRAG_THRESHOLD) return
    beginDrag()
  }
  dragY = ev.clientY
  if (dragGhost) {
    dragGhost.style.transform = `translate(${ev.clientX + 14}px, ${ev.clientY + 14}px)`
  }
  showPoint(pointAt(ev.clientX, ev.clientY), ev.altKey || ev.ctrlKey)
}

function onDragUp(ev: PointerEvent): void {
  if (ev.pointerId !== dragPointer) return
  const point = dragging ? pointAt(ev.clientX, ev.clientY) : null
  const ids = dragRows.map(itemId)
  endDrag()
  if (!point || !point.playlistId || !ids.length) return
  postItems({
    action: ev.altKey || ev.ctrlKey ? 'copy' : 'move',
    item_ids: ids.join(','),
    target_playlist_id: point.playlistId,
    before_item_id: point.beforeId ?? '',
  })
}

function onDragCancel(): void {
  endDrag()
}

function onDragKey(ev: KeyboardEvent): void {
  if (ev.key === 'Escape') endDrag()
}

function onHandleDown(ev: PointerEvent): void {
  if (ev.button !== 0) return
  const handle = (ev.target as Element).closest('[data-drag-handle]')
  const row = rowOf(handle)
  if (!handle || !row) return
  ev.preventDefault()
  ;(handle as HTMLElement).focus()
  const picked = selected.has(itemId(row))
    ? rows().filter((r) => selected.has(itemId(r)))
    : [row]
  // A playlist carries its rows with it: drop any picked row that
  // sits inside another picked row.
  dragRows = picked.filter(
    (r) => !picked.some((other) => other !== r && other.contains(r)),
  )
  dragPointer = ev.pointerId
  dragStart = { x: ev.clientX, y: ev.clientY }
  document.addEventListener('pointermove', onDragMove)
  document.addEventListener('pointerup', onDragUp)
  document.addEventListener('pointercancel', onDragCancel)
  document.addEventListener('keydown', onDragKey)
}

// Keyboard reorder: with a handle focused, the arrow keys move the
// row one place up or down inside its playlist.
function onHandleKey(ev: KeyboardEvent): void {
  if (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown') return
  const handle = (ev.target as Element).closest('[data-drag-handle]')
  const row = rowOf(handle)
  const list = row?.parentElement
  if (!row || !(list instanceof HTMLElement)) return
  ev.preventDefault()
  const siblings = siblingRows(list)
  const at = siblings.indexOf(row)
  const to = ev.key === 'ArrowUp' ? at - 1 : at + 1
  if (to < 0 || to >= siblings.length) return
  const before = ev.key === 'ArrowUp' ? siblings[to] : siblings[to + 1]
  refocusItem = itemId(row)
  postItems({
    action: 'move',
    item_ids: itemId(row),
    target_playlist_id: list.dataset.playlistId ?? '',
    before_item_id: before ? itemId(before) : '',
  })
}

function restoreFocus(): void {
  if (!refocusItem) return
  const id = refocusItem
  refocusItem = null
  const row = rows().find((r) => itemId(r) === id)
  row?.querySelector<HTMLElement>('[data-drag-handle]')?.focus()
}

// The playlist the create form just made, until the swap that brings
// its row in has settled. The server names it in the response's
// HX-Trigger header (`playlist-created`), which htmx dispatches before
// it swaps, so the row does not exist yet when the event arrives.
let justCreated: string | null = null

function revealCreatedPlaylist(): void {
  if (!justCreated) return
  const id = justCreated
  justCreated = null
  const group = Array.from(
    document.querySelectorAll<HTMLElement>('#playlist-tree .playlist-group'),
  ).find((el) => el.dataset.playlistId === id)
  if (!group) return
  const reduceMotion = window.matchMedia(
    '(prefers-reduced-motion: reduce)',
  ).matches
  group.scrollIntoView({
    behavior: reduceMotion ? 'auto' : 'smooth',
    block: 'center',
  })
  group.classList.add('playlist-card--new')
  window.setTimeout(() => group.classList.remove('playlist-card--new'), 2500)
}

function bootOnce(): void {
  // Delegated from the document: #playlist-tree is replaced on every
  // swap, so nothing can be bound to it or to its rows.
  document.addEventListener('pointerdown', (ev) => {
    if (tree()?.contains(ev.target as Node)) onHandleDown(ev)
  })
  document.addEventListener('keydown', (ev) => {
    if (tree()?.contains(ev.target as Node)) onHandleKey(ev)
  })
  document.addEventListener('click', (ev) => {
    if (!tree()?.contains(ev.target as Node)) return
    onCheckboxClick(ev)
    onBulkClick(ev)
  })
  document.body.addEventListener('playlist-created', (ev) => {
    const detail = (ev as CustomEvent<{ id?: string }>).detail
    justCreated = detail && detail.id ? detail.id : null
    const form = document.getElementById('playlist-create-form')
    if (form instanceof HTMLFormElement) form.reset()
  })
  document.body.addEventListener('htmx:afterSwap', () => {
    if (dragging) endDrag()
    syncSelection()
  })
  // Scroll only once the swapped tree has its final layout: Alpine
  // re-opens the playlists the operator had expanded a tick after the
  // swap, which moves the new row and cancelled a scroll started any
  // earlier.
  // The same wait serves the keyboard reorder: a handle inside a list
  // that Alpine has not shown yet cannot take focus.
  document.body.addEventListener('htmx:afterSettle', () => {
    if (!justCreated && !refocusItem) return
    requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        revealCreatedPlaylist()
        restoreFocus()
      }),
    )
  })
  syncSelection()
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', bootOnce, { once: true })
} else {
  bootOnce()
}
