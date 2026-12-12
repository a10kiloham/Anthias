# Where this fork differs from upstream Anthias

This fork tracks `Screenly/Anthias` `master` and merges it in from time
to time. This file lists every place where the fork does something
different from upstream, so that after a merge you can tell which
behavior is the fork's and which is upstream's, and what to check when
upstream changes the same area.

Last upstream merge: through upstream release **2026.12.1** and the
commits after it up to `8cc69410` (2026-12-11).

How to read an entry: **Upstream** is what `Screenly/Anthias` ships,
**Fork** is what this repository ships instead, **On merge** is what to
do the next time upstream touches the area.

## 1. Features where the fork and upstream overlap

### Playlists

- **Upstream:** one flat list of assets ordered by `Asset.play_order`.
  Upstream's documentation and code call that list "the playlist".
- **Fork:** first-class playlists. `Playlist` and `PlaylistItem` models,
  nesting, per-playlist weekday and time-of-day windows, repeat or
  play-once, a `/playlists/` page, playlist rows on the Schedule tab and
  `/api/v2/playlists` endpoints. The upstream list survives as the
  **Default** playlist and `play_order` is mirrored into it, so every
  upstream API and UI path that reorders assets still works. Design
  notes: `docs/playlists-design.md`.
- **On merge:** upstream features that say "playlist" mean the Default
  playlist here. Check each one against named and nested playlists
  (see touch to start and multi-screen below). Conflicts land in
  `app/models.py`, `app/page_context.py`, `app/views.py`,
  `api/views/v2.py`, `api/serializers/v2.py` and
  `anthias_viewer/scheduling.py`.

### New playlist position (fork only, added 2026-12-08)

- **Fork:** a playlist created from the Playlists page is placed
  **first** in the Default playlist (`prepend_playlist_to_default`), the
  page scrolls to its card and the name box clears. Before, it was
  appended after every existing item, far below the fold, and looked as
  though nothing had happened.
- `POST /api/v2/playlists` still appends, so the API's behavior is
  unchanged.

### Touch to start (upstream PR 3540) and interactive pages (upstream PR 3533)

- **Upstream:** one asset can be the "touch home" asset
  (`Asset.touch_home`, unique across the table). A touch on any other
  asset jumps to it, provided it is in the active playlist, which
  upstream decides by enabled flag, **start/end date** and play window.
- **Fork:** the feature is merged and works, with two differences.
  1. There is still only one touch home asset for the whole device, not
     one per fork playlist.
  2. The fork has no date-based expiry for playback (next entry), so
     the date check is applied to the touch home role alone: once an
     asset's `end_date` has passed, a touch no longer jumps to it
     (`touch_home_expired` in `app/models.py`, used by the viewer's
     `_touch_home_target` and by the scheduler when a queued jump
     plays). The asset itself keeps playing in rotation. `start_date`
     is not checked. Upstream's touch-home tests pass unmodified.
- **On merge:** if upstream moves touch home to a per-playlist setting,
  map it onto `Playlist` instead of the flat list.

### Asset expiry dates

- **Upstream:** an asset plays only between `start_date` and `end_date`.
- **Fork:** no date-based expiry for playback. An enabled asset plays
  until it is disabled; `start_date` and `end_date` are kept as columns
  so the v1 to v2 API shapes do not change, and the only thing that
  reads `end_date` is the touch home role (previous entry). New assets
  get an `end_date` three years ahead (`DEFAULT_END_DATE_AHEAD`); before
  2026-12-08 the fork stamped a fixed year-2100 date. The date pickers
  are gone from the UI, so an end date can only be changed through the
  API, and `asset_date` is gone from `templatetags/asset_filters.py`.
- **On merge:** upstream code or tests that rely on expiry need a look.
  Upstream template changes that use the `asset_date` filter will fail
  to render until adapted.

### Duplicate asset

- **Upstream:** no duplicate action.
- **Fork:** `POST /api/v2/assets/<id>/duplicate` and the UI action
  schedule the same asset again (another Default-playlist occurrence).
  No file is copied.

### Loops per asset (fork only)

- **Fork:** `metadata.loops` plays an asset N times before rotating.
  The viewer's wait loop is the fork's; upstream's interactive wait and
  touch wake (`_wait_interactive`, `_wait_or_wake`) are folded into it
  in `anthias_viewer/__init__.py`. An interactive page holds the screen
  for `duration x loops`.
- **On merge:** this block conflicts whenever upstream edits the
  per-asset wait.

### Serving local files

- **Upstream:** `FileResponse(open(...))`, now wrapped in a `no-store`
  cache header.
- **Fork:** `stream_file_response` (async streaming; large previews used
  to wedge the device), wrapped in the same `no-store` header.

### Backups

- **Upstream:** a backup holds the settings, the database and every
  media file. The QA checklist step "delete all assets, restore, check
  the assets are back" assumes that.
- **Fork (2026-12-08):** a backup holds no media. `_exclude_from_backup`
  in `lib/backup_helper.py` drops everything under the media store and
  keeps only its empty directory entry, and the manifest says
  `"media": false`. The archive is the settings, asset list, playlists
  and schedule, a few hundred kilobytes instead of the size of the
  library. Restoring one leaves the media already on the device alone;
  on a fresh device every uploaded asset has to be uploaded again.
  Archives made before the change, or by upstream, still restore with
  their media. The name checks in `lib/backup_paths.py` and their Rust
  twin are unchanged.
- **On merge:** upstream tests that expect media inside a new archive
  need the fork's expectation. The half-finished-upload filters
  upstream keeps in `_exclude_from_backup` are redundant here.

### Uploading several files

- **Upstream:** files are uploaded one after another. A drop or a
  selection made while a batch is running is ignored.
- **Fork (2026-12-08):** still one after another, but files dropped or
  picked while a batch is running are added to the end of it
  (`uploadFiles` in `app/static/src/home.ts`), and the upload pane
  lists every file of the batch with its state.
- **On merge:** `uploadFiles` and `dropFiles` conflict when upstream
  edits the batch loop. Upstream's test "a drop mid-batch reopens the
  upload in progress" still passes unchanged.

### Running behind your own reverse proxy

- **Upstream:** port 80 redirects every UI request to
  `https://<host>/`; only `/api/*` is answered there. A proxy that
  takes HTTPS from the browser and forwards plain HTTP gets a redirect
  loop, and the only way through is to make the proxy speak TLS to the
  screen's self-signed certificate on 443. Upstream lifts the redirect
  for balena's public device URLs only.
- **Fork (2026-12-08):** port 80 also serves the UI, with no redirect,
  to any request that carries `X-Forwarded-Proto: https`
  (`_behind_https_proxy_route` in `lib/caddy.py`). Caddy, nginx and
  Traefik set that header on what they forward after terminating TLS,
  so pointing a proxy at `http://<screen>:80` works with no settings on
  the screen. The app is told the request was HTTPS, so cookies and
  CSRF origin checks match the browser's address.
- **Cost:** a LAN client can send the header itself and get the UI over
  plain HTTP. It could already reach the same UI on 443; the redirect
  is not access control.
- **On merge:** `_http_server` gains a first route; upstream's tests
  that unpack `http['routes']` need the extra element.

### Authentication-off warning

- **Upstream (PR 3499):** every page shows a banner while
  authentication is off. It cannot be dismissed.
- **Fork (2026-12-08):** the banner can be switched off under Settings,
  Authentication ("Warn on every page while authentication is off",
  setting `auth_warning`, on by default). The switch is not part of any
  REST API response or request.

### RTSP camera streams

- **Upstream:** an `rtsp://` URL added by URL becomes a `streaming`
  asset. This fork inherits that unchanged, and such an asset can be
  put in any playlist.
- **Fork additions (2026-12-08):**
  - the default name of a URL asset drops any `user:password@` part, so
    a camera login is not shown in lists, the now-playing banner or API
    responses (the `uri` field still holds the full URL, which the
    player needs);
  - the viewer's log lines print the URL without the login;
  - streaming assets get their own icon.
- **Not changed:** the full URL, login included, is visible to anyone
  signed in to the web interface (edit dialog) and through the API.

### Multi-screen (upstream PRs 3491 to 3503)

- **Upstream:** a controller publishes its flat asset list to joined
  screens ("mirror publish", `controller/mirror.py`, ordered by
  `play_order`).
- **Fork:** merged unchanged. It mirrors assets and their order only.
  Named playlists, nesting, playlist windows and repeat settings are
  **not** sent to screens.

## 2. Database migrations

Both sides added migrations after `0007_asset_skip_ssl_verify`, so the
`anthias_app` history has two branches:

| Fork | Upstream |
|---|---|
| `0008_playlist_playlistitem` | `0008_api_token` |
| `0009_backfill_default_playlist` | `0009_management_controller` |
| `0010_nest_root_playlists_in_default` | `0010_management_approval` |
| | `0011_management_check_code` |
| | `0012_management_controller_spki` |
| | `0013_asset_touch_home` |
| `0014_merge_playlists_and_upstream` (joins the two) | `0014_device_identity` |

`0015_merge_playlists_and_device_identity` joins them again. Files that
share a number are fine: Django orders migrations by their `dependencies`, not
by the number in the file name.

**On merge:** every new upstream migration will depend on upstream's
latest one and create a second leaf again. Add another empty merge
migration that depends on both leaves (`manage.py makemigrations
--merge` writes it). Never renumber or rename a migration that a device
has already applied.

## 3. Build, images and install

| Area | Upstream | Fork |
|---|---|---|
| Image registry | `ghcr.io/screenly/anthias-*`, with a Docker Hub mirror | The fork's own Docker Hub namespace only. GHCR holds build cache and mirrors. |
| `anthias-caddy` image | GHCR only | Built, signed, attested and tagged `latest-<board>` on Docker Hub like the other three images |
| Image signature check on upgrade | Certificate from upstream's `docker-build.yaml` | Certificate from the fork's `docker-build.yaml` (`bin/verify_image_signatures.sh`) |
| `wifi-connect` image | `ghcr.io/screenly-labs/wifi-connect` | The fork's GHCR mirror of the same image, same tag, upstream's signature kept (`mirror-bun-image.yaml`) |
| `bun` base image | `ghcr.io/screenly/bun` | The fork's GHCR mirror |
| Qt5 toolchain tarball | Upstream WebView release | Same upstream URL. The fork has no WebView releases, so do not retarget it. |
| balena | Supported | Removed: compose templates, deploy scripts and workflows are deleted |
| Repository links | `Screenly/Anthias` | Retargeted to the fork in files the fork had already changed |

**On merge:**

- Keep the fork's namespace wherever upstream touches an image
  reference: `docker-compose.yml.tmpl`, `tools/image_builder/__main__.py`,
  `.github/workflows/docker-build.yaml` and the scripts under
  `.github/workflows/scripts/`.
- When upstream bumps the `wifi-connect` tag, bump it in
  `docker-compose.yml.tmpl`, `mirror-bun-image.yaml`,
  `bin/verify_image_signatures.sh` and
  `tests/test_verify_image_signatures.py`, then run the mirror workflow
  **before** any device upgrades. A device with network management on
  pulls that tag and the upgrade stops if it is missing.
- Modify/delete conflicts on balena files: keep the deletion.
  Upstream's balena compose checker (`bin/check_balena_compose.py` and
  its two test files) came in with this merge and is harmless without
  the templates.

## 4. Upstream changes in recent merges that alter how a device behaves

Nothing here is a fork difference. They are listed because they change
what you see after upgrading a device.

Merge of 2026-12-12 (upstream 2026.12.1):

- **Host agent is now a Rust binary (upstream PR 3564).** The server
  image carries it and `bin/upgrade_containers.sh` installs it on the
  host with `bin/install_host_agent.sh` after the signature check. If
  that step fails the upgrade stops and the containers stay on their
  current release. The script takes whatever server image compose
  resolves, so it works with the fork's image namespace unchanged.
- **`wifi-connect` 2026.12.0 (upstream PR 3572).** The fork's pin, its
  mirror workflow and the signature check are bumped to match. Run the
  mirror workflow before upgrading a device.
- **Device id moves into the database (upstream PR 3587)**, migration
  `0014_device_identity`.
- **Backup restore and upload image conversion run in the Rust
  extension (upstream PRs 3563 and 3565)**, with the Python code kept as
  the fallback. The fork's media-less backups are unaffected.
- **Redis drops its append-only file when the card is full (upstream
  PR 3579)** so the device keeps taking writes.
- Several fixes for 1 GB boards, Celery time limits, and the viewer
  restarting when its D-Bus session closes.

Merge of 2026-12-08 (upstream 2026.12.0):

- **HTTPS by default (upstream PR 3492).** A new `anthias-caddy`
  container owns ports 80 and 443. The web interface is served over
  HTTPS with a self-signed certificate, so the browser warns once, and
  `http://` redirects to it. `/api/*` still answers on port 80 for one
  release. Port 8443 is used only for multi-screen.
- **Warning banner while authentication is off (upstream PR 3499).**
- **API bearer tokens (upstream PR 3484)** under Settings.
- **One analytics switch (upstream PR 3538).** `analytics_opt_out` now
  also controls error reporting. Unless it is on, a device sends crash
  reports to upstream's Sentry server and usage telemetry to upstream's
  analytics. Turn it on in Settings, or set `SENTRY_DSN`, if a fork
  device should not report to upstream.
- **Rust extension (upstream PR 3536).** `anthias_native` is built into
  the images. Upstream's developer documentation says a from-source
  host build needs a Rust toolchain; the Python fallback is used when
  the extension is absent.
