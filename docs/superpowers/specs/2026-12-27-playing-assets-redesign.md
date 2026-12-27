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
  Nesting is one level deep: a sub-playlist holds assets only, and a
  playlist that holds one cannot itself go inside another.
- **All assets** is the library: every file, once.
- An asset plays when it has a slot in Enabled or in a playlist that
  is in Enabled. The same asset may hold several slots; each slot has
  its own duration and loops, the name is shared.
- Shuffle is a switch on each list: Enabled, every playlist, every
  sub-playlist. A list that shuffles plays its own rows in a random
  order, new on every pass. A playlist is one row of the list it is
  in, so it stays together and follows its own switch inside.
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
it; playlist card -> Enabled plays it; playlist -> playlist nests it
(one level; where it may not go no drop place is offered and the label
beside the pointer says why); sub-playlist -> Playlists section makes
it top-level. A playlist that rows are put into opens, so the operator
sees where they went.

Bulk bar: slots ticked -> Remove, Duplicate, Move / Copy to. Library
rows ticked -> Add to (Enabled or a playlist), Edit, Delete. Ticking
in one kind clears the other.

## How this compares (checked 2026-12-27)

Checked against the help pages of Spotify, Apple Music, YouTube and
Plex, and of the signage platforms Yodeck, OptiSigns, ScreenCloud,
Xibo, Samsung MagicINFO, TelemetryTV and Signagelive.

Same as what those pages describe:

- The library and playlists are separate, and a playlist row is a
  reference to a file. On the signage platforms each row has its own
  duration.
- Removing a row from a playlist leaves the file alone (Apple Music
  and Plex say so in words; the others call the action "remove from
  playlist").
- Deleting a playlist keeps what was in it (Apple Music, ScreenCloud).
- A new playlist is empty (Spotify, Apple Music), and on the signage
  platforms nothing plays until a playlist is assigned to a screen.
  Here that step is putting it in Enabled.
- Rows are reordered by dragging, and removed in bulk with tickboxes
  (Yodeck, OptiSigns, Xibo, MagicINFO).
- A nested playlist by default plays all of its items, in order, each
  time its parent reaches it.
- No platform documents an on/off switch per row: a row is in the
  list or it is not.
- What is playing is shown apart from where lists are edited (the
  queue in the consumer apps).

Deliberately different:

- A playlist lives in one place (a tree, closer to the playlist
  folders of Spotify and Apple Music). On Yodeck, OptiSigns, Xibo and
  Signagelive the same playlist can be embedded in several parents. Changing this
  means `PlaylistItem.child_playlist` becoming a plain foreign key and
  is its own piece of work.
- The same asset may be added to a list twice without being stopped.
  MagicINFO documents the same; Spotify and Apple Music are reported
  to warn first and Plex to refuse (user forums and press, not help
  pages). Here the answer to an add names the asset and says how often
  it is in the list now.
- There is no "play N items per pass" option for a nested playlist
  (Yodeck, OptiSigns, ScreenCloud, Xibo and Signagelive have one).
- Shuffle per list was not part of the comparison; it was added on
  request afterwards.

Depth: Signagelive allows one level; Yodeck allows more and advises
against it; the others do not say. This page allows one.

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
- One-level nesting is a rule of this page (`helpers.nesting_refusal`,
  mirrored by `nestRefusal` in `board.ts`). The evaluator and the API
  still accept up to `MAX_PLAYLIST_DEPTH`; a deeper tree made through
  the API renders, plays, can be reordered where it is and can be
  taken apart.
- Shuffle: `Playlist.shuffle` (migration 0018) for a playlist. The
  Default playlist has no switch of its own: Enabled's button is the
  device's `shuffle_playlist` setting, the one in Settings and in
  `/api/v2/device_settings`, so there is one top-level switch
  (`playlist_eval.shuffles`, `helpers.set_shuffle`). That setting used
  to mix every slot of every playlist together; it now shuffles the
  rows of Enabled and keeps each playlist whole. With no playlists in
  Enabled the result is the same as before. Migration 0019 switches
  every playlist's own shuffle on where the device setting is on, so
  a screen that was shuffling does not start playing its playlists in
  listed order.
- The order comes from `playlist_eval.play_order(occurrences, seed)`:
  rows of a shuffled list are ranked by a hash of seed and row id. The
  viewer keeps one seed per pass, so a rebuild in the middle of a pass
  (an edit, the 60 s window tick) does not move shuffled rows, and a
  re-arrangement of a list that is not shuffled still shows at once.
  After the last slot of a pass it draws a new seed, one whose order
  does not open with the asset that just played, and does so before
  the next slot is asked for, which keeps the Playing tab's `Next:`
  right across the end of a pass. The order used to change every
  fifth pass.
- The 10 s poll's answer is dropped when it arrives while a drag is in
  flight or a value is being typed (`holdLateRefresh`): it used to end
  the drag without a word.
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
- `POST /playlists/<id>/toggle-shuffle/` switches a list's shuffle.
  `on=1|0` names the state asked for (a double click cannot undo it);
  without it the switch flips. The v2 playlist API reads and writes
  the same thing as `shuffle`.
- `POST /assets/library-order/` persists the library order.
- Every write answers with the board partial (`#asset-table`).
- `GET /_partials/playing/` is the Playing tab's poll.
