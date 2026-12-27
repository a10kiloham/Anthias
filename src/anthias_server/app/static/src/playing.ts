// The Playing tab. The page is read-only and polls itself every 5 s
// (hx-swap="outerHTML" on #playing), which tears down the Alpine
// components with it. Which playlists the operator opened therefore
// lives here, for the tab's lifetime.
//
// Wrapped in a function on purpose: this file has no imports, so the
// browser runs the bundle as a plain script and anything declared at
// the top level would land beside window.open and friends.
;(() => {
  const OPEN_KEY = 'anthias.playing.openPlaylists'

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

  const openRows = loadOpen()

  function saveOpen(): void {
    try {
      window.sessionStorage.setItem(OPEN_KEY, JSON.stringify([...openRows]))
    } catch {
      // Private mode or a full store: the rows simply start closed.
    }
  }

  interface PlayingRowData {
    open: boolean
    init(): void
  }

  // One playlist row of the sequence. `id` is its slot's id, so the
  // same playlist stays open across polls and page loads.
  function playingRow(id: string): PlayingRowData {
    return {
      open: openRows.has(id),
      init(
        this: PlayingRowData & {
          $watch: (key: string, cb: (value: boolean) => void) => void
        },
      ) {
        this.$watch('open', (value) => {
          if (value) openRows.add(id)
          else openRows.delete(id)
          saveOpen()
        })
      },
    }
  }

  ;(window as unknown as { playingRow: typeof playingRow }).playingRow =
    playingRow
})()
