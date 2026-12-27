# Playing / Assets redesign

Operator request (2026-12-27): the combined "Live Overview and Asset
Management" page is cluttered. Split it into a read-only **Playing**
tab and an **Assets** tab where everything is edited. Enabling and
disabling must be one gesture.

## The model the operator sees

- **Enabled** is the play sequence. It is a special playlist (the
  Default playlist). A row is one *slot*: an asset, or a playlist.
- **Playlists** are reusable groups. A playlist is either in Enabled
  (it plays) or not. A playlist can hold assets and sub-playlists.
- **All assets** is the library: every file, once.
- An asset plays when it has a slot in Enabled or in a playlist that
  is in Enabled. The same asset may hold several slots; each slot has
  its own duration and loops, the name is shared.
- `x` on a slot removes that slot only. The file is never deleted that
  way. `x` on a library row deletes the asset itself, always behind a
  confirmation that lists where it is still used.

## Pages

| Tab | URL | Content |
|-----|-----|---------|
| Playing | `/` (`home`) | Now-playing card with Previous / Next arrows and the `Next:` legend. Under it the Enabled sequence as plain text rows; the slot on screen is outlined; a playlist row has a chevron that expands it in place. Nothing is editable. Polls every 5 s. |
| Assets | `/assets/` (`assets`) | Three sections: Enabled, Playlists, All assets. Add asset / New playlist in the header. |

`/playlists/` redirects to `/assets/`.

## Assets page

Every row in all three sections is the same component: grip, tickbox,
thumbnail, name, duration, loops, actions. One pointer-drag engine
(`board.ts`, grown out of `playlists.ts`) serves all three.

- **Enabled**: Default's items. Asset slots, and playlist rows for
  top-level playlists with `is_enabled`. Playlist rows are references
  (name, item count, runtime); their content is edited in Playlists.
- **Playlists**: one collapsible card per top-level playlist (a child
  of Default, enabled or not), badge `In Enabled` / `Not playing`,
  a switch to put it in or take it out of Enabled, active hours,
  repeat, delete. Sub-playlists are rows inside the card that expand
  in place.
- **All assets**: ordered by `Asset.library_order` (new column,
  newest first by default, drag to rearrange). Shows where each asset
  is used. `+` adds it to Enabled in one tap.

Drag rules: library row -> Enabled or a playlist adds a slot; slot ->
another list moves it (Alt/Ctrl copies); slot -> All assets removes
it; playlist card -> Enabled plays it; playlist -> playlist nests it;
sub-playlist -> Playlists section makes it top-level.

Bulk bar: slots ticked -> Remove, Duplicate, Move / Copy to. Library
rows ticked -> Add to (Enabled or a playlist), Edit, Delete. Ticking
in one kind clears the other.

## Data

- `Asset.is_enabled` stays on the wire for every API version, and the
  evaluator still requires it. Nothing about it changes for an API
  client. On the Assets page it follows slots, and only the web UI's
  own code paths do that: adding an asset from the library switches it
  on, removing its last slot switches it off
  (`helpers._switch_on` / `switch_off_unscheduled`).
- A row whose asset is off while it still holds a slot (an API client
  disabled it, or created it disabled) renders dimmed with an `Off`
  chip that switches the asset back on.
- An API client that sets `is_enabled=true` on an asset with no slot
  gets one appended to Enabled: `Asset.save` notices the False -> True
  switch and the post_save hook adds the slot. Any other save leaves
  slots alone.
- Top-level playlists: in Enabled iff `Playlist.is_enabled`. Nesting
  or dropping into Enabled sets it; `x` on its Enabled row or
  un-nesting clears it. The evaluator is unchanged.
- Migration 0017: add `library_order`; delete the slots of assets that
  are disabled today (they do not play; they stay in the library);
  re-home any parentless playlist under Default.
- Viewer `playback_state` reply gains `current_occurrence_id` and
  `next_occurrence_id` so the Playing tab outlines the exact slot.

## Endpoints

- `POST /playlists/items/` (`playlist_items_action`) takes `move`,
  `copy`, `duplicate`, `remove` and the new `add` (`ids` = asset ids,
  a target list, an optional row to land before). `remove` deletes an
  asset slot and parks a playlist row (switched off; a sub-playlist
  first becomes top-level). There is no separate park action: the `x`
  on a playlist row, and dropping a sub-playlist on the Playlists
  section, are both `remove`.
- An asset that is still processing, or whose processing failed, is
  refused a new slot.
- `POST /assets/library-order/` persists the library order.
- Every write answers with the board partial (`#asset-table`).
- `GET /_partials/playing/` is the Playing tab's poll.
