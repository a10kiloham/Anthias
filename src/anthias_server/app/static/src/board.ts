// The Assets tab's three tables (Enabled, Playlists, All assets): the
// ticked rows that drive the bulk bar, and the one drag and drop that
// serves all three.
//
// Every row is an li.playlist-row. What it is comes from data-kind:
//
//   asset     a slot: one asset in Enabled or in a playlist
//   playlist  a slot that holds a playlist (a row of Enabled, a
//             sub-playlist, or a top-level playlist's card)
//   library   an asset in "All assets"
//
// Vanilla pointer events (no SortableJS: a row has to travel between
// lists of different kinds, and a drop means something different in
// each). Every change is one POST that answers with the redrawn
// tables; the server re-validates everything, so this file never has
// to know the nesting rules.

// ---------------------------------------------------------------------------
// State that has to outlive a swap.
//
// #asset-table is swapped wholesale (hx-swap="outerHTML") by the
// background poll and after every write, which tears down the Alpine
// components and the checkboxes with them. What the operator opened
// and what they ticked therefore live in this module.

const OPEN_KEY = 'anthias.assets.openPlaylists'

function loadOpen(): Set<string> {
  try {
    const raw = window.sessionStorage.getItem(OPEN_KEY)
    const parsed: unknown = raw ? JSON.parse(raw) : []
    return new Set<string>(
      Array.isArray(parsed)
        ? parsed.filter((id): id is string => typeof id === 'string')
        : [],
    )
  } catch {
    return new Set<string>()
  }
}

// Playlists whose open state differs from its default.
const toggled = loadOpen()
const selectedItems = new Set<string>()
const selectedAssets = new Set<string>()
let lastChecked: { kind: 'item' | 'asset'; id: string } | null = null
let dragging = false
let refocus: { kind: 'item' | 'asset'; id: string } | null = null

function saveOpen(): void {
  try {
    window.sessionStorage.setItem(OPEN_KEY, JSON.stringify([...toggled]))
  } catch {
    // Private mode or a full store: the state just lasts until reload.
  }
}

export interface PlaylistCardData {
  open: boolean
  settingsOpen: boolean
  init(): void
}

export function playlistCard(
  playlistId: string,
  startOpen: boolean,
): PlaylistCardData {
  return {
    open: startOpen !== toggled.has(playlistId),
    settingsOpen: false,
    init(
      this: PlaylistCardData & {
        $watch: (key: string, cb: (value: boolean) => void) => void
      },
    ) {
      this.$watch('open', (value) => {
        if (value === startOpen) toggled.delete(playlistId)
        else toggled.add(playlistId)
        saveOpen()
      })
    },
  }
}

function board(): HTMLElement | null {
  return document.getElementById('asset-table')
}

// Gate for the background poll (the `[window.assetBoardIdle()]`
// condition on #asset-table's hx-trigger): a swap must never eat a
// half-typed value, close an open settings panel or pull a row out
// from under a drag. Checkboxes and buttons keep focus after a click,
// so only typing surfaces block the poll, and the ticked rows are
// restored after every swap. Event-driven refreshes (refresh-assets)
// are not gated.
export function assetBoardIdle(): boolean {
  const root = board()
  if (!root) return true
  if (dragging) return false
  const active = document.activeElement
  if (
    active instanceof HTMLInputElement &&
    root.contains(active) &&
    ['text', 'number', 'search', 'time'].includes(active.type)
  ) {
    return false
  }
  const panels = root.querySelectorAll<HTMLElement>('.playlist-card__panel')
  // offsetParent is null while an x-show has the panel display:none.
  return !Array.from(panels).some((panel) => panel.offsetParent !== null)
}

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

function post(url: string | undefined, values: Record<string, string>): void {
  if (!url) return
  void (window as unknown as { htmx: HtmxLike }).htmx.ajax('POST', url, {
    target: '#asset-table',
    swap: 'outerHTML',
    values: { ...values, csrfmiddlewaretoken: csrfToken() },
  })
}

// A playlist something is being put into is opened, with the playlist
// it sits in, so that after the swap the operator sees where the rows
// went. Enabled has no card: it is always in view.
function openList(playlistId: string): void {
  const root = board()
  if (!root || !playlistId || playlistId === root.dataset.enabledId) return
  let list =
    Array.from(
      root.querySelectorAll<HTMLElement>('ul.playlist-items[data-playlist-id]'),
    ).find((el) => el.dataset.playlistId === playlistId) ?? null
  while (list && list.dataset.playlistId !== root.dataset.enabledId) {
    if (list.dataset.playlistId) toggled.add(list.dataset.playlistId)
    list =
      list.parentElement?.closest<HTMLElement>(
        'ul.playlist-items[data-playlist-id]',
      ) ?? null
  }
  saveOpen()
}

function postItems(values: Record<string, string>): void {
  openList(values.target_playlist_id ?? '')
  post(board()?.dataset.itemsUrl, values)
}

// ---------------------------------------------------------------------------
// Rows.

type RowKind = 'asset' | 'playlist' | 'library'

function rowOf(el: Element | null): HTMLElement | null {
  return el ? el.closest<HTMLElement>('li.playlist-row') : null
}

function kindOf(row: HTMLElement): RowKind {
  const kind = row.dataset.kind
  return kind === 'playlist' || kind === 'library' ? kind : 'asset'
}

// A top-level playlist's card. It shares its item id with the
// playlist's row in Enabled (one slot, shown twice), so it is never
// ticked and never counted as a selected row.
function isCard(row: HTMLElement): boolean {
  return row.dataset.card === 'true'
}

function rowId(row: HTMLElement): string {
  return (
    (kindOf(row) === 'library' ? row.dataset.assetId : row.dataset.itemId) ?? ''
  )
}

function slotRows(): HTMLElement[] {
  const root = board()
  if (!root) return []
  return Array.from(
    root.querySelectorAll<HTMLElement>('li.playlist-row[data-item-id]'),
  ).filter((row) => !isCard(row))
}

function libraryRows(): HTMLElement[] {
  const root = board()
  return root
    ? Array.from(
        root.querySelectorAll<HTMLElement>(
          'li.playlist-row[data-kind="library"]',
        ),
      )
    : []
}

function siblingRows(list: Element): HTMLElement[] {
  return Array.from(list.children).filter(
    (el): el is HTMLElement =>
      el instanceof HTMLElement && el.matches('li.playlist-row'),
  )
}

function isShown(row: HTMLElement): boolean {
  return row.style.display !== 'none'
}

// The checkbox that ticks this row, not one of a row nested in it.
function checkboxOf(row: HTMLElement): HTMLInputElement | null {
  const id = rowId(row)
  return kindOf(row) === 'library'
    ? row.querySelector<HTMLInputElement>(`input[data-select-asset="${id}"]`)
    : row.querySelector<HTMLInputElement>(`input[data-select-item="${id}"]`)
}

function nameOf(row: HTMLElement): string {
  const title = row.querySelector(
    '.playlist-row__title, .playlist-card__title h3',
  )
  return title?.textContent?.trim().replace(/\s+/g, ' ') || 'item'
}

// ---------------------------------------------------------------------------
// Selection.
//
// Slots and library rows are ticked separately: a slot can be removed
// or moved, an asset can be added somewhere or deleted, and one bar
// offering both sets of actions for a mixed selection would have to
// guess which rows each button means. Ticking one kind clears the
// other.

function publishSelection(): void {
  window.dispatchEvent(
    new CustomEvent('board-selection', {
      detail: {
        items: selectedItemsInOrder(),
        assets: selectedAssetsInOrder(),
      },
    }),
  )
}

function selectedItemsInOrder(): string[] {
  const seen = new Set<string>()
  const ordered: string[] = []
  for (const row of slotRows()) {
    const id = rowId(row)
    if (selectedItems.has(id) && !seen.has(id)) {
      seen.add(id)
      ordered.push(id)
    }
  }
  return ordered
}

function selectedAssetsInOrder(): string[] {
  return libraryRows()
    .map(rowId)
    .filter((id) => selectedAssets.has(id))
}

function syncSelectAll(root: HTMLElement): void {
  for (const box of root.querySelectorAll<HTMLInputElement>(
    'input[data-select-all]',
  )) {
    const rows = rowsOfSection(box.dataset.selectAll ?? '')
    const picked = rows.filter((row) =>
      (kindOf(row) === 'library' ? selectedAssets : selectedItems).has(
        rowId(row),
      ),
    ).length
    box.checked = rows.length > 0 && picked === rows.length
    box.indeterminate = picked > 0 && picked < rows.length
  }
}

function rowsOfSection(section: string): HTMLElement[] {
  const root = board()
  if (!root) return []
  const list = root.querySelector<HTMLElement>(`ul[data-list="${section}"]`)
  return list ? siblingRows(list).filter(isShown) : []
}

export function syncSelection(): void {
  const root = board()
  if (!root) return
  const presentItems = new Set<string>()
  for (const row of slotRows()) {
    const id = rowId(row)
    presentItems.add(id)
    const on = selectedItems.has(id)
    row.classList.toggle('is-selected', on)
    const box = checkboxOf(row)
    if (box) box.checked = on
  }
  const presentAssets = new Set<string>()
  for (const row of libraryRows()) {
    const id = rowId(row)
    presentAssets.add(id)
    const on = selectedAssets.has(id)
    row.classList.toggle('is-selected', on)
    const box = checkboxOf(row)
    if (box) box.checked = on
  }
  // A row that a swap took away (removed, deleted) is no longer
  // selected, whatever the set still says.
  for (const id of [...selectedItems]) {
    if (!presentItems.has(id)) selectedItems.delete(id)
  }
  for (const id of [...selectedAssets]) {
    if (!presentAssets.has(id)) selectedAssets.delete(id)
  }
  syncSelectAll(root)
  publishSelection()
}

export function clearBoardSelection(): void {
  selectedItems.clear()
  selectedAssets.clear()
  lastChecked = null
  syncSelection()
}

function setTicked(row: HTMLElement, on: boolean): void {
  const set = kindOf(row) === 'library' ? selectedAssets : selectedItems
  if (on) set.add(rowId(row))
  else set.delete(rowId(row))
}

function onCheckboxClick(ev: MouseEvent): void {
  const box = ev.target
  if (!(box instanceof HTMLInputElement)) return

  if (box.dataset.selectAll) {
    const rows = rowsOfSection(box.dataset.selectAll)
    if (rows.some((row) => kindOf(row) === 'library')) selectedItems.clear()
    else selectedAssets.clear()
    for (const row of rows) setTicked(row, box.checked)
    lastChecked = null
    syncSelection()
    return
  }

  const row = rowOf(box)
  if (!row || (!box.dataset.selectItem && !box.dataset.selectAsset)) return
  const kind = box.dataset.selectAsset ? 'asset' : 'item'
  if (kind === 'asset') selectedItems.clear()
  else selectedAssets.clear()
  const id = rowId(row)
  const list = row.parentElement
  if (ev.shiftKey && lastChecked && lastChecked.kind === kind && list) {
    // Shift-click extends from the last ticked row to this one, when
    // both sit in the same list.
    const siblings = siblingRows(list).filter(isShown)
    const from = siblings.findIndex((r) => rowId(r) === lastChecked?.id)
    const to = siblings.indexOf(row)
    if (from !== -1 && to !== -1) {
      const [lo, hi] = from < to ? [from, to] : [to, from]
      for (const r of siblings.slice(lo, hi + 1)) setTicked(r, box.checked)
    }
  }
  setTicked(row, box.checked)
  lastChecked = { kind, id }
  syncSelection()
}

// The bulk bar's buttons. `target` is the list a move, copy or add
// goes to. The selection is cleared afterwards: the rows it named
// have moved, gone or been acted on.
export function boardBulk(action: string, target = ''): void {
  if (action === 'add') {
    const ids = selectedAssetsInOrder()
    if (!ids.length || !target) return
    postItems({
      action,
      ids: ids.join(','),
      target_playlist_id: target,
    })
  } else {
    const ids = selectedItemsInOrder()
    if (!ids.length) return
    const values: Record<string, string> = {
      action,
      item_ids: ids.join(','),
    }
    if (action === 'move' || action === 'copy') {
      if (!target) return
      values.target_playlist_id = target
    }
    postItems(values)
  }
  clearBoardSelection()
}

// ---------------------------------------------------------------------------
// Where a drop lands.
//
// A drag carries slots or library rows, never both. What a place on
// the page means depends on which:
//
//                     slots               library rows
//   a list / header   move there (copy    add a slot there
//                     with Alt or Ctrl)
//   All assets        remove the slots    rearrange the library
//   Playlists (bare)  a sub-playlist      -
//                     becomes top-level
//
// Playlists nest one level deep: Enabled takes any playlist, a
// playlist takes playlists that hold none themselves, and a
// sub-playlist takes assets only. The server enforces the same rule
// (helpers.nesting_refusal); here it decides where a drop is offered.

export type DragSource = {
  kind: 'items' | 'assets'
  // Slots only: what the dragged rows are.
  hasAssetSlot: boolean
  hasPlaylist: boolean
  // One of the dragged playlists holds a playlist itself.
  holdsPlaylists: boolean
  // The list every dragged row sits in, '' when they come from
  // several lists (or from the Playlists section).
  home: string
  // A top-level playlist dragged by its card.
  fromCard: boolean
}

// What playlists a list takes: any (Enabled), flat ones (a top-level
// playlist) or none (a sub-playlist).
export type Nest = 'any' | 'flat' | 'none'

export type Zone =
  | { type: 'list'; playlistId: string; nest: Nest }
  | { type: 'library' }
  | { type: 'playlists' }

export type DropAction = 'place' | 'add' | 'remove' | 'library-order' | null

// Why a dragged playlist may not land in `zone`, in words for the
// operator, or '' when it may. Moving a playlist about inside the
// list it is already in is always fine.
export function nestRefusal(source: DragSource, zone: Zone): string {
  if (source.kind !== 'items' || !source.hasPlaylist) return ''
  if (zone.type !== 'list' || zone.nest === 'any') return ''
  if (zone.playlistId === source.home) return ''
  if (zone.nest === 'none') return 'A sub-playlist holds assets only'
  return source.holdsPlaylists
    ? 'It holds a playlist, so it cannot go inside one'
    : ''
}

// What dropping `source` on `zone` does, or null where it does nothing.
export function dropAction(source: DragSource, zone: Zone): DropAction {
  if (source.kind === 'assets') {
    if (zone.type === 'list') return 'add'
    if (zone.type === 'library') return 'library-order'
    return null
  }
  if (zone.type === 'list') return nestRefusal(source, zone) ? null : 'place'
  if (zone.type === 'library') return source.hasAssetSlot ? 'remove' : null
  // Dropping a card back on its own section is a change of mind, not
  // a request to switch the playlist off.
  return source.hasPlaylist && !source.fromCard ? 'remove' : null
}

// The library order after moving `moving` to sit before `beforeId`
// (the end when null). Rows keep their relative order.
export function planLibraryOrder(
  order: string[],
  moving: string[],
  beforeId: string | null,
): string[] {
  const carried = new Set(moving)
  const rest = order.filter((id) => !carried.has(id))
  const kept = order.filter((id) => carried.has(id))
  const at = beforeId === null ? -1 : rest.indexOf(beforeId)
  return at === -1
    ? [...rest, ...kept]
    : [...rest.slice(0, at), ...kept, ...rest.slice(at)]
}

interface DropPoint {
  action: Exclude<DropAction, null>
  playlistId: string
  beforeId: string | null
  // Where to draw: a line across `box` at `y`, or a tint on `into`.
  into: HTMLElement | null
  box: DOMRect | null
  y: number
}

const DRAG_THRESHOLD = 4
const EDGE = 64
const HOVER_OPEN_MS = 700

let dragRows: HTMLElement[] = []
let dragSource: DragSource | null = null
let dragPointer = -1
let dragStart = { x: 0, y: 0 }
let dragPoint: DropPoint | null = null
let dragGhost: HTMLElement | null = null
let dragLine: HTMLElement | null = null
let dragName = ''
// Set while the pointer is over a list that refuses the dragged
// playlist, so the label by the pointer can say why.
let dragWhyNot = ''
let dragY = 0
let scrollTimer = 0
let hoverTimer = 0
let hoverInto: HTMLElement | null = null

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
      return rowId(next)
    }
    next = next.nextElementSibling
  }
  return null
}

function nestOf(el: HTMLElement): Nest {
  const nest = el.dataset.nest
  return nest === 'flat' || nest === 'none' ? nest : 'any'
}

function zoneOfList(list: HTMLElement): Zone | null {
  if (list.dataset.playlistId) {
    return {
      type: 'list',
      playlistId: list.dataset.playlistId,
      nest: nestOf(list),
    }
  }
  if (list.dataset.list === 'library') return { type: 'library' }
  if (list.dataset.list === 'playlists') return { type: 'playlists' }
  return null
}

function sectionOf(el: Element): HTMLElement | null {
  return el.closest<HTMLElement>('.board-section')
}

// dropAction, remembering why a playlist was refused.
function actionAt(source: DragSource, zone: Zone): DropAction {
  const action = dropAction(source, zone)
  if (!action) dragWhyNot = nestRefusal(source, zone)
  return action
}

function pointAt(x: number, y: number): DropPoint | null {
  dragWhyNot = ''
  const el = document.elementFromPoint(x, y)
  const root = board()
  const source = dragSource
  if (!el || !root || !source || !root.contains(el) || isDragged(el)) {
    return null
  }

  // A header that names a list: the end of that list, or, on the top
  // edge of a sub-playlist's header, the place before it in its
  // parent.
  const head = el.closest<HTMLElement>('[data-drop-into]')
  if (head && head.dataset.dropInto) {
    const rect = head.getBoundingClientRect()
    const holder = rowOf(head)
    const list = holder?.parentElement
    if (
      holder &&
      list instanceof HTMLElement &&
      list.dataset.playlistId &&
      y < rect.top + rect.height * 0.28
    ) {
      // The parent's list is where this lands, so it is the parent
      // that has to take what is dragged.
      const parent = zoneOfList(list)
      const action = parent ? actionAt(source, parent) : null
      if (!action) return null
      return {
        action,
        playlistId: list.dataset.playlistId,
        beforeId: rowId(holder),
        into: null,
        box: list.getBoundingClientRect(),
        y: rect.top,
      }
    }
    const zone: Zone = {
      type: 'list',
      playlistId: head.dataset.dropInto,
      nest: nestOf(head),
    }
    const action = actionAt(source, zone)
    if (!action) return null
    return {
      action,
      playlistId: zone.playlistId,
      beforeId: null,
      into: head,
      box: null,
      y: 0,
    }
  }

  const row = rowOf(el)
  const list =
    row?.parentElement instanceof HTMLElement
      ? row.parentElement
      : el.closest<HTMLElement>('ul.playlist-items')
  if (list) {
    const zone = zoneOfList(list)
    const action = zone ? actionAt(source, zone) : null
    if (!zone || !action) return null
    if (action === 'remove') {
      return {
        action,
        playlistId: '',
        beforeId: null,
        into: sectionOf(list),
        box: null,
        y: 0,
      }
    }
    const playlistId = zone.type === 'list' ? zone.playlistId : ''
    if (row && row.parentElement === list) {
      const rect = row.getBoundingClientRect()
      const before = y < rect.top + rect.height / 2
      return {
        action,
        playlistId,
        beforeId: before ? rowId(row) : nextFreeId(row),
        into: null,
        box: list.getBoundingClientRect(),
        y: before ? rect.top : rect.bottom,
      }
    }
    const rect = list.getBoundingClientRect()
    return {
      action,
      playlistId,
      beforeId: null,
      into: null,
      box: rect,
      y: rect.bottom,
    }
  }

  // A section's own header: All assets, or Playlists.
  const zoneEl = el.closest<HTMLElement>('[data-drop-zone]')
  if (zoneEl) {
    const zone: Zone =
      zoneEl.dataset.dropZone === 'library'
        ? { type: 'library' }
        : { type: 'playlists' }
    const action = dropAction(source, zone)
    if (action !== 'remove') return null
    return {
      action,
      playlistId: '',
      beforeId: null,
      into: sectionOf(zoneEl),
      box: null,
      y: 0,
    }
  }
  return null
}

function clearHover(): void {
  window.clearTimeout(hoverTimer)
  hoverInto?.classList.remove('is-drop-into', 'is-drop-remove')
  hoverInto = null
}

function ghostText(point: DropPoint | null, copy: boolean): string {
  if (!point && dragWhyNot) return dragWhyNot
  if (point?.action === 'remove') return `Remove ${dragName}`
  if (point?.action === 'add' || (point?.action === 'place' && copy)) {
    return `+ ${dragName}`
  }
  return dragName
}

function showPoint(point: DropPoint | null, copy: boolean): void {
  dragPoint = point
  if (dragGhost) {
    dragGhost.textContent = ghostText(point, copy)
    dragGhost.classList.toggle('is-remove', point?.action === 'remove')
    dragGhost.classList.toggle('is-nowhere', point === null)
  }
  if (dragLine) {
    if (point && point.box) {
      dragLine.hidden = false
      dragLine.style.top = `${point.y}px`
      dragLine.style.left = `${point.box.left}px`
      dragLine.style.width = `${point.box.width}px`
    } else {
      dragLine.hidden = true
    }
  }
  const into = point ? point.into : null
  if (into === hoverInto) return
  clearHover()
  if (!into || !point) return
  hoverInto = into
  into.classList.add(
    point.action === 'remove' ? 'is-drop-remove' : 'is-drop-into',
  )
  if (point.action === 'remove') return
  // Resting on a closed playlist opens it, so a row can be placed
  // inside it and not only at its end.
  hoverTimer = window.setTimeout(() => {
    const title = into.querySelector<HTMLElement>('.playlist-card__title')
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
  dragSource = null
  dragPoint = null
  dragging = false
  document.body.classList.remove('is-playlist-dragging')
}

function beginDrag(): void {
  dragging = true
  document.body.classList.add('is-playlist-dragging')
  for (const row of dragRows) row.classList.add('is-dragging')
  dragName =
    dragRows.length > 1 ? `${dragRows.length} items` : nameOf(dragRows[0])
  dragGhost = document.createElement('div')
  dragGhost.className = 'playlist-drag-ghost'
  dragGhost.textContent = dragName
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
  const ids = dragRows.map(rowId)
  const copy = ev.altKey || ev.ctrlKey
  endDrag()
  if (!point || !ids.length) return
  if (point.action === 'place') {
    postItems({
      action: copy ? 'copy' : 'move',
      item_ids: ids.join(','),
      target_playlist_id: point.playlistId,
      before_item_id: point.beforeId ?? '',
    })
  } else if (point.action === 'add') {
    postItems({
      action: 'add',
      ids: ids.join(','),
      target_playlist_id: point.playlistId,
      before_item_id: point.beforeId ?? '',
    })
  } else if (point.action === 'remove') {
    postItems({ action: 'remove', item_ids: ids.join(',') })
  } else {
    post(board()?.dataset.libraryOrderUrl, {
      ids: planLibraryOrder(libraryRows().map(rowId), ids, point.beforeId).join(
        ',',
      ),
    })
  }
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
  if (kindOf(row) === 'library') {
    dragRows = selectedAssets.has(rowId(row))
      ? libraryRows().filter((r) => selectedAssets.has(rowId(r)))
      : [row]
    dragSource = {
      kind: 'assets',
      hasAssetSlot: false,
      hasPlaylist: false,
      holdsPlaylists: false,
      home: '',
      fromCard: false,
    }
  } else {
    const picked =
      !isCard(row) && selectedItems.has(rowId(row))
        ? slotRows().filter((r) => selectedItems.has(rowId(r)))
        : [row]
    // A playlist carries its rows with it: drop any picked row that
    // sits inside another picked row.
    dragRows = picked.filter(
      (r) => !picked.some((other) => other !== r && other.contains(r)),
    )
    const homes = new Set(
      dragRows.map((r) => r.parentElement?.dataset.playlistId ?? ''),
    )
    dragSource = {
      kind: 'items',
      hasAssetSlot: dragRows.some((r) => kindOf(r) === 'asset'),
      hasPlaylist: dragRows.some((r) => kindOf(r) === 'playlist'),
      holdsPlaylists: dragRows.some((r) => r.dataset.hasPlaylists === 'true'),
      home: homes.size === 1 ? [...homes][0] : '',
      fromCard: dragRows.some(isCard),
    }
  }
  dragPointer = ev.pointerId
  dragStart = { x: ev.clientX, y: ev.clientY }
  document.addEventListener('pointermove', onDragMove)
  document.addEventListener('pointerup', onDragUp)
  document.addEventListener('pointercancel', onDragCancel)
  document.addEventListener('keydown', onDragKey)
}

function announce(text: string): void {
  const status = document.getElementById('reorder-status')
  if (status) status.textContent = text
}

// Keyboard reorder: with a handle focused, the arrow keys move the
// row one place up or down inside its list.
function onHandleKey(ev: KeyboardEvent): void {
  if (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown') return
  const handle = (ev.target as Element).closest('[data-drag-handle]')
  const row = rowOf(handle)
  const list = row?.parentElement
  if (!row || !(list instanceof HTMLElement) || isCard(row)) return
  ev.preventDefault()
  const siblings = siblingRows(list).filter(isShown)
  const at = siblings.indexOf(row)
  const to = ev.key === 'ArrowUp' ? at - 1 : at + 1
  if (to < 0 || to >= siblings.length) return
  const before = ev.key === 'ArrowUp' ? siblings[to] : siblings[to + 1]
  const beforeId = before ? rowId(before) : null
  announce(
    `${nameOf(row)} moved ${ev.key === 'ArrowUp' ? 'up' : 'down'}, ` +
      `now ${to + 1} of ${siblings.length}`,
  )
  if (kindOf(row) === 'library') {
    refocus = { kind: 'asset', id: rowId(row) }
    post(board()?.dataset.libraryOrderUrl, {
      ids: planLibraryOrder(
        libraryRows().map(rowId),
        [rowId(row)],
        beforeId,
      ).join(','),
    })
    return
  }
  refocus = { kind: 'item', id: rowId(row) }
  postItems({
    action: 'move',
    item_ids: rowId(row),
    target_playlist_id: list.dataset.playlistId ?? '',
    before_item_id: beforeId ?? '',
  })
}

function restoreFocus(): void {
  if (!refocus) return
  const wanted = refocus
  refocus = null
  const rows = wanted.kind === 'asset' ? libraryRows() : slotRows()
  rows
    .find((r) => rowId(r) === wanted.id)
    ?.querySelector<HTMLElement>('[data-drag-handle]')
    ?.focus()
}

// ---------------------------------------------------------------------------
// Bringing a playlist's card into view.

function cardOf(playlistId: string): HTMLElement | null {
  return document.getElementById(`playlist-${playlistId}`)
}

function revealPlaylist(playlistId: string, open: boolean): void {
  const card = cardOf(playlistId)
  if (!card) return
  if (open) {
    const title = card.querySelector<HTMLElement>('.playlist-card__title')
    if (title && title.getAttribute('aria-expanded') === 'false') title.click()
  }
  const reduceMotion = window.matchMedia(
    '(prefers-reduced-motion: reduce)',
  ).matches
  card.scrollIntoView({
    behavior: reduceMotion ? 'auto' : 'smooth',
    block: 'center',
  })
  card.classList.add('playlist-card--new')
  window.setTimeout(() => card.classList.remove('playlist-card--new'), 2500)
}

// A playlist's name in Enabled is a link to its card under Playlists.
function onOpenPlaylistClick(ev: MouseEvent): void {
  const link = (ev.target as Element).closest<HTMLElement>(
    '[data-open-playlist]',
  )
  if (!link || !link.dataset.openPlaylist) return
  ev.preventDefault()
  revealPlaylist(link.dataset.openPlaylist, true)
}

// ---------------------------------------------------------------------------
// A background refresh that comes back late.
//
// The 10 s poll is only sent while the tables are idle, but its
// answer can arrive after the operator has started a drag or begun
// typing. Swapping it in then would pull the rows out from under the
// drag (which ended it without a word) or eat the half-typed value,
// so the answer is dropped: the next poll brings the current state.
// The operator's own changes are POSTs and are always swapped in.

interface HtmxSwapDetail {
  requestConfig?: { verb?: string }
  target?: Element | null
  shouldSwap?: boolean
}

export function holdLateRefresh(detail: HtmxSwapDetail): void {
  const verb = (detail.requestConfig?.verb ?? 'get').toLowerCase()
  if (
    verb === 'get' &&
    detail.target?.id === 'asset-table' &&
    !assetBoardIdle()
  ) {
    detail.shouldSwap = false
  }
}

// The playlist the create form just made, until the swap that brings
// its card in has settled. The server names it in the response's
// HX-Trigger header (`playlist-created`), which htmx dispatches before
// it swaps, so the card does not exist yet when the event arrives.
let justCreated: string | null = null

let bound = false

export function bootBoard(): void {
  if (bound) return
  bound = true
  // Delegated from the document: #asset-table is replaced on every
  // swap, so nothing can be bound to it or to its rows.
  document.addEventListener('pointerdown', (ev) => {
    if (board()?.contains(ev.target as Node)) onHandleDown(ev)
  })
  document.addEventListener('keydown', (ev) => {
    if (board()?.contains(ev.target as Node)) onHandleKey(ev)
  })
  document.addEventListener('click', (ev) => {
    if (!board()?.contains(ev.target as Node)) return
    onCheckboxClick(ev)
    onOpenPlaylistClick(ev)
  })
  document.body.addEventListener('playlist-created', (ev) => {
    const detail = (ev as CustomEvent<{ id?: string }>).detail
    justCreated = detail && detail.id ? detail.id : null
    if (justCreated) toggled.add(justCreated)
    saveOpen()
    const form = document.getElementById('playlist-create-form')
    if (form instanceof HTMLFormElement) form.reset()
  })
  document.body.addEventListener('htmx:beforeSwap', (ev) =>
    holdLateRefresh((ev as CustomEvent<HtmxSwapDetail>).detail ?? {}),
  )
  document.body.addEventListener('htmx:afterSwap', () => {
    if (dragging) endDrag()
    syncSelection()
  })
  // Scroll and refocus only once the swapped tables have their final
  // layout: Alpine re-opens the playlists the operator had expanded a
  // tick after the swap, which moves rows, and a handle inside a list
  // that Alpine has not shown yet cannot take focus.
  document.body.addEventListener('htmx:afterSettle', () => {
    if (!justCreated && !refocus) return
    requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        if (justCreated) {
          const id = justCreated
          justCreated = null
          revealPlaylist(id, false)
        }
        restoreFocus()
      }),
    )
  })
  syncSelection()
}

// For tests: forget everything this module remembers.
export function resetBoardState(): void {
  toggled.clear()
  selectedItems.clear()
  selectedAssets.clear()
  lastChecked = null
  refocus = null
  justCreated = null
  if (dragging) endDrag()
}
