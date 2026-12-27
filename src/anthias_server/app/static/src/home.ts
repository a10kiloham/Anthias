// Assets tab client logic: the add / edit / preview / delete dialogs,
// uploads and the bulk bar. The three tables themselves (ticking,
// drag and drop) are board.ts. Loaded by assets.html as a deferred
// bundle alongside vendor.js, so window.flatpickr is guaranteed to
// exist by the time `requestAnimationFrame` fires the modal binding
// callback.

import type Alpine from 'alpinejs'
import type flatpickrLib from 'flatpickr'
import type { Options as FlatpickrOptions } from 'flatpickr/dist/types/options'

import {
  appEdit,
  appsTab,
  type AppEditData,
  type AppsTabData,
  type EditAsset as AppEditAsset,
} from './apps'
import {
  assetBoardIdle,
  boardBulk,
  bootBoard,
  clearBoardSelection,
  playlistCard,
  type PlaylistCardData,
} from './board'
import {
  type Chunk,
  chunkSizeFromMeta,
  needsChunking,
  planChunks,
} from './home/chunking'
import { uploadErrorMessage, type UploadFailure } from './home/upload-error'

declare global {
  interface Window {
    Alpine: typeof Alpine
    flatpickr: typeof flatpickrLib
    homeApp: () => HomeAppData
    appsTab: () => AppsTabData
    appEdit: (asset: AppEditAsset) => AppEditData
    fallbackCopyToClipboard: (text: string) => boolean
    bulkSucceeded: (event: Event) => boolean
    assetBoardIdle: () => boolean
    playlistCard: (playlistId: string, startOpen: boolean) => PlaylistCardData
  }
}

interface AssetEdit {
  asset_id: string
  name: string | null
  uri: string | null
  mimetype: string | null
  duration: number
  is_enabled: boolean
  nocache: boolean
  skip_asset_check: boolean
  skip_ssl_verify: boolean
  play_days_list: number[]
  play_time_from: string | null
  play_time_to: string | null
  touch_home?: boolean
  metadata?: {
    refresh_interval_s?: number
    headers?: Record<string, string>
    interactive?: boolean
    idle_timeout_s?: number
    allowed_sites?: string[]
  } | null
}

type UploadState = null | 'sending' | 'processing'

interface ToastStoreLike {
  push(
    kind: 'success' | 'error' | 'info',
    message: string,
    ttlMs?: number,
  ): number
}

// Longer than the 4s default in vendor.ts: these are the longest
// strings the store carries and a dismissed toast cannot be brought
// back.
const UPLOAD_ERROR_TOAST_MS = 8000

// Said when a file is dropped on a page that is busy showing something
// else — an edit form, a preview, a delete prompt. Deliberately names
// the way forward rather than the refusal: the file is still on the
// operator's desktop and the gesture works a second later.
const DROP_BLOCKED_MESSAGE =
  'Close this dialog first, then drop your file to upload it.'

// One list a slot can go to: Enabled, or a playlist. Republished by
// the tables partial after every swap (syncTargets) for the bulk bar,
// which sits outside the swapped markup.
interface BoardTarget {
  playlist_id: string
  label: string
  depth: number
}

// One file of an upload batch. `file` is what uploadFiles() sends when
// its turn comes; `status` drives the batch list in the Add modal.
type UploadQueueStatus = 'queued' | 'uploading' | 'done' | 'skipped' | 'failed'
interface UploadQueueItem {
  name: string
  status: UploadQueueStatus
  file: File
}

interface HomeAppData {
  mode: 'add' | 'edit' | null
  // Which pane of the Add modal is showing, and the "From URL" tab's
  // input. Both live here rather than in a nested x-data on the modal
  // so openAdd() can reset them — and so a file dropped on the page can
  // open the modal straight onto the upload pane. Neither is reachable
  // from a child scope.
  tab: 'uri' | 'file' | 'apps' | 'camera'
  addUri: string
  addCameraUri: string
  addCameraName: string
  editAsset: AssetEdit | null
  previewAsset: AssetEdit | null
  pendingDeleteId: string | null
  pendingDeleteName: string
  // Where the asset about to be deleted is still used ("Enabled ×2,
  // Lobby loop"); '' when it is used nowhere.
  pendingDeleteUses: string
  uploadState: UploadState
  uploadProgress: number
  uploadFileName: string
  uploadIndex: number
  uploadTotal: number
  // Every file of the running batch, in upload order, with how far it
  // has got. Shown as a list when the batch holds more than one file,
  // so files that are still waiting their turn are visibly part of it.
  uploadQueue: UploadQueueItem[]
  // True while a file drag is anywhere over the window. Drives the
  // page-wide drop overlay AND the modal dropzone's highlight: a drop
  // lands in the same place wherever it is released, so one flag is
  // the honest thing to bind both to.
  pageDragActive: boolean
  // How many nested elements the drag is currently inside. dragenter
  // and dragleave fire once per element the pointer crosses, so
  // without a counter the overlay would blink off every time the drag
  // moved from one table row to the next.
  pageDragDepth: number
  // Bulk selection / actions (#3046). board.ts owns the ticked rows
  // and publishes them here: selectedIds are library rows (assets),
  // selectedItems are slots in Enabled or a playlist. Never both.
  selectedIds: string[]
  selectedItems: string[]
  targets: BoardTarget[]
  bulkTarget: string
  libraryQuery: string
  bulkEditOpen: boolean
  bulkDeleteOpen: boolean
  init(): void
  openAdd(): void
  openEdit(asset: AssetEdit): void
  openPreview(asset: AssetEdit): void
  openDelete(id: string, name: string, uses?: string): void
  confirmDelete(): void
  closeModal(): void
  closePreview(): void
  closeDelete(): void
  closeBulkDelete(): void
  resetPageDrag(): void
  bindFlatpickr(): void
  uploadFiles(input: HTMLInputElement): Promise<void>
  dropFiles(event: DragEvent): void
  acceptsPageDrop(): boolean
  onPageDragEnter(event: DragEvent): void
  onPageDragOver(event: DragEvent): void
  onPageDragLeave(event: DragEvent): void
  onPageDrop(event: DragEvent): void
  uploadOne(url: string, csrf: string, file: File): Promise<UploadResult>
  sendUpload(opts: UploadRequest): Promise<RawUploadResponse>
  // Bulk selection helpers
  onBoardSelection(event: Event): void
  syncTargets(targets: BoardTarget[]): void
  libraryMatches(name: string | undefined): boolean
  boardBulk(action: string, target?: string): void
  clearSelection(): void
  selectionCount(): number
  selectionLabel(): string
  openBulkEdit(): void
  closeBulkEdit(): void
  onBulkDone(event: Event): void
}

// 'ok'       — file accepted and the asset row was created.
// 'rejected' — server reached, but it refused this file (HTTP 200 +
//              error toast, e.g. invalid type). The toast already
//              informed the user; the batch skips it and carries on.
// 'error'    — transport failure / non-2xx. Aborts the batch, and
//              carries the failure so the toast can say why — see
//              home/upload-error.
type UploadResult =
  | { status: 'ok' }
  | { status: 'rejected' }
  | { status: 'error'; failure: UploadFailure }

// One POST of an upload: the whole file, or one chunk of it.
// `sentBytes` is what preceded it, so progress reads against the
// whole file.
interface UploadRequest {
  url: string
  csrf: string
  body: Blob
  filename: string
  range?: string
  uploadId?: string
  sentBytes: number
  totalBytes: number
}

// One request's outcome, before it means anything. `status` is 0 when
// no response arrived at all. `bodySent` says the browser finished
// handing over the request body, which is what separates "the server
// never saw this chunk" from "the server may have acted on it".
interface RawUploadResponse {
  status: number
  text: string
  trigger: string | null
  bodySent: boolean
  // An expired session answers a 2xx carrying HX-Redirect rather than
  // a 302 an XHR would follow invisibly. Carried here because this
  // handler no longer classifies the response itself: without it the
  // chunk loop cannot see the header at all, and every file over the
  // chunk size would be dropped from the batch with the operator never
  // sent to sign in.
  redirect: string | null
}

// Chunking turns one request into dozens, so one dropped connection
// should not lose an upload the operator has been waiting on.
const CHUNK_RETRIES = 2
const CHUNK_RETRY_DELAY_MS = 500

// An expired session is not a failure of this upload, it is the end of
// the batch: every remaining file answers the same way. Navigating is
// what resolves it; the failure kind exists so a slow navigation still
// explains itself.
function followRedirect(res: RawUploadResponse): UploadResult | null {
  if (!res.redirect) return null
  window.location.href = res.redirect
  return { status: 'error', failure: { kind: 'auth' } }
}

// Resend only what might not fail again — a 4xx is the server's
// considered answer. Staging a chunk is idempotent, so anything that
// goes wrong there is safe to resend.
//
// The final chunk commits: the server renames the partial into place
// and only then answers, so once its body has gone out, neither a
// dropped socket nor a 5xx tells us whether the asset exists. Behind a
// proxy the lost-commit case usually arrives as a gateway 502 or 504
// rather than a socket error, so exempting only `status === 0` would
// leave the common shape of it being resent — into the 409 that says
// the upload cannot be resumed, for an upload that worked.
async function sendWithRetry(
  send: (opts: UploadRequest) => Promise<RawUploadResponse>,
  opts: UploadRequest,
  isFinal: boolean,
): Promise<RawUploadResponse> {
  for (let attempt = 0; ; attempt++) {
    const res = await send(opts)
    const mayHaveCommitted = isFinal && res.bodySent
    const retryable =
      !mayHaveCommitted &&
      (res.status === 0 || (res.status >= 500 && res.status !== 507))
    if (!retryable || attempt === CHUNK_RETRIES) return res
    await new Promise((r) => setTimeout(r, CHUNK_RETRY_DELAY_MS))
  }
}

// Decide what the response to a request that COMMITS means — the
// whole file on the single-shot path, or the last chunk of a split
// one. Both create the asset and answer afterwards, so both carry the
// same ambiguity when the answer does not arrive intact, and both go
// through here so neither can drift from the other.
function interpretFinalResponse(res: RawUploadResponse): UploadResult {
  const authFailure = followRedirect(res)
  if (authFailure) return authFailure
  const kind = fireToastFromHeader(res.trigger)
  // The server's own words where it gave any — the 409 that says to
  // check the asset list, the 507 that names the disk — beat anything
  // derivable from a status code.
  const message = jsonStringField(res.text, 'error')
  if (message) {
    return {
      status: 'error',
      failure: { kind: 'server', message, status: res.status },
    }
  }
  // The bytes went out and nothing intelligible came back: the asset
  // may already exist, so don't report a plain failure and don't send
  // the operator off to upload a second copy. A body that never
  // finished sending cannot have committed, so it falls through.
  if (res.bodySent && (res.status === 0 || res.status >= 500)) {
    return { status: 'error', failure: { kind: 'unconfirmed' } }
  }
  if (res.status === 0) {
    return { status: 'error', failure: { kind: 'network' } }
  }
  if (res.status < 200 || res.status >= 300) {
    // A proxy-generated 413 never reaches Django, so there is no
    // HX-Trigger toast to replay and the status is all there is.
    return { status: 'error', failure: { kind: 'http', status: res.status } }
  }
  // The server validates and may refuse a file with a 200 + error
  // toast (invalid type, missing file). Treat that as a rejected
  // file, not a silent success.
  return { status: kind === 'error' ? 'rejected' : 'ok' }
}

// One string field of a JSON response body — undefined if the body is
// not JSON, lacks the field, or holds a non-string there. The chunk
// endpoint answers with `{upload_id}` on success and `{error}` on
// refusal, and anything else is the server not answering as a chunk
// endpoint at all, which both callers handle the same way.
function jsonStringField(text: string, key: string): string | undefined {
  try {
    const parsed: unknown = JSON.parse(text)
    if (parsed && typeof parsed === 'object' && key in parsed) {
      const value = (parsed as Record<string, unknown>)[key]
      if (typeof value === 'string' && value.length > 0) return value
    }
  } catch {
    // Not JSON: the same answer as a body without the field.
  }
  return undefined
}

// Minted here, not taken from the server: a retry of chunk 0 would
// otherwise arrive with no id, the server would mint a second one, and
// the bytes staged under the first would sit orphaned while the upload
// continued elsewhere.
function newUploadId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

// Whether a drag is carrying files, i.e. whether it is an upload
// gesture at all. Dragging selected text, an image already on the page
// or a link fires the very same events, and `types` is the only thing
// a drag reveals before it is released — dataTransfer.files stays
// empty until the drop, by design.
function dragCarriesFiles(event: DragEvent): boolean {
  const types = event.dataTransfer?.types
  return types ? Array.from(types).includes('Files') : false
}

function metaContent(name: string): string {
  const el = document.querySelector<HTMLMetaElement>(
    `meta[name="${name}"]`,
  )
  return el?.content ?? ''
}

function csrfToken(): string {
  const fromForm = document.querySelector<HTMLInputElement>(
    'input[name=csrfmiddlewaretoken]',
  )
  if (fromForm) return fromForm.value
  const cookieMatch = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/)
  return cookieMatch ? decodeURIComponent(cookieMatch[1]) : ''
}

function modalPickerOptions(input: HTMLInputElement): Partial<FlatpickrOptions> {
  const overlay = input.closest<HTMLElement>('.modal-overlay')
  if (!overlay) return {}
  return {
    // Keep the popup inside x-trap, but outside the card's scrolling
    // container so it isn't clipped at the bottom of a long form.
    appendTo: overlay,
    position(instance) {
      const bounds = input.getBoundingClientRect()
      const calendar = instance.calendarContainer
      const above = bounds.bottom + calendar.offsetHeight + 8 > window.innerHeight
      const top = above ? bounds.top - calendar.offsetHeight - 2 : bounds.bottom + 2
      calendar.style.position = 'fixed'
      calendar.style.top = `${Math.max(8, top)}px`
      const rightEdge = document.documentElement.clientWidth - calendar.offsetWidth - 8
      calendar.style.left = `${Math.max(8, Math.min(bounds.left, rightEdge))}px`
      calendar.classList.toggle('arrowTop', !above)
      calendar.classList.toggle('arrowBottom', above)
    },
  }
}

function homeApp(): HomeAppData {
  return {
    mode: null,
    tab: 'uri',
    addUri: '',
    addCameraUri: '',
    addCameraName: '',
    editAsset: null,
    previewAsset: null,
    pendingDeleteId: null,
    pendingDeleteName: '',
    pendingDeleteUses: '',
    uploadState: null,
    uploadProgress: 0,
    uploadFileName: '',
    uploadIndex: 0,
    uploadTotal: 0,
    uploadQueue: [],
    pageDragActive: false,
    pageDragDepth: 0,
    selectedIds: [],
    selectedItems: [],
    targets: [],
    bulkTarget: '',
    libraryQuery: '',
    bulkEditOpen: false,
    bulkDeleteOpen: false,

    init(this: HomeAppData & { $watch: (k: string, cb: () => void) => void }) {
      // A link with ?edit=<asset id> or ?preview=<asset id> opens that
      // asset's dialog. The library row's own button carries the
      // asset, so click that; then drop the parameter so a reload
      // doesn't reopen the dialog.
      const query = new URLSearchParams(window.location.search)
      const linked: [string | null, string][] = [
        [query.get('edit'), 'Edit'],
        [query.get('preview'), 'Preview'],
      ]
      const [linkedId, linkedButton] = linked.find(([id]) => id) ?? [null, '']
      if (linkedId) {
        window.history.replaceState(null, '', window.location.pathname)
        requestAnimationFrame(() => {
          const row = Array.from(
            document.querySelectorAll<HTMLElement>(
              'li.library-row[data-asset-id]',
            ),
          ).find(r => r.dataset.assetId === linkedId)
          row
            ?.querySelector<HTMLElement>(`button[title="${linkedButton}"]`)
            ?.click()
        })
      }
      // Re-bind Flatpickr every time the edit modal opens. The
      // <template x-if> doesn't mount its children until the
      // expression is true, so defer to the next animation frame
      // (after Alpine has actually inserted the form into the DOM)
      // before querying for inputs.
      this.$watch('editAsset', () =>
        requestAnimationFrame(() => this.bindFlatpickr()),
      )
      // The bulk-edit modal reuses the same .js-flatpickr-* inputs and
      // is also gated behind an x-if, so bind on open the same way.
      this.$watch('bulkEditOpen', () =>
        requestAnimationFrame(() => this.bindFlatpickr()),
      )
    },

    bindFlatpickr() {
      if (!window.flatpickr) return
      const use24 = metaContent('anthias-use-24h') === 'true'

      // Alpine seeds the inputs with ISO strings (play_time_from =
      // "09:30") because that's what the server hands us. Parse the
      // seed into a Date here and hand it to Flatpickr via setDate();
      // leaving the raw ISO string as the input value would make
      // Flatpickr fail to parse it against the user-format mask and
      // display garbage.
      const seedTimeOnly = (raw: string): Date | null => {
        if (!raw) return null
        const m = raw.match(/^(\d{1,2}):(\d{2})/)
        if (!m) return null
        const d = new Date()
        d.setHours(parseInt(m[1], 10), parseInt(m[2], 10), 0, 0)
        return d
      }

      // js- prefix avoids the collision with flatpickr's own
      // .flatpickr-time internal class (max-height: 40px), which
      // otherwise capped our floating-label inputs at 40px instead
      // of the .app-floating 3.6rem height.
      document
        .querySelectorAll<HTMLInputElement>('.js-flatpickr-time')
        .forEach((el) => {
          const fp = (el as { _flatpickr?: { destroy: () => void } })
            ._flatpickr
          if (fp) fp.destroy()
          const seed = seedTimeOnly(el.value)
          const inst = window.flatpickr(el, {
            ...modalPickerOptions(el),
            enableTime: true,
            noCalendar: true,
            time_24hr: use24,
            dateFormat: use24 ? 'H:i' : 'h:i K',
            allowInput: true,
          })
          if (seed) (inst as { setDate: (d: Date, fire: boolean) => void }).setDate(seed, false)
        })
    },

    openAdd() {
      this.mode = 'add'
      this.editAsset = null
      // The modal is only hidden (x-show), never torn down, so whatever
      // the last Add left behind is still sitting there on the next
      // open — the previous asset's URL in the input above all.
      // Reset the whole Add pane here rather than in closeModal(): open
      // is the one path every entry point goes through, so the form is
      // fresh however the last one ended.
      this.addUri = ''
      this.addCameraUri = ''
      this.addCameraName = ''
      // Exception: an upload the operator hid with the modal still runs,
      // and its progress UI lives on the file tab. Reopening is how they
      // check on it, so go there — the tab they happened to be looking
      // at when they hid the modal (the tab strip stays clickable during
      // a batch) is not where the progress is.
      this.tab = this.uploadState ? 'file' : 'uri'
      // The Apps pane is its own component (appsTab in apps.ts), so it
      // resets itself off this event — otherwise a reopened modal is
      // still parked on the last app's filled-in config form.
      window.dispatchEvent(new CustomEvent('add-modal-open'))
    },
    openEdit(asset: AssetEdit) {
      this.mode = 'edit'
      this.editAsset = asset
    },
    openPreview(asset: AssetEdit) {
      this.previewAsset = asset
    },
    openDelete(id: string, name: string, uses = '') {
      this.pendingDeleteId = id
      this.pendingDeleteName = name || ''
      this.pendingDeleteUses = uses
    },
    // The confirmation's Delete button. Posted through htmx so the
    // tables are swapped in place (the row goes, the page does not
    // reload) and the server's toast rides the response.
    confirmDelete(this: HomeAppData) {
      const id = this.pendingDeleteId
      if (!id) return
      this.closeDelete()
      void (window as unknown as { htmx: HtmxAjax }).htmx.ajax(
        'POST',
        `/assets/${encodeURIComponent(id)}/delete/`,
        {
          target: '#asset-table',
          swap: 'outerHTML',
          values: { csrfmiddlewaretoken: csrfToken() },
        },
      )
    },
    closeModal() {
      // Hiding the modal during an in-flight upload (Hide button, Esc,
      // backdrop click) must NOT touch the upload state. uploadFiles()
      // owns uploadState for the whole batch and clears it when the
      // last file lands; wiping it here mid-batch would disarm the
      // re-entry guard (a reopened modal could start a second batch
      // that races the first over the shared progress/index fields)
      // and tear down the progress UI while files are still uploading.
      // Only reset when nothing is in flight — by then it's a no-op
      // anyway.
      this.mode = null
      this.editAsset = null
      this.resetPageDrag()
      if (!this.uploadState) {
        this.uploadProgress = 0
        this.uploadFileName = ''
        this.uploadIndex = 0
        this.uploadTotal = 0
        this.uploadQueue = []
      }
    },
    closePreview(this: HomeAppData) {
      this.previewAsset = null
      this.resetPageDrag()
    },
    // The delete-confirm and bulk-delete overlays used to close by
    // assigning their flag inline from the template (four call sites
    // each: Escape, backdrop, the X, Cancel). They go through a method
    // so closing them clears the drag state like every other overlay —
    // an inline assignment cannot.
    closeDelete(this: HomeAppData) {
      this.pendingDeleteId = null
      this.resetPageDrag()
    },
    closeBulkDelete(this: HomeAppData) {
      this.bulkDeleteOpen = false
      this.resetPageDrag()
    },
    // Every overlay close path calls this. A drag cancelled with
    // Escape, or an overlay closed before the browser delivers the
    // matching dragleave, otherwise leaves the page believing a drag
    // is still in progress: the next Add shows its dropzone lit, and
    // the page overlay / preview-iframe shield can stay armed
    // indefinitely. A genuine ongoing drag re-arms both on the next
    // dragover, so resetting here costs nothing.
    resetPageDrag(this: HomeAppData) {
      this.pageDragActive = false
      this.pageDragDepth = 0
    },

    // --- Bulk selection (#3046) ---------------------------------------
    // board.ts owns the ticked rows (it has to: the tables are swapped
    // wholesale and it restores the ticks afterwards) and sends them
    // here on every change, for the bulk bar, the bulk-edit modal and
    // the bulk-delete confirmation to read.
    onBoardSelection(event) {
      const detail = (
        event as CustomEvent<{ items?: string[]; assets?: string[] }>
      ).detail
      this.selectedItems = detail?.items ?? []
      this.selectedIds = detail?.assets ?? []
    },
    syncTargets(targets) {
      this.targets = targets
      if (!targets.some((t) => t.playlist_id === this.bulkTarget)) {
        // Enabled is listed first: the common case is "play these".
        this.bulkTarget = targets[0]?.playlist_id ?? ''
      }
    },
    // The All-assets search box. Matched against the row's lower-cased
    // name; an empty box shows everything.
    libraryMatches(name) {
      const query = this.libraryQuery.trim().toLowerCase()
      return !query || (name ?? '').includes(query)
    },
    boardBulk(action, target) {
      boardBulk(action, target ?? '')
    },
    clearSelection() {
      clearBoardSelection()
    },
    selectionCount() {
      return this.selectedIds.length + this.selectedItems.length
    },
    selectionLabel() {
      const assets = this.selectedIds.length
      if (assets) return `${assets} ${assets === 1 ? 'asset' : 'assets'}`
      const rows = this.selectedItems.length
      return `${rows} ${rows === 1 ? 'row' : 'rows'}`
    },
    openBulkEdit() {
      this.bulkEditOpen = true
    },
    closeBulkEdit(this: HomeAppData) {
      this.bulkEditOpen = false
      this.resetPageDrag()
    },
    // Bridged from the bulk forms' hx-on::after-request via a global
    // window 'bulk-done' CustomEvent (hx-on runs in global scope and
    // can't reach Alpine methods — same dispatch-to-window bridge the
    // Add modal uses for 'asset-saved'). Only fires on a real success
    // (window.bulkSucceeded gates it), so a rejected edit leaves the
    // selection and modal intact. detail flags say which modal to close.
    onBulkDone(event) {
      const detail =
        (event as CustomEvent<{ closeDelete?: boolean; closeEdit?: boolean }>)
          .detail || {}
      this.clearSelection()
      if (detail.closeDelete) this.closeBulkDelete()
      if (detail.closeEdit) this.closeBulkEdit()
    },

    // Multi-file upload (issue #3045). The server's assets_upload
    // endpoint reads exactly one file per request
    // (request.FILES.get('file_upload')), so a single htmx form POST —
    // which would carry every selected file in the multipart body —
    // would still only create one asset. uploadFiles() instead uploads
    // the batch sequentially, one XHR (one file) per request. Driving
    // it from JS (instead of hx-post on the <form>) is also what makes
    // "X of N" progress and per-file failure handling possible. Mirrors
    // the pre-#2818 React behaviour added in #2778.
    async uploadFiles(input: HTMLInputElement) {
      const files = input.files ? Array.from(input.files) : []
      const form = input.form
      if (!files.length || !form) {
        input.value = ''
        return
      }
      const added: UploadQueueItem[] = files.map((file) => ({
        name: file.name,
        status: 'queued',
        file,
      }))
      // A drop or selection made while a batch is still running joins
      // it: the files go on the end of the queue and the loop below,
      // which re-reads the queue's length every pass, uploads them in
      // turn. They used to be discarded, so dragging files in one after
      // another uploaded only the first.
      if (this.uploadState) {
        this.uploadQueue.push(...added)
        this.uploadTotal = this.uploadQueue.length
        input.value = ''
        return
      }
      const url = form.getAttribute('action') || ''
      const csrf =
        form.querySelector<HTMLInputElement>(
          'input[name=csrfmiddlewaretoken]',
        )?.value || csrfToken()

      this.uploadQueue = added
      this.uploadTotal = added.length
      // The input is free again from here on, so the same files can be
      // picked a second time and more can be added mid-batch.
      input.value = ''
      let succeeded = 0
      let failure: UploadFailure | null = null
      for (let i = 0; i < this.uploadQueue.length; i++) {
        const item = this.uploadQueue[i]
        this.uploadIndex = i + 1
        this.uploadFileName = item.name
        item.status = 'uploading'
        const result = await this.uploadOne(url, csrf, item.file)
        if (result.status === 'error') {
          // Transport failure — something's wrong with the request
          // itself, so stop the batch rather than hammering on.
          item.status = 'failed'
          failure = result.failure
          break
        }
        // 'rejected' files already surfaced their own server toast;
        // skip them and keep uploading the rest of the selection.
        if (result.status === 'ok') {
          item.status = 'done'
          succeeded += 1
        } else {
          item.status = 'skipped'
        }
      }

      // Drop the progress UI.
      this.uploadQueue = []
      this.uploadState = null
      this.uploadProgress = 0
      this.uploadFileName = ''
      this.uploadIndex = 0
      this.uploadTotal = 0

      if (failure) {
        // Every outcome that tells the operator the asset may already
        // be there — ours, and the server's own 409 — is unactionable
        // with the Add modal sitting on top of the asset list.
        const mayAlreadyExist =
          failure.kind === 'unconfirmed' ||
          (failure.kind === 'server' && failure.status === 409)
        if (mayAlreadyExist) this.mode = null
        const store = window.Alpine.store('toasts') as
          | ToastStoreLike
          | undefined
        store?.push(
          'error',
          uploadErrorMessage(failure),
          UPLOAD_ERROR_TOAST_MS,
        )
      }
      if (succeeded > 0) {
        this.mode = null
        // The per-file responses each fan out a WebSocket refresh
        // nudge, but force one final swap so the new rows land
        // immediately even when the socket is unavailable.
        const htmx = (
          window as unknown as {
            htmx?: { trigger: (target: string, event: string) => void }
          }
        ).htmx
        htmx?.trigger('body', 'refresh-assets')
      }
    },

    // Drag-and-drop entry point. Assigns the dropped FileList to the
    // hidden <input> (so input.form / re-select still behave) and runs
    // it through the same sequential uploadFiles() batch path the
    // input's change event uses.
    // A drop that arrives mid-batch is added to the running batch
    // there.
    dropFiles(event: DragEvent) {
      const dropped = event.dataTransfer?.files
      if (!dropped || !dropped.length) return
      const input = document.getElementById(
        'add-file',
      ) as HTMLInputElement | null
      if (!input) return
      input.files = dropped
      void this.uploadFiles(input)
    },

    // --- Page-wide drag and drop --------------------------------------
    // Dropping a file anywhere on the home page uploads it.
    // Only the dropzone inside the Add-asset modal used to take drops,
    // so the gesture everybody actually tries first — drag a video
    // straight onto the asset list — hit the browser's own default and
    // navigated the tab away to the local file, losing the page.
    //
    // The listeners are bound with Alpine's .window modifier, so this
    // is one handler set for the whole page rather than a drop target
    // per region.

    // Whether the page is listening for a drop at all. Bound by the
    // overlay as well as consulted by the drop handler, so the two
    // cannot drift: an overlay promising "drop to upload" over a modal
    // that then ignores the drop is worse than no overlay at all.
    // A batch already in flight is deliberately NOT a refusal here —
    // the drop still opens the modal onto the running upload, which is
    // the answer to "why was my file ignored". The overlay reads
    // uploadState itself and says so before the drop.
    acceptsPageDrop(this: HomeAppData) {
      // Each of these owns the screen with an overlay of its own, and a
      // file released over one is not aimed at the asset list. Opening
      // the Add modal underneath would also bury whatever the operator
      // was in the middle of.
      return (
        this.mode !== 'edit' &&
        !this.previewAsset &&
        !this.bulkEditOpen &&
        !this.bulkDeleteOpen &&
        !this.pendingDeleteId
      )
    },

    onPageDragEnter(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Claim the drag. A drop only fires on a target that cancelled
      // the preceding dragenter/dragover — without this the browser
      // keeps the drag for itself and opens the file.
      event.preventDefault()
      this.pageDragDepth += 1
      this.pageDragActive = true
    },

    // Fires continuously while the drag moves, so it stays free of
    // reactive writes except the one that recovers a highlight we
    // never got to raise (a dragenter swallowed by an element that
    // stopped propagation, or a drag that began off-window).
    onPageDragOver(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      event.preventDefault()
      if (!this.pageDragActive) {
        this.pageDragActive = true
        // Seed the counter as well. Re-arming with a depth of 0 leaves
        // the next enter/leave pair (the pointer crossing one table
        // row) running 0 -> 1 -> 0, which hides the overlay while the
        // file is still over the page; it would only come back on the
        // following dragover, so the highlight flickers for the rest
        // of the drag. Math.max keeps a genuine deeper nesting intact.
        this.pageDragDepth = Math.max(1, this.pageDragDepth)
      }
    },

    onPageDragLeave(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Floor at zero: a dragleave with no matching dragenter (the
      // recovery case above) would otherwise push the counter negative
      // and leave the overlay stuck on for the rest of the session.
      this.pageDragDepth = Math.max(0, this.pageDragDepth - 1)
      if (this.pageDragDepth === 0) this.pageDragActive = false
    },

    onPageDrop(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Claimed even when the drop is refused below: whatever is on
      // screen, letting the browser navigate to the dropped file would
      // throw the page away.
      event.preventDefault()
      this.pageDragDepth = 0
      this.pageDragActive = false
      if (!this.acceptsPageDrop()) {
        // Every dragover on the page is cancelled, so the cursor has
        // been promising the operator a drop target the whole way in.
        // Refusing in silence after that reads as a file that
        // evaporated — say which way out of it.
        const store = window.Alpine?.store('toasts') as
          | ToastStoreLike
          | undefined
        store?.push('info', DROP_BLOCKED_MESSAGE)
        return
      }
      // The batch's progress UI lives in the Add modal's upload pane,
      // so open it there: a dropped file reports "File 2 of 5 · 40%"
      // exactly as a picked one does, and uploadFiles() closes the
      // modal again once the last file lands. A drop arriving while a
      // batch is already running joins that batch, and opening the
      // modal shows it: the new files appear at the end of its list.
      //
      // Through openAdd() only when the modal is not already up, so a
      // drop gets the same reset every other way in does (a stale URL
      // in the From-URL box, the Apps pane parked on the last config
      // form). Reopening one that is already open would wipe what the
      // operator is part-way through typing into it — the drop moves
      // them to the upload pane, and the URL they had half-entered is
      // still there when they come back.
      if (this.mode !== 'add') this.openAdd()
      this.tab = 'file'
      this.dropFiles(event)
    },

    // POST a single file and resolve an UploadResult: 'ok' on a 2xx
    // with no error toast, 'rejected' on a 2xx carrying an error toast
    // (server refused the file), 'error' on a non-2xx or transport
    // failure. Server toasts ("reading metadata…" / "Uploaded X" /
    // "Invalid file type") ride back on the HX-Trigger header — we
    // replay them here since this isn't an htmx-managed request.
    // Progress flips to "processing" once the bytes are up (the server
    // still has to write to disk + ffprobe).
    // POST one request of an upload: the whole file, or one chunk of
    // it. Resolves the raw response so the caller can decide what a
    // given status means for a chunk versus a final commit.
    sendUpload(
      this: HomeAppData,
      opts: UploadRequest,
    ): Promise<RawUploadResponse> {
      return new Promise<RawUploadResponse>((resolve) => {
        const xhr = new XMLHttpRequest()
        xhr.open('POST', opts.url)
        xhr.setRequestHeader('X-CSRFToken', opts.csrf)
        // Mark as an htmx request so assets_upload returns the table
        // partial (+ HX-Trigger toast) instead of a full-page redirect.
        xhr.setRequestHeader('HX-Request', 'true')
        if (opts.range) xhr.setRequestHeader('Content-Range', opts.range)
        if (opts.uploadId) xhr.setRequestHeader('X-Upload-Id', opts.uploadId)
        this.uploadState = 'sending'
        let bodySent = false
        // Fires once the whole request body has gone out — before any
        // response, and regardless of what comes back.
        xhr.upload.addEventListener('load', () => {
          bodySent = true
        })
        xhr.upload.addEventListener('progress', (ev) => {
          if (!ev.lengthComputable || opts.totalBytes === 0) return
          // Against the whole file, not this request: otherwise a
          // chunked upload would run 0-100% once per chunk.
          const done = opts.sentBytes + ev.loaded
          this.uploadProgress = Math.min(
            99,
            Math.round((done / opts.totalBytes) * 100),
          )
          if (done >= opts.totalBytes) this.uploadState = 'processing'
        })
        xhr.addEventListener('load', () => {
          // Not hardcoded true: a proxy enforcing a body limit answers
          // and closes while the browser is still writing, so a
          // response can arrive with the body unfinished — the one
          // case this flag exists to catch.
          resolve({
            status: xhr.status,
            text: xhr.responseText,
            trigger: xhr.getResponseHeader('HX-Trigger'),
            bodySent,
            redirect: xhr.getResponseHeader('HX-Redirect'),
          })
        })
        // No response at all (dropped connection, DNS, TLS): status is
        // 0 here, so it is not an HTTP failure.
        const failed = () =>
          resolve({
            status: 0,
            text: '',
            trigger: null,
            bodySent,
            redirect: null,
          })
        xhr.addEventListener('error', failed)
        xhr.addEventListener('abort', failed)
        const fd = new FormData()
        fd.append('csrfmiddlewaretoken', opts.csrf)
        fd.append('file_upload', opts.body, opts.filename)
        xhr.send(fd)
      })
    },

    async uploadOne(
      this: HomeAppData,
      url: string,
      csrf: string,
      file: File,
    ): Promise<UploadResult> {
      this.uploadProgress = 0
      const chunkSize = chunkSizeFromMeta(
        metaContent('anthias-upload-chunk-mb') || null,
      )

      if (!needsChunking(file.size, chunkSize)) {
        const res = await this.sendUpload({
          url,
          csrf,
          body: file,
          filename: file.name,
          sentBytes: 0,
          totalBytes: file.size,
        })
        return interpretFinalResponse(res)
      }

      const chunks = planChunks(file.size, chunkSize)
      const uploadId = newUploadId()

      // A 413 means something in front of the device refused this
      // request. On the single-shot path that is "your file is too
      // large"; here the file has already been split, so the honest
      // answer names the chunk size instead.
      const named = (result: UploadResult): UploadResult =>
        result.status === 'error' &&
        result.failure.kind === 'http' &&
        result.failure.status === 413
          ? { status: 'error', failure: { kind: 'chunk-too-large' } }
          : result

      const sendChunk = (
        chunk: Chunk,
        isFinal: boolean,
      ): Promise<RawUploadResponse> =>
        sendWithRetry(
          (opts) => this.sendUpload(opts),
          {
            url,
            csrf,
            // Re-wrapped with the file's own type: File.slice()
            // reports application/octet-stream, and the server reads
            // that type to catch an extension that lies (a HEIC
            // renamed .jpg) — without it, normalisation is skipped and
            // the asset renders blank.
            body: new Blob([file.slice(chunk.start, chunk.end + 1)], {
              type: file.type,
            }),
            filename: file.name,
            range: chunk.header,
            uploadId,
            sentBytes: chunk.start,
            totalBytes: file.size,
          },
          isFinal,
        )

      // All but the last only stage bytes; the server acknowledges
      // each with the upload id and nothing else.
      for (const chunk of chunks.slice(0, -1)) {
        const res = await sendChunk(chunk, false)
        if (res.status < 200 || res.status >= 300) {
          // The server's own wording where it gave one; the status
          // code is the fallback. No ambiguity to weigh here: a
          // staging chunk commits nothing.
          const message = jsonStringField(res.text, 'error')
          return named({
            status: 'error',
            failure: message
              ? { kind: 'server', message, status: res.status }
              : res.status === 0
                ? { kind: 'network' }
                : { kind: 'http', status: res.status },
          })
        }
        // A 200 that is not the acknowledgement is the server
        // refusing the file (wrong type, nothing uploaded) and
        // answering with the asset table and its own toast: one file
        // rejected, not a transport failure. Replay and carry on, as
        // single-shot does.
        if (jsonStringField(res.text, 'upload_id') === undefined) {
          const authFailure = followRedirect(res)
          if (authFailure) return authFailure
          // Only a rejection if the server actually said so.
          // fireToastFromHeader pushes nothing when there is no
          // HX-Trigger, so treating every unrecognised 2xx as a
          // rejection drops the file with no asset, no error and a
          // progress bar that completed — which is what a login page,
          // a captive portal or a proxy's own 200 looks like here.
          const kind = fireToastFromHeader(res.trigger)
          if (kind === null) {
            return {
              status: 'error',
              failure: { kind: 'http', status: res.status },
            }
          }
          return { status: 'rejected' }
        }
      }

      // The last carries the final byte, so it creates the asset.
      return named(
        interpretFinalResponse(await sendChunk(chunks[chunks.length - 1], true)),
      )
    },
  }
}

// Replay a server HX-Trigger toast payload through the global store
// and return its kind. htmx does this automatically for hx-* requests;
// the file-upload path uses raw XHR (see uploadFiles), so we parse it
// by hand. The returned kind lets uploadOne treat a server-side
// rejection (HTTP 200 + an error toast — e.g. invalid file type) as a
// failed file rather than a silent success.
function fireToastFromHeader(
  header: string | null,
): 'success' | 'error' | 'info' | null {
  if (!header) return null
  try {
    const parsed = JSON.parse(header) as {
      toast?: { kind?: 'success' | 'error' | 'info'; message?: string }
      'review-cta'?: unknown
    }
    // The upload path is raw XHR, so htmx never sees this header and
    // can't dispatch the `review-cta` event for us the way it does for
    // the hx-* URL/App forms. Replay it by hand so the nudge surfaces
    // after a qualifying file upload too.
    if (parsed?.['review-cta']) {
      window.dispatchEvent(new CustomEvent('review-cta'))
    }
    const toast = parsed?.toast
    if (toast?.message) {
      const store = window.Alpine.store('toasts') as ToastStoreLike | undefined
      store?.push(toast.kind || 'info', toast.message)
      return toast.kind || 'info'
    }
  } catch {
    // Header was a bare event name, not JSON, or carried no toast —
    // nothing to surface.
  }
  return null
}

// Tracks the assets that were `is_processing=true` on the previous
// render of the asset table. After every htmx swap we diff the current
// processing set against this snapshot; any asset that left the set
// (probe finished) gets a "Processing complete" toast with the
// resolved duration. Lives on `window` so the htmx event listener
// installed once at page load can reach it across re-renders.
declare global {
  interface Window {
    __anthiasProcessing?: Set<string>
  }
}

function snapshotProcessing(): Set<string> {
  const next = new Set<string>()
  document
    .querySelectorAll<HTMLElement>(
      'li.library-row[data-asset-id][data-processing="true"]',
    )
    .forEach((row) => {
      const id = row.dataset.assetId
      if (id) next.add(id)
    })
  return next
}

function diffProcessingAndToast(prev: Set<string>): void {
  const store = window.Alpine?.store('toasts') as
    | { push: (k: 'success' | 'error' | 'info', m: string) => number }
    | undefined
  if (!store) return
  // Find rows that *were* processing last time and are no longer in
  // the processing set now. A row that's been entirely removed (e.g.
  // operator deleted it) is also dropped from the set silently — no
  // toast for that since assets_delete already fires its own.
  prev.forEach((id) => {
    const row = document.querySelector<HTMLElement>(
      `li.library-row[data-asset-id="${CSS.escape(id)}"]`,
    )
    if (!row) return
    if (row.dataset.processing === 'true') return
    const name = row.dataset.name || 'video'
    const duration = parseInt(row.dataset.duration || '0', 10)
    const suffix = duration > 0 ? ` — ${humanizeDuration(duration)}` : ''
    store.push('success', `Analysed ${name}${suffix}`)
  })
}

function humanizeDuration(total: number): string {
  if (total <= 0) return '0s'
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const seconds = total % 60
  if (hours) return minutes ? `${hours}h ${minutes}m` : `${hours}h`
  if (minutes) return seconds ? `${minutes}m ${seconds}s` : `${minutes}m`
  return `${seconds}s`
}

function installProcessingToastWatcher(): void {
  if (window.__anthiasProcessing !== undefined) return
  window.__anthiasProcessing = snapshotProcessing()
  document.body.addEventListener('htmx:afterSwap', (ev) => {
    const target = (ev as CustomEvent<{ target?: Element }>).detail?.target
    if (!target) return
    if (
      !(target instanceof Element) ||
      !target.querySelector('li.library-row[data-asset-id]')
    ) {
      return
    }
    const prev = window.__anthiasProcessing ?? new Set<string>()
    diffProcessingAndToast(prev)
    window.__anthiasProcessing = snapshotProcessing()
  })
}

type HtmxAjax = {
  ajax: (
    verb: string,
    url: string,
    context: { target: string; swap: string; values: Record<string, string> },
  ) => Promise<void>
}

// Plain-HTTP clipboard fallback. navigator.clipboard.writeText only
// resolves on secure origins (HTTPS or localhost); Anthias devices
// serve the dashboard over plain HTTP on the LAN by default, so
// invoking writeText() there throws "writeText is not a function" or
// rejects with SecurityError. The deprecated execCommand('copy') path
// still works from a user gesture in every browser we ship to.
function fallbackCopyToClipboard(text: string): boolean {
  const ta = document.createElement('textarea')
  ta.value = text
  // Off-screen but in the layout, so .select() works without
  // flashing the input.
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.top = '0'
  ta.style.left = '0'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  ta.setSelectionRange(0, text.length)
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch {
    ok = false
  }
  document.body.removeChild(ta)
  return ok
}
window.fallbackCopyToClipboard = fallbackCopyToClipboard

// Did a bulk request actually succeed? The bulk endpoints return 200
// even when they refuse the input (bad date, partial window, blank
// duration, "nothing to change", empty/stale selection) and just ride
// an error/info toast on the HX-Trigger header. The bulk forms call
// this from hx-on::after-request — which runs in GLOBAL scope, not
// Alpine's — so it lives on window rather than as a component method.
// True only on a 2xx whose toast is absent or kind 'success'.
function bulkSucceeded(event: Event): boolean {
  const detail = (
    event as CustomEvent<{ successful?: boolean; xhr?: XMLHttpRequest }>
  ).detail
  if (!detail?.successful || !detail.xhr) return false
  const header = detail.xhr.getResponseHeader('HX-Trigger')
  if (!header) return true
  try {
    const kind = (JSON.parse(header) as { toast?: { kind?: string } })?.toast
      ?.kind
    return kind === undefined || kind === 'success'
  } catch {
    return true
  }
}
window.bulkSucceeded = bulkSucceeded

window.homeApp = homeApp
window.assetBoardIdle = assetBoardIdle
window.playlistCard = playlistCard
window.appsTab = appsTab
window.appEdit = appEdit

function bootHomePage(): void {
  installProcessingToastWatcher()
  bootBoard()
}

// Mirrors the vendor.ts pattern: subscribe to BOTH DOMContentLoaded
// and load so a dynamically-injected bundle (readyState already
// 'interactive', DCL already fired) still boots via the load event.
// The `booted` guard de-dupes the normal-load case where both fire.
let booted = false
function bootOnce(): void {
  if (booted) return
  booted = true
  bootHomePage()
}

if (document.readyState === 'complete') {
  bootOnce()
} else {
  document.addEventListener('DOMContentLoaded', bootOnce, { once: true })
  window.addEventListener('load', bootOnce, { once: true })
}
