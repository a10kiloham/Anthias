"""
Browser-driven UI integration tests (Playwright).

Every test in this file drives a real Chromium (via Playwright's sync
API) against the uvicorn that ``bin/prepare_test_environment.sh -s``
started inside the same container on localhost:8080. The test process
and uvicorn share one SQLite file (``ENVIRONMENT=test`` +
``ANTHIAS_TEST_DB_PATH=/data/.anthias/test.db`` on both sides), so
``Asset.objects.create(...)`` from a fixture is visible to the page
on the next ``page.goto()``. ``transaction=True`` flushes the tables
between tests for isolation.

The web UI has two tabs. ``/`` is **Playing**: what is on screen and
the sequence it sits in, read-only. ``/assets/`` is **Assets**, where
everything is edited, in three tables:

  - Enabled: the play sequence. One row is one *slot*: an asset, or a
    playlist. ``x`` on a row removes that slot and keeps the file.
  - Playlists: reusable groups, each either in Enabled or not.
  - All assets: the library, every asset once. Deleting here deletes
    the file.

There is no enable switch: an asset plays when it holds a slot, so
"enable" is adding a slot (``+``, a drag, or the bulk bar's Add to)
and "disable" is removing its last one.

Tests are grouped:

  1. Smoke / regression
  2. Assets-tab rendering
  3. Add asset (URL + uploads)
  4. Edit / preview / delete modals
  5. Enable / disable (slots in Enabled)
  6. Drag and drop, keyboard reorder
  7. Bulk bar
  8. Playlists
  9. Playing tab
 10. Settings + system info pages
 11. Display power (HDMI-CEC)

Playwright's locator API auto-waits for elements to be visible and
actionable, so the fixed ``sleep()``s + custom retry helpers we needed
under Selenium are gone. ``page.wait_for_function(...)`` covers the
few cases (Alpine state predicates, DB row count) that aren't a
straight DOM query.
"""

from __future__ import annotations

import base64
import contextlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from time import monotonic, sleep
from typing import Any

import pytest
from playwright.sync_api import Locator, Page, Route, expect

from anthias_server.app.models import (
    Asset,
    Playlist,
    PlaylistItem,
    append_playlist_to_default,
    get_default_playlist,
)
from anthias_server.settings import settings
from tests._seed_data import (
    CHOTCHKIES_FLAIR_POLICY,
    INITECH_ANNOUNCEMENT,
    LUMBERGH_MEMO,
    home_seed_assets,
)
from tests.conftest import MarketingShotFn

BASE_URL = 'http://localhost:8080'
# The two tabs: `/` is the read-only Playing tab, `/assets/` is where
# everything is edited.
PLAYING_URL = f'{BASE_URL}/'
ASSETS_URL = f'{BASE_URL}/assets/'
SETTINGS_URL = f'{BASE_URL}/settings/'
SYSTEM_INFO_URL = f'{BASE_URL}/system-info/'

DEFAULT_TIMEOUT_MS = 15_000

# The rows of the Assets tab's three tables, top-level only (a
# playlist card's own rows are nested further down).
ENABLED_ROWS = '#enabled-section ul[data-list="enabled"] > li.playlist-row'
LIBRARY_ROWS = '#library-section ul[data-list="library"] > li.library-row'
PLAYLIST_CARDS = '#playlists ul[data-list="playlists"] > li.playlist-row--card'


# ---------------------------------------------------------------------------
# Asset seed data
# ---------------------------------------------------------------------------
#
# Concrete sample content lives in ``tests/_seed_data.py`` so the
# wizard / smoke / marketing pipelines stay on one set of Office Space
# parody assets. The aliases below preserve the role-based names the
# existing tests reference (``asset_active`` / ``asset_disabled``) —
# only the content the rows render with has changed.

asset_active: dict[str, Any] = INITECH_ANNOUNCEMENT
asset_active_2: dict[str, Any] = LUMBERGH_MEMO
asset_disabled: dict[str, Any] = CHOTCHKIES_FLAIR_POLICY


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _TemporaryCopy:
    """File-upload helper. Splinter is gone; Playwright's
    ``set_input_files()`` takes a path directly, but we still copy
    repo assets into /tmp because the bind-mount paths inside the test
    container differ between local and CI runs."""

    def __init__(self, original_path: str, base_path: str) -> None:
        self.original_path = original_path
        self.base_path = base_path

    def __enter__(self) -> str:
        self.path = os.path.join(tempfile.gettempdir(), self.base_path)
        shutil.copy2(self.original_path, self.path)
        return self.path

    def __exit__(self, *_: object) -> None:
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass


def _alpine_state(page: Page, expression: str = 'state') -> Any:
    """Read ``window.Alpine.$data(homeRoot)`` and return ``expression``
    as a JSON-decoded Python value. Returns ``None`` when the home-app
    x-data root isn't present on the page (e.g. settings)."""
    raw = page.evaluate(
        """(expression) => {
            const el = document.querySelector('[x-data*="homeApp"]');
            if (!el) return null;
            const state = window.Alpine.$data(el);
            return JSON.stringify(eval(expression));
        }""",
        expression,
    )
    return json.loads(raw) if raw is not None else None


def _wait_alpine(
    page: Page,
    expression: str,
    expected: Any,
    timeout: float = DEFAULT_TIMEOUT_MS,
) -> None:
    """Poll an Alpine-derived expression until it deep-equals
    ``expected``. Used for assertions like "modal opened" — the modal
    DOM is mounted via ``x-show``, but the cleanest signal that
    Alpine processed the click is the underlying state, not a CSS
    visibility check."""
    page.wait_for_function(
        """([expression, expected]) => {
            const el = document.querySelector('[x-data*="homeApp"]');
            // No Alpine yet: the page is still loading (a form that
            // posts natively reloads it), so keep polling.
            if (!el || !window.Alpine) return false;
            const state = window.Alpine.$data(el);
            const actual = eval(expression);
            return JSON.stringify(actual) === JSON.stringify(expected);
        }""",
        arg=[expression, expected],
        timeout=timeout,
    )


def _disable_asset_poll(page: Page) -> None:
    """Park the Assets tab's 10 s background poll so a swap can't land
    under a click or a drag mid-test.

    The poll's hx-trigger is gated on ``window.assetBoardIdle()``
    (board.ts); answering "busy" from here on stops the timer from
    fetching for the life of the page, across every swap, while the
    refreshes that follow a write still run. Call AFTER the page has
    loaded: home.js installs the real gate when it boots."""
    parked = page.evaluate(
        """() => {
            const table = document.getElementById('asset-table');
            const trigger = table ? table.getAttribute('hx-trigger') : '';
            if (
                !(trigger || '').includes('window.assetBoardIdle()') ||
                typeof window.assetBoardIdle !== 'function'
            ) {
                return false;
            }
            window.assetBoardIdle = () => false;
            return true;
        }"""
    )
    # Fail here, not as a flaky click three tests later, if the gate
    # is ever renamed or dropped from the poll's trigger.
    assert parked, 'the asset poll is no longer gated on assetBoardIdle()'


def _library_row(page: Page, asset_id: str) -> Locator:
    """The asset's one row under All assets: its name and default
    timing, and the Preview / Edit / Delete buttons."""
    return page.locator(f'li.library-row[data-asset-id="{asset_id}"]')


def _slot_rows(page: Page, asset_id: str) -> Locator:
    """The asset's slots in Enabled: one row per time it plays."""
    return page.locator(
        f'#enabled-section li.slot-row[data-asset-id="{asset_id}"]'
    )


def _expect_enabled_order(page: Page, asset_ids: list[str]) -> None:
    """Enabled holds exactly these asset slots, top to bottom."""
    rows = page.locator(ENABLED_ROWS)
    expect(rows).to_have_count(len(asset_ids))
    for index, asset_id in enumerate(asset_ids):
        expect(rows.nth(index)).to_have_attribute('data-asset-id', asset_id)


def _enabled_slots() -> list[str]:
    """Asset ids of the Enabled list's asset slots as stored (the
    Default playlist's items), in play order."""
    return [
        str(asset_id)
        for asset_id in get_default_playlist()
        .items.filter(asset__isnull=False)
        .order_by('position', 'id')
        .values_list('asset_id', flat=True)
    ]


def _create_unused(spec: dict[str, Any]) -> Asset:
    """An asset the way the Assets tab leaves it once its last slot is
    removed: in the library, switched off, in no list.

    Creating an asset always gives it a slot in Enabled (the post_save
    hook, whatever ``is_enabled`` says), so the slot is taken away
    again here."""
    asset = Asset.objects.create(**{**spec, 'is_enabled': 0})
    PlaylistItem.objects.filter(asset=asset).delete()
    return asset


def _drop_files_on_page(
    page: Page, paths: list[str], selector: str = 'body'
) -> None:
    """Drop real files on an arbitrary element, the way an operator
    drags them in from the desktop.

    Playwright has no API for a drag that starts outside the browser
    (``set_input_files`` bypasses the gesture entirely), so the
    DataTransfer is assembled inside the page and the three events a
    real drop fires are dispatched by hand. The bytes are the file's
    own, so the server receives exactly what a real drop would deliver.

    ``selector`` defaults to somewhere with no dropzone under it: the
    point of the feature is that the whole page takes drops, and the
    handlers are bound on ``window``, so a dispatch anywhere that
    bubbles reaches them.
    """
    payload = []
    for path in paths:
        with open(path, 'rb') as handle:
            payload.append(
                {
                    'name': os.path.basename(path),
                    'type': mimetypes.guess_type(path)[0]
                    or 'application/octet-stream',
                    'data': base64.b64encode(handle.read()).decode(),
                }
            )
    page.evaluate(
        """({ files, selector }) => {
            const transfer = new DataTransfer();
            for (const file of files) {
                const binary = atob(file.data);
                const bytes = new Uint8Array(binary.length);
                for (let i = 0; i < binary.length; i++) {
                    bytes[i] = binary.charCodeAt(i);
                }
                transfer.items.add(
                    new File([bytes], file.name, { type: file.type })
                );
            }
            const target = document.querySelector(selector);
            for (const type of ['dragenter', 'dragover', 'drop']) {
                target.dispatchEvent(
                    new DragEvent(type, {
                        dataTransfer: transfer,
                        bubbles: true,
                        cancelable: true,
                    })
                );
            }
        }""",
        {'files': payload, 'selector': selector},
    )


def _dispatch_file_dragenter(page: Page, selector: str) -> None:
    """Start a file drag over ``selector`` without releasing it.

    The drop-feedback assertions need the page mid-drag, which
    ``_drop_files_on_page`` runs straight past. No bytes are needed —
    the handlers read ``dataTransfer.types`` on the way in, and the
    files only matter once the drop fires.
    """
    page.evaluate(
        """(selector) => {
            const transfer = new DataTransfer();
            transfer.items.add(
                new File(['x'], 'clip.mp4', { type: 'video/mp4' })
            );
            document.querySelector(selector).dispatchEvent(
                new DragEvent('dragenter', {
                    dataTransfer: transfer,
                    bubbles: true,
                    cancelable: true,
                })
            );
        }""",
        selector,
    )


def _wait_db(
    predicate: Callable[[], bool],
    timeout: float = 15.0,
    *,
    description: str,
) -> None:
    """Poll a Django ORM predicate until truthy. Playwright's locator
    auto-waits don't help here — the assertion is on DB state written
    by uvicorn after a form submit. Walks the deadline manually instead
    of relying on pytest-django's transaction tooling."""
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        sleep(0.2)
    raise AssertionError(f'wait_db {description!r} timed out')


def _scroll_to_centre(target: Locator) -> None:
    """Put ``target`` mid-viewport, clear of the fixed navbar (which
    would otherwise be what the pointer lands on) and of the edge
    bands where a drag auto-scrolls the page."""
    target.evaluate(
        "el => el.scrollIntoView({ block: 'center', behavior: 'instant' })"
    )


def _begin_drag(page: Page, handle: Locator) -> None:
    """Press a row's grip and move far enough for board.ts to call it
    a drag (its threshold is 4 px). The drag is raw pointer events,
    not HTML5 drag and drop, so Playwright's ``locator.drag_to`` does
    not trigger it: the mouse is driven by hand, the way a person
    drags. Leaves the button down; finish with ``_drag_over`` and
    ``page.mouse.up()``."""
    _scroll_to_centre(handle)
    box = handle.bounding_box()
    assert box, 'drag handle not laid out'
    x = box['x'] + box['width'] / 2
    y = box['y'] + box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 8, y + 8, steps=4)
    expect(page.locator('.playlist-drag-ghost')).to_be_visible()


def _drag_over(page: Page, target: Locator, *, fraction: float = 0.5) -> None:
    """Carry the drag in flight to ``target`` and hold it there,
    ``fraction`` of the way down it. Over a row, the upper half drops
    before that row and the lower half after it."""
    _scroll_to_centre(target)
    box = target.bounding_box()
    assert box, 'drop target not laid out'
    x = box['x'] + box['width'] / 2
    y = box['y'] + box['height'] * fraction
    page.mouse.move(x, y, steps=12)
    assert target.evaluate(
        '(el, [x, y]) => el.contains(document.elementFromPoint(x, y))',
        [x, y],
    ), 'something covers the drop point (navbar, bulk bar, a toast?)'


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


# pytest-playwright supplies the ``page`` fixture; browser viewport,
# launch flags and the optional 3× marketing scale-up live in
# ``tests/conftest.py`` so test_app.py and test_migrate_to_screenly.py
# don't duplicate the same overrides. CLI-level flags (--browser
# chromium, --tracing retain-on-failure, --screenshot only-on-failure,
# --output test-artifacts) are still set in pyproject.toml's addopts.


@pytest.fixture(autouse=True)
def _default_timeout(page: Page) -> None:
    page.set_default_timeout(DEFAULT_TIMEOUT_MS)


@pytest.fixture
def reset_assets() -> None:
    Asset.objects.all().delete()
    # Playlists live beside the assets on the Assets tab. The Default
    # playlist (the Enabled list) stays: the server recreates it on
    # demand anyway.
    Playlist.objects.filter(is_default=False).delete()


# ---------------------------------------------------------------------------
# 1. Smoke / regression
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_playing_page_renders(reset_assets: None, page: Page) -> None:
    """Sanity: ``/`` is the Playing tab. With nothing enabled it shows
    the idle card and an empty sequence that points at Assets; no
    5xx."""
    page.goto(PLAYING_URL)
    expect(
        page.get_by_role('heading', name='Playing', exact=True)
    ).to_be_visible()
    playing = page.locator('#playing')
    expect(playing).to_be_visible()
    expect(playing.get_by_text('Nothing is playing')).to_be_visible()
    expect(playing.locator('.empty-state__title')).to_have_text(
        'Nothing is enabled'
    )
    expect(playing.get_by_role('link', name='Go to Assets')).to_have_attribute(
        'href', '/assets/'
    )
    expect(playing.locator('li.playing-row')).to_have_count(0)
    assert 'Internal Server Error' not in page.content()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_assets_page_renders(reset_assets: None, page: Page) -> None:
    """Sanity: the Assets tab loads with its three tables, the homeApp
    x-data root mounts, no 5xx."""
    page.goto(ASSETS_URL)
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    for section in ('Enabled', 'Playlists', 'All assets'):
        expect(
            page.get_by_role('heading', name=section, exact=True)
        ).to_be_visible()
    page.wait_for_function(
        '() => {'
        '  const el = document.querySelector(\'[x-data*="homeApp"]\');'
        '  return el && typeof window.Alpine?.$data(el)?.openAdd === "function";'
        '}'
    )
    assert _alpine_state(page, 'state.mode') is None
    assert 'Internal Server Error' not in page.content()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('url', 'heading'),
    [(PLAYING_URL, 'Playing'), (ASSETS_URL, 'Assets')],
    ids=['playing', 'assets'],
)
def test_no_console_errors_on_load(
    reset_assets: None, page: Page, url: str, heading: str
) -> None:
    """The deferred bundles (playing.js on the Playing tab, home.js on
    the Assets tab, vendor.js on both) must execute without throwing.
    A console error on a fresh page load means the minifier or an
    import broke the bundle — same class of regression as the
    Bun --minify-identifiers bug."""
    errors: list[str] = []
    page.on('pageerror', lambda exc: errors.append(f'pageerror: {exc}'))
    page.on(
        'console',
        lambda msg: (
            errors.append(f'console.{msg.type}: {msg.text}')
            if msg.type == 'error'
            and 'Cross-Origin-Opener-Policy' not in msg.text
            else None
        ),
    )
    page.goto(url)
    expect(
        page.get_by_role('heading', name=heading, exact=True)
    ).to_be_visible()
    assert errors == [], f'unexpected console errors: {errors!r}'


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_alpine_click_handlers_fire_on_production_bundle(
    reset_assets: None, page: Page
) -> None:
    """Regression for Bun --minify-identifiers renaming Alpine's
    runtime expression evaluator vars. With identifiers minified,
    ``@click="openAdd()"`` silently became a no-op (mode ended up
    holding a Set leaked from another module). With whitespace+syntax
    minification only, this test must pass."""
    page.goto(ASSETS_URL)
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_assets_page_renders_with_full_library(
    reset_assets: None,
    page: Page,
    marketing_screenshot: MarketingShotFn,
) -> None:
    """Six mixed-mimetype assets must render in both Enabled and All
    assets with every row's drag handle and action cluster reachable.
    The per-row tests below verify one row at a time and so miss
    regressions where a layout change pushes later rows past the
    table's right edge or stacks action buttons under a sibling cell.

    Doubles as the source for the ``home`` marketing capture when
    ``MARKETING_SCREENSHOTS=1`` is set."""
    seeds = home_seed_assets()
    for spec in seeds:
        Asset.objects.create(**spec)

    page.goto(ASSETS_URL)
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()

    # Every asset is in the library once, and every one of them holds
    # a slot in Enabled (creating an asset gives it one) in play_order.
    enabled = page.locator(ENABLED_ROWS)
    library = page.locator(LIBRARY_ROWS)
    expect(enabled).to_have_count(len(seeds))
    expect(library).to_have_count(len(seeds))
    _expect_enabled_order(page, [spec['asset_id'] for spec in seeds])

    viewport = page.viewport_size
    assert viewport, 'viewport size missing'

    # For every row, in both tables, verify that (a) the name has a
    # real width (catches the regression where a flex parent collapses
    # a column), (b) the row's right edge stays within the viewport
    # (catches a layout regression that pushes the action cluster
    # off-screen), (c) the drag handle is visible, and (d) the
    # rightmost action button — the x of a slot, the bin of a library
    # row — is visible and inside the viewport. Together these guard
    # the "drag handle and action cluster stay reachable" behaviour the
    # docstring promises, not just that the rows exist.
    #
    # The +1 tolerance: Playwright reports bounding boxes as
    # floating-point CSS pixels and sub-pixel rounding (especially
    # under the 3× marketing device scale) can produce a right edge
    # like 1400.2 for a button that's visually in-bounds.
    def _check_row(row: Locator, label: str, last_action: str) -> None:
        row_box = row.bounding_box()
        assert row_box, f'{label} has no bounding box'
        assert row_box['x'] + row_box['width'] <= viewport['width'] + 1, (
            f'{label} extends past viewport right edge: '
            f'row_right={row_box["x"] + row_box["width"]:.1f}, '
            f'viewport={viewport["width"]}'
        )

        name = row.locator('.playlist-row__title')
        expect(name).to_be_visible()
        name_box = name.bounding_box()
        assert name_box and name_box['width'] > 0, (
            f'{label} name collapsed to zero width: {name_box!r}'
        )

        drag_handle = row.locator('[data-drag-handle]')
        expect(drag_handle).to_be_visible()
        handle_box = drag_handle.bounding_box()
        assert handle_box and handle_box['width'] > 0, (
            f'{label} drag handle has no width: {handle_box!r}'
        )

        # Located by class / title rather than nth-child so a
        # re-ordering of the action cluster still finds the right
        # element.
        action = row.locator(last_action)
        expect(action).to_be_visible()
        action_box = action.bounding_box()
        assert (
            action_box
            and action_box['x'] + action_box['width'] <= viewport['width'] + 1
        ), f'{label} last action pushed past viewport: {action_box!r}'

    for i in range(len(seeds)):
        _check_row(enabled.nth(i), f'Enabled row {i}', '.row-x')
        _check_row(
            library.nth(i),
            f'library row {i}',
            'button[title="Delete this asset"]',
        )

    # The seed that is switched off keeps its slot, dimmed.
    off = [spec['asset_id'] for spec in seeds if not spec['is_enabled']]
    assert len(off) == 1
    expect(_slot_rows(page, off[0])).to_have_class(re.compile(r'\bis-off\b'))
    expect(page.locator(f'{ENABLED_ROWS}.is-off')).to_have_count(1)

    marketing_screenshot('home')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_modal_layers_over_full_library(
    reset_assets: None,
    page: Page,
    marketing_screenshot: MarketingShotFn,
) -> None:
    """Add-asset modal must layer correctly above populated tables.
    Asserts that the modal card has a non-zero bounding box inside
    the visible viewport AND that an asset row directly underneath
    its centre is occluded — catches the two failure modes that the
    docstring of test_add_asset_modal_opens doesn't (modal pushed
    off-screen by a CSS overflow regression, or modal card rendered
    with display: none while the backdrop alone shows).

    Doubles as the source for the ``add-asset`` marketing capture."""
    seeds = home_seed_assets()
    for spec in seeds:
        Asset.objects.create(**spec)

    page.goto(ASSETS_URL)
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')

    # Confirm the modal's title rendered before capturing — otherwise
    # the screenshot can land mid-transition with a partially faded
    # backdrop.
    expect(page.get_by_role('heading', name='Add asset')).to_be_visible()

    # The modal card runs a 220ms ``modal-in`` keyframe animation
    # (opacity + translateY). Playwright's ``to_be_visible()`` only
    # checks for a non-empty box; without explicitly waiting for the
    # animation to settle, the screenshot can land mid-fade and the
    # bounding-box assertions below would see the pre-final position.
    # Element.getAnimations({subtree:true}) returns all running or
    # pending animations under the card — wait until every one is in
    # the terminal ``finished`` / ``idle`` state.
    page.wait_for_function(
        """() => {
            const card = document.querySelector('.modal-card');
            if (!card) return false;
            const anims = card.getAnimations({ subtree: true });
            return anims.every(a =>
                a.playState === 'finished' || a.playState === 'idle'
            );
        }"""
    )

    # Modal card has a real footprint inside the viewport. ``.modal-card``
    # is the shared shell used by both the asset modal and the delete
    # confirmation; ``.first`` narrows to the visible add-asset card.
    modal_card = page.locator('.modal-card').first
    card_box = modal_card.bounding_box()
    assert card_box, 'modal card has no bounding box (rendered display:none?)'
    viewport = page.viewport_size
    assert viewport, 'viewport size missing'
    assert card_box['width'] > 200 and card_box['height'] > 200, (
        f'modal card collapsed: {card_box!r}'
    )
    # +1px tolerance on each edge for the same sub-pixel-rounding
    # reason as the row check above.
    assert (
        card_box['x'] >= -1
        and card_box['y'] >= -1
        and card_box['x'] + card_box['width'] <= viewport['width'] + 1
        and card_box['y'] + card_box['height'] <= viewport['height'] + 1
    ), f'modal card escaped viewport: card={card_box!r} viewport={viewport!r}'

    # The actual stacking check: the topmost element at the modal's
    # centre must live inside the modal subtree. A z-index regression
    # that leaves an asset row floating above the modal would make
    # ``elementFromPoint`` return that row instead — bounding-box
    # checks alone wouldn't catch that.
    center_x = card_box['x'] + card_box['width'] / 2
    center_y = card_box['y'] + card_box['height'] / 2
    topmost_in_modal = page.evaluate(
        """([x, y]) => {
            const el = document.elementFromPoint(x, y);
            return Boolean(el && el.closest('.modal-card'));
        }""",
        [center_x, center_y],
    )
    assert topmost_in_modal, (
        f'topmost element at modal centre ({center_x}, {center_y}) is not '
        f'inside .modal-card — z-index/stacking regression'
    )

    # full_page=False because the modal is position: fixed; Playwright's
    # full-page mode would push the modal card off-frame and capture
    # only the dimmed backdrop over the underlying page.
    marketing_screenshot('add-asset', full_page=False)


# ---------------------------------------------------------------------------
# 2. Assets-tab rendering
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_empty_state_when_no_assets(reset_assets: None, page: Page) -> None:
    page.goto(ASSETS_URL)
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    expect(page.locator(ENABLED_ROWS)).to_have_count(0)
    expect(page.locator(PLAYLIST_CARDS)).to_have_count(0)
    expect(page.locator(LIBRARY_ROWS)).to_have_count(0)
    expect(page.locator('#enabled-section .board-empty')).to_contain_text(
        'Nothing is enabled'
    )
    expect(page.locator('#library-section .empty-state__title')).to_have_text(
        'No assets yet'
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_enabled_asset_renders_in_enabled_and_library(
    reset_assets: None, page: Page
) -> None:
    """An asset that plays shows twice: as a slot in Enabled, and as
    its one row under All assets, which says where it is used. Both
    rows can be dragged."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)

    slot = _slot_rows(page, asset_active['asset_id'])
    expect(slot).to_have_count(1)
    expect(slot).to_be_visible()
    expect(slot.locator('[data-drag-handle]')).to_be_visible()
    expect(slot).to_contain_text(asset_active['name'])
    expect(slot).not_to_have_class(re.compile(r'\bis-off\b'))

    row = _library_row(page, asset_active['asset_id'])
    expect(row).to_be_visible()
    expect(row.locator('[data-drag-handle]')).to_be_visible()
    expect(row.locator('.inline-edit--name .inline-edit__value')).to_have_text(
        asset_active['name']
    )
    expect(row.locator('.schedule-chip--on')).to_contain_text('Enabled')
    expect(row.locator('.schedule-chip--disabled')).to_have_count(0)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_switched_off_asset_keeps_its_slot_with_an_off_chip(
    reset_assets: None, page: Page
) -> None:
    """An asset that is off but still holds a slot (an API client
    disabled it, or created it disabled) stays listed in Enabled,
    dimmed, behind an Off chip — and can still be moved."""
    Asset.objects.create(**asset_disabled)
    page.goto(ASSETS_URL)

    slot = _slot_rows(page, asset_disabled['asset_id'])
    expect(slot).to_have_count(1)
    expect(slot).to_have_class(re.compile(r'\bis-off\b'))
    expect(slot.locator('.chip-button')).to_contain_text('Off')
    expect(slot.locator('[data-drag-handle]')).to_be_visible()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_unused_asset_is_only_in_the_library(
    reset_assets: None, page: Page
) -> None:
    """An asset in no list is not in Enabled at all. Its library row
    says so with a Not playing chip."""
    asset = _create_unused(asset_disabled)
    page.goto(ASSETS_URL)

    row = _library_row(page, asset.asset_id)
    expect(row).to_be_visible()
    expect(row).to_have_class(re.compile(r'\bis-unused\b'))
    expect(row.locator('.schedule-chip--disabled')).to_have_text('Not playing')
    expect(_slot_rows(page, asset.asset_id)).to_have_count(0)
    expect(page.locator(ENABLED_ROWS)).to_have_count(0)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_asset_row_shows_humanised_duration(
    reset_assets: None, page: Page
) -> None:
    Asset.objects.create(**{**asset_active, 'duration': 125})
    page.goto(ASSETS_URL)
    for row in (
        _slot_rows(page, asset_active['asset_id']),
        _library_row(page, asset_active['asset_id']),
    ):
        expect(
            row.locator('.inline-edit--duration .inline-edit__value')
        ).to_have_text('2m 5s')
    # The Enabled header totals one pass of the sequence.
    expect(page.locator('#enabled-section .surface__count')).to_contain_text(
        '2m 5s'
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_inline_loops_editor_takes_typing_on_first_click(
    reset_assets: None, page: Page
) -> None:
    """One click opens the loops box with the cursor in it: typing
    and Enter save without a second click into the field. On a slot
    row the value belongs to that slot; the asset's own default (the
    library row) is left alone."""
    asset = Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    cell = _slot_rows(page, asset.asset_id).locator('.inline-edit--loops')
    cell.locator('.inline-edit__value').click()
    field = cell.locator('input[name="loops"]')
    expect(field).to_be_focused()
    page.keyboard.type('3')
    page.keyboard.press('Enter')
    expect(
        _slot_rows(page, asset.asset_id).locator(
            '.inline-edit--loops .inline-edit__value'
        )
    ).to_have_text('3×')
    expect(
        _library_row(page, asset.asset_id).locator(
            '.inline-edit--loops .inline-edit__value'
        )
    ).to_have_text('1×')
    assert PlaylistItem.objects.get(asset=asset).loops == 3
    asset.refresh_from_db()
    assert 'loops' not in (asset.metadata or {})


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_library_inline_loops_sets_the_asset_default(
    reset_assets: None, page: Page
) -> None:
    """The same editor on a library row writes the asset's own loops.
    A slot with no count of its own follows it."""
    asset = Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    cell = _library_row(page, asset.asset_id).locator('.inline-edit--loops')
    cell.locator('.inline-edit__value').click()
    expect(cell.locator('input[name="loops"]')).to_be_focused()
    page.keyboard.type('4')
    page.keyboard.press('Enter')
    for row in (
        _library_row(page, asset.asset_id),
        _slot_rows(page, asset.asset_id),
    ):
        expect(
            row.locator('.inline-edit--loops .inline-edit__value')
        ).to_have_text('4×')
    asset.refresh_from_db()
    assert (asset.metadata or {}).get('loops') == 4
    assert PlaylistItem.objects.get(asset=asset).loops is None


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_library_inline_rename_shows_everywhere(
    reset_assets: None, page: Page
) -> None:
    """The name is click-to-edit on the library row, and it is the
    asset's: the slot in Enabled shows the new name too."""
    asset = Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    row = _library_row(page, asset.asset_id)
    row.locator('.inline-edit--name .inline-edit__value').click()
    expect(row.locator('input[name="name"]')).to_be_focused()
    # The field opens with its text selected, so typing replaces it.
    page.keyboard.type('TPS Reports')
    page.keyboard.press('Enter')

    expect(row.locator('.inline-edit--name .inline-edit__value')).to_have_text(
        'TPS Reports'
    )
    expect(
        _slot_rows(page, asset.asset_id).locator('.playlist-row__title')
    ).to_have_text('TPS Reports')
    asset.refresh_from_db()
    assert asset.name == 'TPS Reports'


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('width', 'height'),
    [(1400, 900), (390, 844)],
    ids=['desktop', 'phone'],
)
def test_long_address_stays_inside_its_library_row(
    reset_assets: None, page: Page, width: int, height: int
) -> None:
    """A web page's address is shown under its name on one line. A
    long one must end in an ellipsis inside the row: it used to run
    through the duration, loops and buttons and make the whole page
    scroll sideways."""
    asset = Asset.objects.create(
        **{
            **asset_active,
            'asset_id': 'long-address',
            'name': 'Quarterly dashboard',
            'mimetype': 'webpage',
            'uri': 'https://dashboards.example.com/d/' + 'tps-report-' * 26,
        }
    )
    page.set_viewport_size({'width': width, 'height': height})
    page.goto(ASSETS_URL)
    row = _library_row(page, asset.asset_id)
    address = row.locator('.library-row__address')
    expect(address).to_be_visible()

    edges = row.evaluate(
        """row => {
            const right = el => el.getBoundingClientRect().right
            return {
                row: right(row),
                address: right(row.querySelector('.library-row__address')),
                page: document.documentElement.scrollWidth,
                window: document.documentElement.clientWidth,
            }
        }"""
    )
    assert edges['address'] <= edges['row'], edges
    assert edges['page'] <= edges['window'], edges


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_dialog_saves_in_place(reset_assets: None, page: Page) -> None:
    """Saving the Edit dialog swaps the tables in place: the page is
    not reloaded, so the operator stays where they were. (The form is
    created by an Alpine x-if after htmx has scanned the page, and
    until it was handed to htmx its hx-post did nothing and Save was
    a full page load.)"""
    asset = Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    # Survives only as long as this document does.
    page.evaluate('window.__sameDocument = true')
    _open_edit_modal(page, asset.asset_id)
    page.locator('form[action*="/update"] input[name="name"]').fill(
        'Bill Lumbergh memo'
    )

    assert _submit_edit_form(page, asset.asset_id) == 200

    _wait_alpine(page, 'state.mode', None)
    expect(
        _library_row(page, asset.asset_id).locator(
            '.inline-edit--name .inline-edit__value'
        )
    ).to_have_text('Bill Lumbergh memo')
    assert page.evaluate('window.__sameDocument === true')
    asset.refresh_from_db()
    assert asset.name == 'Bill Lumbergh memo'


# ---------------------------------------------------------------------------
# 3. Add asset
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_modal_opens(reset_assets: None, page: Page) -> None:
    page.goto(ASSETS_URL)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_via_url(reset_assets: None, page: Page) -> None:
    page.goto(ASSETS_URL)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')

    page.locator('input[name="uri"]').fill('https://example.com')
    page.locator('#add-form').click()

    _wait_db(
        lambda: Asset.objects.filter(uri='https://example.com').exists(),
        description='asset persisted to DB',
    )
    asset = Asset.objects.get(uri='https://example.com')
    assert asset.mimetype == 'webpage'
    assert asset.duration == settings['default_duration']
    # A new asset goes straight into Enabled, and shows in the library.
    assert asset.is_enabled is True
    expect(_slot_rows(page, asset.asset_id)).to_have_count(1)
    expect(_library_row(page, asset.asset_id)).to_be_visible()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_url_field_is_empty_on_reopen(
    reset_assets: None, page: Page
) -> None:
    """Regression: the URL typed into one Add is gone by the
    next one. The modal is hidden with ``x-show``, not unmounted, so
    the field survives a close — the operator adding a second web
    asset was met with the first one's URL still in the box, one
    unnoticed Enter away from a duplicate. openAdd() resets the Add
    pane on every open."""
    page.goto(ASSETS_URL)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')

    page.locator('input[name="uri"]').fill('https://engadget.com')
    page.locator('#add-form').click()

    _wait_db(
        lambda: Asset.objects.filter(uri='https://engadget.com').exists(),
        description='first asset persisted to DB',
    )
    _wait_alpine(page, 'state.mode', None)

    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')
    expect(page.locator('input[name="uri"]')).to_have_value('')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_modal_reopens_on_the_url_tab(
    reset_assets: None, page: Page
) -> None:
    """Same staleness one tab over: leaving the modal on Upload
    file (or Apps) parked the next open there too, so the default entry
    point for a web asset was whatever the last visit happened to
    touch."""
    page.goto(ASSETS_URL)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')

    page.get_by_role('tab', name='Upload file').click()
    _wait_alpine(page, 'state.tab', 'file')
    # Escape over the Cancel button: every pane renders its own footer,
    # so several "Cancel" buttons live in this DOM at once.
    page.keyboard.press('Escape')
    _wait_alpine(page, 'state.mode', None)

    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.tab', 'uri')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_via_image_upload(reset_assets: None, page: Page) -> None:
    image_file = '/tmp/image.png'
    page.goto(ASSETS_URL)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')

    # Switch to the Upload File tab inside the add-asset modal.
    page.get_by_role('tab', name='Upload file').click()
    page.locator('input[name="file_upload"]').set_input_files(image_file)

    _wait_db(
        lambda: Asset.objects.count() == 1,
        timeout=30.0,
        description='image upload persisted',
    )
    asset = Asset.objects.first()
    assert asset is not None
    # _prettify_upload_name strips extension and title-cases the stem.
    assert asset.name == 'Image'
    assert asset.mimetype == 'image'
    assert asset.duration == settings['default_duration']


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_asset_via_video_upload(reset_assets: None, page: Page) -> None:
    with _TemporaryCopy('tests/assets/asset.mov', 'video.mov') as video:
        page.goto(ASSETS_URL)
        page.locator('#add-asset-button').click()
        _wait_alpine(page, 'state.mode', 'add')
        page.get_by_role('tab', name='Upload file').click()
        page.locator('input[name="file_upload"]').set_input_files(video)

        _wait_db(
            lambda: Asset.objects.count() == 1,
            timeout=30.0,
            description='video upload persisted',
        )

    asset = Asset.objects.first()
    assert asset is not None
    assert asset.name == 'Video'
    assert asset.mimetype == 'video'
    # Video uploads land with the placeholder default_duration and
    # is_processing=True, then normalize_video_asset ffprobes the
    # file out-of-band on Celery. Wait for the worker's terminal
    # write instead of asserting the transient placeholder — racing
    # the worker either way is flaky, and the wait doubles as the
    # regression guard for the worker reading the wrong DB (it used
    # to die with "no such table: assets", leaving the row stuck on
    # "Processing" forever).
    _wait_db(
        lambda: Asset.objects.filter(is_processing=False).count() == 1,
        timeout=30.0,
        description='video normalisation reached terminal state',
    )
    asset = Asset.objects.first()
    assert asset is not None
    # ffprobe'd duration of tests/assets/asset.mov (5.57 s, floored),
    # committed by the worker on both the accept and reject paths.
    assert asset.duration == 5
    # The test container sets no DEVICE_TYPE → empty HW-decode set →
    # the mpeg4 source is rejected by the codec gate: on_failure
    # writes the operator-facing error and disables the row.
    assert asset.is_enabled is False
    assert (asset.metadata or {}).get('error_message')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_two_uploads_in_one_modal_session(
    reset_assets: None, page: Page
) -> None:
    with (
        _TemporaryCopy('tests/assets/asset.mov', 'video.mov') as video,
        _TemporaryCopy(
            'src/anthias_server/app/static/img/standby.png', 'standby.png'
        ) as image,
    ):
        page.goto(ASSETS_URL)
        page.locator('#add-asset-button').click()
        _wait_alpine(page, 'state.mode', 'add')
        page.get_by_role('tab', name='Upload file').click()
        page.locator('input[name="file_upload"]').set_input_files(image)
        expect(
            page.locator(
                'li.library-row .playlist-row__title', has_text='Standby'
            )
        ).to_be_visible(timeout=30_000)
        page.locator('input[name="file_upload"]').set_input_files(video)
        expect(
            page.locator(
                'li.library-row .playlist-row__title', has_text='Video'
            )
        ).to_be_visible(timeout=30_000)

    assets = list(Asset.objects.order_by('name'))
    assert len(assets) == 2
    assert {a.name for a in assets} == {'Standby', 'Video'}


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_add_multiple_uploads_at_once(reset_assets: None, page: Page) -> None:
    """Regression for #3045: selecting several files in one go uploads
    every one of them. The file input carries ``multiple`` and
    uploadFiles() in home.ts POSTs them sequentially against the
    single-file assets_upload endpoint. Multi-file upload existed in
    the React UI (#2778) but was dropped in the #2818 rewrite."""
    with (
        _TemporaryCopy(
            'src/anthias_server/app/static/img/standby.png', 'alpha.png'
        ) as alpha,
        _TemporaryCopy(
            'src/anthias_server/app/static/img/anthias-loading.png', 'beta.png'
        ) as beta,
    ):
        page.goto(ASSETS_URL)
        page.locator('#add-asset-button').click()
        _wait_alpine(page, 'state.mode', 'add')
        page.get_by_role('tab', name='Upload file').click()

        # The picker only allows multi-select because the input has the
        # `multiple` attribute — set_input_files with a list asserts it
        # and exercises the sequential per-file upload loop.
        page.locator('input[name="file_upload"]').set_input_files(
            [alpha, beta]
        )

        _wait_db(
            lambda: Asset.objects.count() == 2,
            timeout=30.0,
            description='both uploads persisted',
        )

    assets = list(Asset.objects.order_by('name'))
    assert {a.name for a in assets} == {'Alpha', 'Beta'}
    assert all(a.mimetype == 'image' for a in assets)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_multi_upload_skips_rejected_file_and_continues(
    reset_assets: None, page: Page
) -> None:
    """A file the server refuses (invalid type → HTTP 200 + error
    toast) must not silently abort the batch: the error surfaces and
    the remaining valid files still upload. The invalid file is first
    in the selection so the valid one only lands if the loop carried
    on past the rejection."""
    junk = os.path.join(tempfile.gettempdir(), 'junk.bin')
    with open(junk, 'wb') as fh:
        fh.write(b'\x00\x01\x02\x03')
    try:
        with _TemporaryCopy(
            'src/anthias_server/app/static/img/standby.png', 'good.png'
        ) as good:
            page.goto(ASSETS_URL)
            page.locator('#add-asset-button').click()
            _wait_alpine(page, 'state.mode', 'add')
            page.get_by_role('tab', name='Upload file').click()

            # Playwright can't mix buffers with paths in one
            # set_input_files call, so the junk file is written to disk
            # above. The invalid file is first so the valid one only
            # lands if the loop carried on past the rejection.
            page.locator('input[name="file_upload"]').set_input_files(
                [junk, good]
            )

            # The rejected file surfaces a server error toast...
            toast = page.locator('.app-toast--error').first
            expect(toast).to_be_visible(timeout=30_000)
            expect(toast).to_contain_text('Invalid file type')

            # ...and the valid file that followed it still uploads.
            _wait_db(
                lambda: Asset.objects.count() == 1,
                timeout=30.0,
                description='valid file uploaded despite earlier rejection',
            )
    finally:
        try:
            os.remove(junk)
        except FileNotFoundError:
            pass

    asset = Asset.objects.first()
    assert asset is not None
    assert asset.name == 'Good'
    assert asset.mimetype == 'image'


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drop_file_anywhere_on_page_uploads_it(
    reset_assets: None, page: Page
) -> None:
    """Dragging a file onto the asset list uploads it.

    The drop target used to be the dashed zone inside the add-asset
    modal and nothing else, so the gesture everyone tries first — drag
    a video straight onto the tables — fell through to the browser,
    which navigated the tab to the local file. The drop here is
    dispatched on the tables, which are not a dropzone and never
    were.
    """
    with _TemporaryCopy(
        'src/anthias_server/app/static/img/standby.png', 'dropped.png'
    ) as image:
        page.goto(ASSETS_URL)
        _disable_asset_poll(page)
        _drop_files_on_page(page, [image], selector='#asset-table')

        # The batch's progress UI lives in the add modal's upload pane,
        # so a drop opens it there rather than uploading invisibly.
        _wait_alpine(page, 'state.tab', 'file')

        _wait_db(
            lambda: Asset.objects.count() == 1,
            timeout=30.0,
            description='dropped image persisted',
        )

    asset = Asset.objects.first()
    assert asset is not None
    assert asset.name == 'Dropped'
    assert asset.mimetype == 'image'


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_file_drag_is_claimed_from_the_browser(
    reset_assets: None, page: Page
) -> None:
    """A drag the page does not cancel belongs to the browser, which
    opens the dropped file and takes the page with it. Cancelling both
    dragenter and dragover is what keeps the drop ours, so it is
    asserted directly rather than inferred from the upload landing."""
    page.goto(ASSETS_URL)
    _disable_asset_poll(page)

    claimed = page.evaluate(
        """() => {
            const transfer = new DataTransfer();
            transfer.items.add(
                new File(['x'], 'clip.mp4', { type: 'video/mp4' })
            );
            const target = document.getElementById('asset-table');
            const dispatch = (type) => {
                const event = new DragEvent(type, {
                    dataTransfer: transfer,
                    bubbles: true,
                    cancelable: true,
                });
                target.dispatchEvent(event);
                return event.defaultPrevented;
            };
            return {
                dragenter: dispatch('dragenter'),
                dragover: dispatch('dragover'),
            };
        }"""
    )

    assert claimed == {'dragenter': True, 'dragover': True}
    # And the operator is told the page will take it.
    expect(page.locator('.upload-drop-overlay')).to_be_visible()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drag_over_the_add_modals_url_pane_shows_the_drop_target(
    reset_assets: None, page: Page
) -> None:
    """The Add modal open on "From URL" still takes a dropped file, so
    it has to say so. The dashed dropzone lives on the upload pane and
    is not on screen here, and the page overlay used to stand down for
    any open modal — leaving the one pane where a drop works with no
    sign that it does. It shows in its --layered form instead: the
    card, without a second veil over a modal that already dimmed the
    page."""
    page.goto(ASSETS_URL)
    _disable_asset_poll(page)
    page.locator('#add-asset-button').click()
    _wait_alpine(page, 'state.mode', 'add')
    # openAdd() lands a non-upload open on the URL pane.
    _wait_alpine(page, 'state.tab', 'uri')

    # Dispatched on the URL box itself: it exists only on this pane,
    # and it is where the pointer would be when the operator gives up
    # on typing a URL and drags the file in instead.
    _dispatch_file_dragenter(page, 'input[name="uri"]')

    overlay = page.locator('.upload-drop-overlay')
    expect(overlay).to_be_visible()
    expect(overlay).to_have_class(re.compile(r'upload-drop-overlay--layered'))
    # The veil is the modal's own, not two stacked.
    assert (
        page.evaluate(
            """() => getComputedStyle(
                document.querySelector('.upload-drop-overlay')
            ).backgroundColor"""
        )
        == 'rgba(0, 0, 0, 0)'
    )


# ---------------------------------------------------------------------------
# 4. Edit / preview / delete modals
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_modal_opens_with_asset(reset_assets: None, page: Page) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Edit"]'
    ).click()
    _wait_alpine(page, 'state.mode', 'edit')
    assert (
        _alpine_state(page, 'state.editAsset && state.editAsset.asset_id')
        == asset_active['asset_id']
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_changes_duration(reset_assets: None, page: Page) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Edit"]'
    ).click()
    _wait_alpine(page, 'state.mode', 'edit')

    # #edit-duration, not a bare name selector: every table row now
    # carries a click-to-edit duration input of the same name.
    page.locator('#edit-duration').fill('333')
    page.locator('form[action*="/update"] button[type="submit"]').click()

    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_active['asset_id']).duration
            == 333
        ),
        description='duration update persisted',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_changes_loops(reset_assets: None, page: Page) -> None:
    """The Loops field in the edit modal persists to metadata and the
    rows show it after the swap."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])

    page.locator('#edit-loops').fill('3')
    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_active['asset_id']).metadata.get(
                'loops'
            )
            == 3
        ),
        description='loops update persisted',
    )
    # No slot has a count of its own, so both rows follow the asset.
    for row in (
        _library_row(page, asset_active['asset_id']),
        _slot_rows(page, asset_active['asset_id']),
    ):
        expect(
            row.locator('.inline-edit--loops .inline-edit__value')
        ).to_have_text('3×')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_bulk_edit_loops_via_modal(reset_assets: None, page: Page) -> None:
    """Drive the real bulk-edit modal end to end: tick a library row,
    open Edit from the bulk bar, tick Loops, apply, and verify persistence
    — the whole surface the apply_dates group used to occupy."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    row = _library_row(page, asset_active['asset_id'])
    expect(row).to_be_visible()
    _disable_asset_poll(page)

    row.locator('input.playlist-check').check()
    expect(page.locator('.bulk-bar')).to_be_visible()
    page.locator('.bulk-bar button:has-text("Edit")').click()

    apply_toggle = page.locator('input[name="apply_loops"]')
    expect(apply_toggle).to_be_visible()
    apply_toggle.check()
    page.locator('#bulk-loops').fill('4')
    page.locator('form[action*="bulk/update"] button[type="submit"]').click()

    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_active['asset_id']).metadata.get(
                'loops'
            )
            == 4
        ),
        description='bulk loops persisted',
    )
    # A successful apply closes the modal and spends the selection,
    # and the rows show the new count. (Asserted on the page, not on
    # Alpine state: this form posts natively, so the page reloads.)
    expect(page.locator('#bulk-edit-modal-title')).to_be_hidden()
    expect(page.locator('.bulk-bar')).to_be_hidden()
    expect(
        row.locator('.inline-edit--loops .inline-edit__value')
    ).to_have_text('4×')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_renames_asset(reset_assets: None, page: Page) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])

    page.locator('#edit-name').fill('TPS Reports — Final Notice')
    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_active['asset_id']).name
            == 'TPS Reports — Final Notice'
        ),
        description='rename persisted',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_save_shows_success_toast(reset_assets: None, page: Page) -> None:
    """Whichever submit path fires (htmx HX-Trigger or full-page
    redirect + Django messages), a success toast must surface."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])

    page.locator('#edit-name').fill('Toast check')
    _submit_edit_form(page, asset_active['asset_id'])

    toast = page.locator('.app-toast--success').first
    expect(toast).to_be_visible()
    expect(toast).to_contain_text('Changes saved')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_toggles_nocache_and_skip_asset_check(
    reset_assets: None, page: Page
) -> None:
    """The two Advanced switches post hidden-false/checkbox-true pairs
    that _checkbox() resolves — both directions must persist."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    _open_advanced_section(page)

    for box_id in ('edit-nocache', 'edit-skip'):
        box = page.locator(f'#{box_id}')
        expect(box).not_to_be_checked()
        page.locator(f'label[for="{box_id}"]').click()
        expect(box).to_be_checked()

    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    def _flags_set() -> bool:
        a = Asset.objects.get(asset_id=asset_active['asset_id'])
        return a.nocache is True and a.skip_asset_check is True

    _wait_db(_flags_set, description='advanced switches persisted')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_webpage_refresh_interval_persists(
    reset_assets: None, page: Page
) -> None:
    """The auto-refresh field renders for webpage assets only and
    lands in metadata.refresh_interval_s — feature #2813's UI path."""
    Asset.objects.create(**{**asset_active, 'mimetype': 'webpage'})
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    _open_advanced_section(page)

    refresh = page.locator('#edit-refresh-interval')
    expect(refresh).to_be_visible()
    refresh.fill('120')

    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    _wait_db(
        lambda: (
            (
                Asset.objects.get(asset_id=asset_active['asset_id']).metadata
                or {}
            ).get('refresh_interval_s')
            == 120
        ),
        description='refresh interval persisted',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_refresh_interval_hidden_for_non_webpage(
    reset_assets: None, page: Page
) -> None:
    Asset.objects.create(**asset_active)  # image asset
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    _open_advanced_section(page)
    expect(page.locator('#edit-refresh-interval')).to_have_count(0)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_duration_editable_for_video_capped_at_natural(
    reset_assets: None, page: Page
) -> None:
    """A video's duration is editable but capped at 1× its probed
    length (metadata.duration_seconds): shorter cuts the slot, longer
    snaps back — Loops is how a video repeats. The input carries the
    cap as its max attribute and shows the probed length."""
    Asset.objects.create(
        **{
            **asset_active,
            'mimetype': 'video',
            'duration': 42,
            'metadata': {'duration_seconds': 42},
        }
    )
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    expect(page.locator('#edit-duration')).to_be_enabled()
    expect(page.locator('#edit-duration')).to_have_value('42')
    expect(page.locator('#edit-duration')).to_have_attribute('max', '42')

    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    # The POST is awaited by _submit_edit_form, so the server has
    # already processed the save — the probed duration must survive.
    assert Asset.objects.get(asset_id=asset_active['asset_id']).duration == 42


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_modal_cancel_discards_changes(
    reset_assets: None, page: Page
) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])

    page.locator('#edit-name').fill('Never saved')
    page.locator('form[action*="/update"] button:has-text("Cancel")').click()
    _wait_alpine(page, 'state.mode', None)

    # Cancel fires no POST; once Alpine dropped the modal the DB can
    # be asserted directly.
    assert (
        Asset.objects.get(asset_id=asset_active['asset_id']).name
        == asset_active['name']
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_preview_modal_opens(reset_assets: None, page: Page) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Preview"]'
    ).click()
    _wait_alpine(
        page,
        'state.previewAsset && state.previewAsset.asset_id',
        asset_active['asset_id'],
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_preview_modal_renders_image_and_done_closes(
    reset_assets: None, page: Page
) -> None:
    """An image asset previews via /assets/<id>/preview inside the
    modal; the Done button drops the Alpine state again."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Preview"]'
    ).click()
    _wait_alpine(
        page,
        'state.previewAsset && state.previewAsset.asset_id',
        asset_active['asset_id'],
    )
    img = page.locator('img.preview-media')
    expect(img).to_be_visible()
    src = img.get_attribute('src')
    assert src and f'/assets/{asset_active["asset_id"]}/preview' in src
    # The file itself is downloaded from here: the rows carry no
    # Download button of their own.
    expect(page.locator('a.preview-download')).to_have_attribute(
        'href', f'/assets/{asset_active["asset_id"]}/download/'
    )
    expect(page.locator('a.preview-download')).to_be_visible()

    page.get_by_role('button', name='Done').click()
    _wait_alpine(page, 'state.previewAsset', None)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_preview_iframe_is_shielded_from_a_file_drag(
    reset_assets: None, page: Page
) -> None:
    """Drag events do not cross a browsing-context boundary, so a file
    released over a webpage preview would belong to the iframe and the
    frame would navigate away from the asset — the one surface the
    page-wide drop handlers cannot claim. The frame leaves hit-testing
    for the length of the drag instead, handing those events back to
    the page, which refuses the drop without navigating anything."""
    Asset.objects.create(**dict(asset_active, mimetype='webpage'))
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Preview"]'
    ).click()
    _wait_alpine(
        page,
        'state.previewAsset && state.previewAsset.asset_id',
        asset_active['asset_id'],
    )
    frame = page.locator('iframe.preview-media--frame')
    expect(frame).to_be_visible()
    # A web page is not a file: nothing to download.
    expect(page.locator('a.preview-download')).to_be_hidden()

    pointer_events = """() => getComputedStyle(
        document.querySelector('iframe.preview-media--frame')
    ).pointerEvents"""

    # With no drag in flight the frame stays interactive: the shield
    # must not cost the operator the ability to use the preview.
    assert page.evaluate(pointer_events) == 'auto'

    # A file drag entering the page. It is dispatched on the modal
    # overlay because that is the page's own document, which the
    # pointer has to cross to reach the frame in the middle of it.
    page.evaluate(
        """() => {
            const transfer = new DataTransfer();
            transfer.items.add(
                new File(['x'], 'clip.mp4', { type: 'video/mp4' })
            );
            document.querySelector('.modal-overlay--nested').dispatchEvent(
                new DragEvent('dragenter', {
                    dataTransfer: transfer,
                    bubbles: true,
                    cancelable: true,
                })
            );
        }"""
    )

    page.wait_for_function(
        f'{pointer_events.strip()} === "none"', timeout=DEFAULT_TIMEOUT_MS
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_delete_confirm_modal_opens_with_pending_id(
    reset_assets: None, page: Page
) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Delete this asset"]'
    ).click()
    _wait_alpine(page, 'state.pendingDeleteId', asset_active['asset_id'])


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drop_over_a_dialog_says_how_to_retry(
    reset_assets: None, page: Page
) -> None:
    """A dialog that owns the screen refuses the drop — but not in
    silence. Every dragover on the page is cancelled, so the cursor
    spends the whole drag telling the operator this is a drop target;
    releasing into nothing after that reads as a file that vanished.
    The refusal names the way out instead."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Delete this asset"]'
    ).click()
    _wait_alpine(page, 'state.pendingDeleteId', asset_active['asset_id'])

    with _TemporaryCopy(
        'src/anthias_server/app/static/img/standby.png', 'refused.png'
    ) as image:
        _drop_files_on_page(page, [image])

        toast = page.locator('.app-toast--info').first
        expect(toast).to_be_visible()
        expect(toast).to_contain_text('Close this dialog first')

    # Refused means refused: no upload started, and the Add modal did
    # not open on top of the prompt the operator was answering.
    assert _alpine_state(page, 'state.mode') is None
    assert Asset.objects.count() == 1


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_delete_confirm_removes_asset(reset_assets: None, page: Page) -> None:
    """Confirming deletes the asset and redraws the tables in place:
    its library row and its slot go without a page reload."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    row = _library_row(page, asset_active['asset_id'])
    expect(row).to_be_visible()
    expect(_slot_rows(page, asset_active['asset_id'])).to_have_count(1)
    _disable_asset_poll(page)
    # A full page load would wipe this.
    page.evaluate('() => { window.__sameDocument = true; }')

    row.locator('button[title="Delete this asset"]').click()
    _wait_alpine(page, 'state.pendingDeleteId', asset_active['asset_id'])
    page.locator('.confirm-delete').click()

    expect(row).to_have_count(0)
    expect(_slot_rows(page, asset_active['asset_id'])).to_have_count(0)
    _wait_alpine(page, 'state.pendingDeleteId', None)
    _wait_db(
        lambda: Asset.objects.count() == 0,
        description='asset removed from DB',
    )
    assert page.evaluate('() => window.__sameDocument === true'), (
        'the page reloaded instead of swapping the tables'
    )
    expect(page.locator('.app-toast--success').first).to_contain_text(
        'Asset deleted'
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_delete_confirmation_names_where_the_asset_is_used(
    reset_assets: None, page: Page
) -> None:
    """Deleting from the library is the one destructive ``x``, so the
    confirmation says what else goes: an asset that still plays names
    the lists it is in, and deleting it takes its slots with it. An
    asset used nowhere gets the plain question."""
    Asset.objects.create(**asset_active)
    unused = _create_unused(asset_disabled)
    used_id = asset_active['asset_id']
    page.goto(ASSETS_URL)
    expect(_slot_rows(page, used_id)).to_have_count(1)
    _disable_asset_poll(page)
    dialog = page.get_by_role('dialog', name='Delete asset?')
    warning = dialog.locator('.modal-alert--warn')

    # Used nowhere: no warning.
    _library_row(page, unused.asset_id).locator(
        'button[title="Delete this asset"]'
    ).click()
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text(asset_disabled['name'])
    expect(warning).to_be_hidden()
    dialog.get_by_role('button', name='Cancel').click()
    expect(dialog).to_be_hidden()

    # Still in Enabled: the warning names it.
    _library_row(page, used_id).locator(
        'button[title="Delete this asset"]'
    ).click()
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text(asset_active['name'])
    expect(warning).to_be_visible()
    expect(warning).to_contain_text('still used in')
    expect(warning.locator('strong')).to_have_text('Enabled')

    page.locator('.confirm-delete').click()

    expect(_library_row(page, used_id)).to_have_count(0)
    expect(page.locator(ENABLED_ROWS)).to_have_count(0)
    expect(_library_row(page, unused.asset_id)).to_be_visible()
    _wait_db(
        lambda: not Asset.objects.filter(asset_id=used_id).exists(),
        description='asset deleted',
    )
    assert not PlaylistItem.objects.filter(asset_id=used_id).exists()
    assert Asset.objects.filter(asset_id=unused.asset_id).exists()


# ---------------------------------------------------------------------------
# 4b. Advanced schedule (day-parting) — issue #2988
# ---------------------------------------------------------------------------


def _open_edit_modal(page: Page, asset_id: str) -> None:
    """Click a library row's Edit button and wait for the modal's
    Alpine state. Slots have no Edit button: an asset is edited in
    one place."""
    row = _library_row(page, asset_id)
    expect(row).to_be_visible()
    _disable_asset_poll(page)
    row.locator('button[title="Edit"]').click()
    _wait_alpine(page, 'state.mode', 'edit')


def _open_advanced_section(page: Page) -> None:
    """Expand the collapsible Advanced disclosure inside the edit
    modal (closed by default when the asset has no advanced values)."""
    toggle = page.locator('.modal-section__toggle')
    if toggle.get_attribute('aria-expanded') != 'true':
        toggle.click()
    expect(page.locator('#edit-play-from')).to_be_visible()


def _set_flatpickr_time(
    page: Page, input_id: str, hour: int, minute: int, meridiem: str | None
) -> None:
    """Drive a Flatpickr time picker the way an operator does: click
    the input so the picker pops open, type into its hour/minute
    spinners, click the AM/PM toggle into the requested state, then
    click a neutral spot to commit. (NOT Escape — the modal overlay
    listens for ``keydown.escape.window`` and would close the whole
    edit modal.) ``meridiem=None`` for 24-hour mode."""
    page.locator(f'#{input_id}').click()
    picker = page.locator('.flatpickr-calendar.open')
    expect(picker).to_have_count(1)
    expect(picker).to_be_visible()
    assert picker.evaluate("el => el.closest('[x-trap]') !== null"), (
        'The picker must stay inside the modal focus trap.'
    )
    # Real keystrokes, not fill(): Flatpickr's spinners select-all on
    # focus and reformat on key input, so programmatic value-setting
    # gets clobbered by its own normalisation pass.
    picker.locator('input.flatpickr-hour').click()
    expect(picker.locator('input.flatpickr-hour')).to_be_focused()
    page.keyboard.type(str(hour), delay=50)
    picker.locator('input.flatpickr-minute').click()
    expect(picker.locator('input.flatpickr-minute')).to_be_focused()
    page.keyboard.type(f'{minute:02d}', delay=50)
    # Flatpickr only writes the spinner state back to the bound input
    # on blur of the spinner — Tab commits it.
    page.keyboard.press('Tab')
    if meridiem is not None:
        ampm = picker.locator('.flatpickr-am-pm')
        expect(ampm).to_be_visible()
        # The toggle flips on click; at most one flip needed.
        if ampm.inner_text().strip().upper() != meridiem.upper():
            ampm.click()
        expect(ampm).to_have_text(meridiem.upper())
    page.get_by_role('heading', name='Edit asset').click()
    expect(picker).not_to_be_visible()


def _submit_edit_form(page: Page, asset_id: str) -> int:
    """Submit the edit form and return the HTTP status of the
    assets_update POST it fires. Either submission path is fine —
    an htmx hx-post answers 200 with the table partial, a native
    form submit answers 302 back to Assets — the regression assertions
    only care that the POST didn't 5xx."""
    with page.expect_response(
        lambda r: (
            f'/assets/{asset_id}/update/' in r.url
            and r.request.method == 'POST'
        )
    ) as resp_info:
        page.locator('form[action*="/update"] button[type="submit"]').click()
    return resp_info.value.status


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_play_window_with_12_hour_time_picker(
    reset_assets: None, page: Page
) -> None:
    """Regression for issue #2988: with the default 12-hour clock,
    the Play from / Play until Flatpickr pickers post "02:30 PM"-shaped
    values, which assets_update used to crash on (int('30 PM') →
    ValueError → HTTP 500). Picking times through the real picker UI
    must save cleanly and persist the 24-hour equivalents."""
    from datetime import time as time_of_day

    assert settings['use_24_hour_clock'] is False, (
        'precondition: this test exercises the 12-hour clock default'
    )
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    _open_advanced_section(page)

    _set_flatpickr_time(page, 'edit-play-from', 2, 30, 'PM')
    _set_flatpickr_time(page, 'edit-play-to', 11, 45, 'PM')

    # The pickers must have produced 12-hour strings — that's the
    # exact shape the original bug choked on.
    expect(page.locator('#edit-play-from')).to_have_value('2:30 PM')
    expect(page.locator('#edit-play-to')).to_have_value('11:45 PM')

    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500, (
        f'assets_update returned HTTP {status} for a 12-hour play window'
    )

    def _persisted() -> bool:
        a = Asset.objects.get(asset_id=asset_active['asset_id'])
        return a.play_time_from == time_of_day(14, 30) and (
            a.play_time_to == time_of_day(23, 45)
        )

    _wait_db(_persisted, description='12-hour play window persisted')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_edit_play_days_and_clear_play_window(
    reset_assets: None, page: Page
) -> None:
    """The weekday picker persists a play_days subset, and clearing
    both time fields resets the day-parting window to all-day."""
    Asset.objects.create(
        **{
            **asset_active,
            'play_time_from': '09:00:00',
            'play_time_to': '17:00:00',
        }
    )
    page.goto(ASSETS_URL)
    _open_edit_modal(page, asset_active['asset_id'])
    # Asset has a non-default play window, so Advanced auto-expands.
    expect(page.locator('#edit-play-from')).to_be_visible()

    # Uncheck Sat (6) + Sun (7). The checkboxes are visually hidden
    # behind the chip-styled labels, so click the label like a user.
    for day in (6, 7):
        box = page.locator(f'input[name="play_days"][value="{day}"]')
        expect(box).to_be_checked()
        page.locator(
            f'label.weekday:has(input[name="play_days"][value="{day}"])'
        ).click()
        expect(box).not_to_be_checked()

    # Clear both time fields → "play all day".
    page.locator('#edit-play-from').fill('')
    page.locator('#edit-play-to').fill('')
    # Dismiss the time picker the focus popped open so it doesn't
    # overlay the Save button.
    page.get_by_role('heading', name='Edit asset').click()
    expect(page.locator('.flatpickr-calendar.open')).to_have_count(0)

    status = _submit_edit_form(page, asset_active['asset_id'])
    assert status < 500

    def _persisted() -> bool:
        a = Asset.objects.get(asset_id=asset_active['asset_id'])
        return (
            a.get_play_days() == [1, 2, 3, 4, 5]
            and a.play_time_from is None
            and a.play_time_to is None
        )

    _wait_db(_persisted, description='weekday subset + cleared window')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_delete_cancel_keeps_asset(reset_assets: None, page: Page) -> None:
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    expect(_library_row(page, asset_active['asset_id'])).to_be_visible()
    _disable_asset_poll(page)

    _library_row(page, asset_active['asset_id']).locator(
        'button[title="Delete this asset"]'
    ).click()
    _wait_alpine(page, 'state.pendingDeleteId', asset_active['asset_id'])
    page.get_by_role('dialog', name='Delete asset?').get_by_role(
        'button', name='Cancel'
    ).click()
    _wait_alpine(page, 'state.pendingDeleteId', None)

    # Cancel fires no POST — assert the row survived directly.
    assert Asset.objects.filter(asset_id=asset_active['asset_id']).exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_day_parted_asset_renders_schedule_chips(
    reset_assets: None, page: Page
) -> None:
    """A weekday-filtered, day-parted asset must render its weekday
    and time-window chips on its library row (12-hour clock default)."""
    Asset.objects.create(
        **{
            **asset_active,
            'play_days': '[1, 3, 5]',
            'play_time_from': '09:00:00',
            'play_time_to': '17:30:00',
        }
    )
    page.goto(ASSETS_URL)
    row = _library_row(page, asset_active['asset_id'])
    expect(row).to_be_visible()
    for label in ('Mon', 'Wed', 'Fri'):
        expect(row.locator('.schedule-chip', has_text=label)).to_be_visible()
    expect(
        row.locator('.schedule-chip', has_text='9:00 AM – 5:30 PM')
    ).to_be_visible()
    # No 'Everyday' chip when a weekday subset is active.
    expect(row.locator('.schedule-chip', has_text='Everyday')).to_have_count(0)


# ---------------------------------------------------------------------------
# 5. Enable / disable
# ---------------------------------------------------------------------------
#
# There is no enable switch. An asset plays when it holds a slot in
# Enabled (or in a playlist that is in Enabled), so enabling is adding
# a slot and disabling is removing the last one; ``is_enabled`` follows.


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_plus_on_library_row_adds_slot_and_enables(
    reset_assets: None, page: Page
) -> None:
    """Enable is one press: ``+`` on a library row gives the asset a
    slot at the end of Enabled and switches it on."""
    asset = _create_unused(asset_disabled)
    page.goto(ASSETS_URL)
    row = _library_row(page, asset.asset_id)
    expect(row).to_be_visible()
    expect(page.locator(ENABLED_ROWS)).to_have_count(0)
    _disable_asset_poll(page)

    row.locator('.row-add').click()

    slot = _slot_rows(page, asset.asset_id)
    expect(slot).to_have_count(1)
    expect(slot).not_to_have_class(re.compile(r'\bis-off\b'))
    expect(row.locator('.schedule-chip--on')).to_contain_text('Enabled')
    expect(row.locator('.schedule-chip--disabled')).to_have_count(0)
    _wait_db(
        lambda: Asset.objects.get(asset_id=asset.asset_id).is_enabled is True,
        description='asset is_enabled flipped to True',
    )
    assert _enabled_slots() == [asset.asset_id]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_x_on_slot_removes_it_and_disables_asset(
    reset_assets: None, page: Page
) -> None:
    """Disable is one press too: the ``x`` on an Enabled row removes
    that slot, with no confirmation because nothing is lost. The asset
    stays in the library, now switched off."""
    Asset.objects.create(**asset_active)
    page.goto(ASSETS_URL)
    slot = _slot_rows(page, asset_active['asset_id'])
    expect(slot).to_have_count(1)
    _disable_asset_poll(page)

    slot.locator('.row-x').click()

    expect(slot).to_have_count(0)
    assert _alpine_state(page, 'state.pendingDeleteId') is None
    row = _library_row(page, asset_active['asset_id'])
    expect(row).to_be_visible()
    expect(row.locator('.schedule-chip--disabled')).to_have_text('Not playing')
    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_active['asset_id']).is_enabled
            is False
        ),
        description='asset is_enabled flipped to False',
    )
    assert not PlaylistItem.objects.filter(
        asset_id=asset_active['asset_id']
    ).exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_asset_can_hold_two_slots_and_x_removes_one_at_a_time(
    reset_assets: None, page: Page
) -> None:
    """The same asset may play more than once. Each ``x`` removes one
    slot; the asset stays on until its last slot goes, and the file is
    kept even then."""
    Asset.objects.create(**asset_active)
    asset_id = asset_active['asset_id']
    page.goto(ASSETS_URL)
    row = _library_row(page, asset_id)
    slots = _slot_rows(page, asset_id)
    expect(slots).to_have_count(1)
    _disable_asset_poll(page)

    row.locator('.row-add').click()
    expect(slots).to_have_count(2)
    expect(row.locator('.schedule-chip--on')).to_contain_text('Enabled ×2')

    slots.first.locator('.row-x').click()
    expect(slots).to_have_count(1)
    expect(row.locator('.schedule-chip--on')).to_have_text('Enabled')
    assert Asset.objects.get(asset_id=asset_id).is_enabled is True

    slots.first.locator('.row-x').click()
    expect(slots).to_have_count(0)
    expect(row).to_be_visible()
    expect(row.locator('.schedule-chip--disabled')).to_have_text('Not playing')
    _wait_db(
        lambda: Asset.objects.get(asset_id=asset_id).is_enabled is False,
        description='asset switched off with its last slot',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_off_chip_switches_asset_back_on(
    reset_assets: None, page: Page
) -> None:
    """An asset an API client switched off still holds its slot. The
    Off chip on that row switches it back on, without adding a second
    slot."""
    Asset.objects.create(**asset_disabled)
    page.goto(ASSETS_URL)
    slot = _slot_rows(page, asset_disabled['asset_id'])
    expect(slot).to_have_class(re.compile(r'\bis-off\b'))
    _disable_asset_poll(page)

    slot.locator('.chip-button').click()

    expect(slot).not_to_have_class(re.compile(r'\bis-off\b'))
    expect(slot.locator('.chip-button')).to_have_count(0)
    expect(slot).to_have_count(1)
    _wait_db(
        lambda: (
            Asset.objects.get(asset_id=asset_disabled['asset_id']).is_enabled
            is True
        ),
        description='asset is_enabled flipped to True',
    )
    assert (
        PlaylistItem.objects.filter(
            asset_id=asset_disabled['asset_id']
        ).count()
        == 1
    )


# ---------------------------------------------------------------------------
# 6. Drag and drop, keyboard reorder
# ---------------------------------------------------------------------------
#
# One pointer-event drag engine (board.ts) serves the three tables.
# What a drop does depends on what is carried and where it lands: a
# slot inside its list is reordered, a library row dropped on a list
# gains a slot there, a slot dropped on All assets is removed.


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drag_reorders_play_order(reset_assets: None, page: Page) -> None:
    """Dragging a slot inside Enabled must move both the visible row
    and the persisted order: the Default playlist's item positions,
    mirrored to ``Asset.play_order`` for the API versions that still
    speak it."""
    Asset.objects.create(**asset_active)
    Asset.objects.create(**asset_active_2)
    first, second = asset_active['asset_id'], asset_active_2['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [first, second])
    _disable_asset_poll(page)

    _begin_drag(page, _slot_rows(page, first).locator('[data-drag-handle]'))
    # The lower half of the last row: drop after it.
    _drag_over(page, _slot_rows(page, second), fraction=0.75)
    expect(page.locator('.playlist-drop-line')).to_be_visible()
    page.mouse.up()

    _expect_enabled_order(page, [second, first])
    _wait_db(
        lambda: _enabled_slots() == [second, first],
        description='slot order persisted',
    )
    a = Asset.objects.get(asset_id=first)
    b = Asset.objects.get(asset_id=second)
    assert b.play_order < a.play_order


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drag_library_row_into_enabled_adds_slot_at_drop_position(
    reset_assets: None, page: Page
) -> None:
    """Dragging an asset up out of All assets enables it, and it lands
    where it was dropped, not at the end."""
    Asset.objects.create(**asset_active)
    Asset.objects.create(**asset_active_2)
    unused = _create_unused(asset_disabled)
    first, second = asset_active['asset_id'], asset_active_2['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [first, second])
    _disable_asset_poll(page)

    _begin_drag(
        page,
        _library_row(page, unused.asset_id).locator('[data-drag-handle]'),
    )
    # The upper half of the second row: drop between the two.
    _drag_over(page, _slot_rows(page, second), fraction=0.25)
    # The pill under the pointer says what the drop will do.
    expect(page.locator('.playlist-drag-ghost')).to_have_text(
        f'+ {unused.name}'
    )
    expect(page.locator('.playlist-drop-line')).to_be_visible()
    page.mouse.up()

    _expect_enabled_order(page, [first, unused.asset_id, second])
    _wait_db(
        lambda: _enabled_slots() == [first, unused.asset_id, second],
        description='slot added at the drop position',
    )
    assert Asset.objects.get(asset_id=unused.asset_id).is_enabled is True
    # It is still in the library, once, and no longer "Not playing".
    row = _library_row(page, unused.asset_id)
    expect(row).to_have_count(1)
    expect(row.locator('.schedule-chip--on')).to_contain_text('Enabled')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drag_slot_onto_all_assets_removes_it_and_keeps_asset(
    reset_assets: None, page: Page
) -> None:
    """Dragging a slot down onto All assets takes it out of Enabled.
    Only the slot goes: the asset and its file stay in the library."""
    Asset.objects.create(**asset_active)
    Asset.objects.create(**asset_active_2)
    first, second = asset_active['asset_id'], asset_active_2['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [first, second])
    _disable_asset_poll(page)

    _begin_drag(page, _slot_rows(page, first).locator('[data-drag-handle]'))
    _drag_over(page, _library_row(page, second))
    # The whole section lights up as "remove", and the pill says so.
    expect(page.locator('#library-section')).to_have_class(
        re.compile(r'\bis-drop-remove\b')
    )
    expect(page.locator('.playlist-drag-ghost')).to_have_text(
        f'Remove {asset_active["name"]}'
    )
    page.mouse.up()

    _expect_enabled_order(page, [second])
    row = _library_row(page, first)
    expect(row).to_be_visible()
    expect(row.locator('.schedule-chip--disabled')).to_have_text('Not playing')
    expect(page.locator(LIBRARY_ROWS)).to_have_count(2)
    _wait_db(
        lambda: _enabled_slots() == [second],
        description='slot removed',
    )
    kept = Asset.objects.get(asset_id=first)
    assert kept.is_enabled is False
    assert Asset.objects.get(asset_id=second).is_enabled is True


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_arrow_keys_reorder_enabled(reset_assets: None, page: Page) -> None:
    """The same reorder without a pointer (WCAG 2.1.1): with a row's
    grip focused, ArrowDown / ArrowUp move it one place. Focus follows
    the row through the swap, so the key can be pressed again, and the
    move is announced."""
    Asset.objects.create(**asset_active)
    Asset.objects.create(**asset_active_2)
    first, second = asset_active['asset_id'], asset_active_2['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [first, second])
    _disable_asset_poll(page)
    handle = _slot_rows(page, first).locator('[data-drag-handle]')

    handle.focus()
    page.keyboard.press('ArrowDown')
    _expect_enabled_order(page, [second, first])
    expect(page.locator('#reorder-status')).to_have_text(
        f'{asset_active["name"]} moved down, now 2 of 2'
    )
    expect(handle).to_be_focused()

    page.keyboard.press('ArrowUp')
    _expect_enabled_order(page, [first, second])
    _wait_db(
        lambda: _enabled_slots() == [first, second],
        description='keyboard order persisted',
    )


# ---------------------------------------------------------------------------
# 7. Bulk bar
# ---------------------------------------------------------------------------
#
# Every row has a tickbox. Ticked slots get Remove / Duplicate / Move /
# Copy; ticked library rows get Add to / Edit / Delete. Ticking one
# kind clears the other, so the bar never has to guess what a button
# applies to.


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_bulk_remove_takes_ticked_slots_out_of_enabled(
    reset_assets: None, page: Page
) -> None:
    """Tick two Enabled rows, press Remove: both slots go, the third
    stays, and all three assets are still in the library."""
    seeds = home_seed_assets()[:3]
    for spec in seeds:
        Asset.objects.create(**spec)
    ticked = [spec['asset_id'] for spec in seeds[:2]]
    kept = seeds[2]['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [*ticked, kept])
    _disable_asset_poll(page)

    for asset_id in ticked:
        _slot_rows(page, asset_id).locator('input.playlist-check').check()
    bar = page.locator('.bulk-bar')
    expect(bar).to_be_visible()
    expect(bar.locator('.bulk-bar__count')).to_contain_text('2 rows')
    bar.locator('button:has-text("Remove")').click()

    _expect_enabled_order(page, [kept])
    # The selection is spent, so the bar steps aside.
    expect(bar).to_be_hidden()
    expect(page.locator(LIBRARY_ROWS)).to_have_count(3)
    for asset_id in ticked:
        expect(
            _library_row(page, asset_id).locator('.schedule-chip--disabled')
        ).to_have_text('Not playing')
    _wait_db(
        lambda: _enabled_slots() == [kept],
        description='ticked slots removed',
    )
    assert Asset.objects.count() == 3
    assert not Asset.objects.filter(
        asset_id__in=ticked, is_enabled=True
    ).exists()
    assert Asset.objects.get(asset_id=kept).is_enabled is True


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_bulk_add_to_puts_ticked_library_row_in_enabled(
    reset_assets: None, page: Page
) -> None:
    """Tick a library row, press Add to: the asset gains a slot in the
    chosen list, which starts out as Enabled."""
    Asset.objects.create(**asset_active)
    unused = _create_unused(asset_disabled)
    first = asset_active['asset_id']
    page.goto(ASSETS_URL)
    _expect_enabled_order(page, [first])
    _disable_asset_poll(page)
    bar = page.locator('.bulk-bar')

    # Ticking one kind clears the other: a slot first, then an asset.
    slot_check = _slot_rows(page, first).locator('input.playlist-check')
    slot_check.check()
    expect(bar.locator('.bulk-bar__count')).to_contain_text('1 row')
    _library_row(page, unused.asset_id).locator('input.playlist-check').check()
    expect(slot_check).not_to_be_checked()
    expect(bar.locator('.bulk-bar__count')).to_contain_text('1 asset')

    target = page.locator('#bulk-add-target')
    expect(target).to_be_visible()
    expect(target).to_have_value(get_default_playlist().playlist_id)
    expect(target.locator('option:checked')).to_have_text('Enabled')
    bar.locator('button:has-text("Add to")').click()

    _expect_enabled_order(page, [first, unused.asset_id])
    expect(bar).to_be_hidden()
    _wait_db(
        lambda: Asset.objects.get(asset_id=unused.asset_id).is_enabled is True,
        description='added asset switched on',
    )
    assert _enabled_slots() == [first, unused.asset_id]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_bulk_delete_removes_ticked_assets(
    reset_assets: None, page: Page
) -> None:
    """Tick library rows, press Delete, confirm: the assets go for
    good, out of Enabled as well, and an unticked one is untouched."""
    Asset.objects.create(**asset_active)
    Asset.objects.create(**asset_active_2)
    unused = _create_unused(asset_disabled)
    doomed = [asset_active['asset_id'], unused.asset_id]
    kept = asset_active_2['asset_id']
    page.goto(ASSETS_URL)
    expect(page.locator(LIBRARY_ROWS)).to_have_count(3)
    _disable_asset_poll(page)

    for asset_id in doomed:
        _library_row(page, asset_id).locator('input.playlist-check').check()
    bar = page.locator('.bulk-bar')
    expect(bar.locator('.bulk-bar__count')).to_contain_text('2 assets')
    bar.locator('button:has-text("Delete")').click()
    dialog = page.get_by_role('dialog', name='Delete selected assets?')
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text('2 assets')
    page.locator('.confirm-bulk-delete').click()

    expect(page.locator(LIBRARY_ROWS)).to_have_count(1)
    expect(_library_row(page, kept)).to_be_visible()
    _expect_enabled_order(page, [kept])
    expect(dialog).to_be_hidden()
    expect(bar).to_be_hidden()
    _wait_db(
        lambda: (
            list(Asset.objects.values_list('asset_id', flat=True)) == [kept]
        ),
        description='ticked assets deleted',
    )


# ---------------------------------------------------------------------------
# 8. Playlists
# ---------------------------------------------------------------------------
#
# A playlist is a reusable group, edited in its card under Playlists.
# It plays when it is in Enabled, where it is one row: a reference to
# the card, not a second copy of its content.


def _open_card(card: Locator) -> None:
    """Expand a playlist card if it is closed. ``aria-expanded`` is
    bound by Alpine, so wait for it to exist before reading it: right
    after a swap it is not there yet."""
    title = card.locator('.playlist-card__title').first
    expect(title).to_have_attribute('aria-expanded', re.compile('true|false'))
    if title.get_attribute('aria-expanded') == 'false':
        title.click()
    expect(title).to_have_attribute('aria-expanded', 'true')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_playlist_create_switch_on_and_take_out(
    reset_assets: None, page: Page
) -> None:
    """Create a playlist: it starts out of Enabled. Its switch puts
    it in, as one ``.playlist-ref`` row. The ``x`` on that row takes
    it back out and keeps the playlist under Playlists."""
    page.goto(ASSETS_URL)
    expect(page.locator(PLAYLIST_CARDS)).to_have_count(0)
    _disable_asset_poll(page)

    form = page.locator('#playlist-create-form')
    form.locator('input[name="name"]').fill('Lobby loop')
    form.locator('button[type="submit"]').click()

    cards = page.locator(PLAYLIST_CARDS)
    expect(cards).to_have_count(1)
    playlist = Playlist.objects.get(name='Lobby loop')
    assert playlist.is_enabled is False
    card = page.locator(f'#playlist-{playlist.playlist_id}')
    expect(card.locator('.playlist-card__title h3')).to_have_text('Lobby loop')
    expect(card.locator('.schedule-chip--disabled')).to_have_text(
        'Not playing'
    )
    refs = page.locator(f'{ENABLED_ROWS}.playlist-ref')
    expect(refs).to_have_count(0)
    # The name box is ready for the next one.
    expect(form.locator('input[name="name"]')).to_have_value('')

    card.locator('.activity-toggle input').click()

    expect(refs).to_have_count(1)
    expect(refs).to_have_attribute('data-playlist', playlist.playlist_id)
    expect(refs.locator('.playlist-ref__link')).to_have_text('Lobby loop')
    expect(card.locator('.schedule-chip--on')).to_contain_text('In Enabled')
    expect(card.locator('.activity-toggle input')).to_be_checked()
    _wait_db(
        lambda: Playlist.objects.get(pk=playlist.pk).is_enabled is True,
        description='playlist switched on',
    )

    refs.locator('.row-x').click()

    expect(refs).to_have_count(0)
    expect(cards).to_have_count(1)
    expect(card.locator('.schedule-chip--disabled')).to_have_text(
        'Not playing'
    )
    expect(card.locator('.activity-toggle input')).not_to_be_checked()
    _wait_db(
        lambda: Playlist.objects.get(pk=playlist.pk).is_enabled is False,
        description='playlist taken out of Enabled',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_drag_asset_into_playlist_and_x_takes_it_out(
    reset_assets: None, page: Page
) -> None:
    """A library row dropped on a playlist's header gains a slot in
    that playlist (not in Enabled). The ``x`` on that slot removes it
    from the playlist and nothing else: the asset stays in the
    library."""
    playlist = Playlist.objects.create(name='Lobby loop', is_enabled=False)
    append_playlist_to_default(playlist)
    unused = _create_unused(asset_disabled)
    page.goto(ASSETS_URL)
    card = page.locator(f'#playlist-{playlist.playlist_id}')
    expect(card).to_be_visible()
    _disable_asset_poll(page)

    _begin_drag(
        page,
        _library_row(page, unused.asset_id).locator('[data-drag-handle]'),
    )
    head = card.locator('.playlist-head')
    _drag_over(page, head)
    expect(head).to_have_class(re.compile(r'\bis-drop-into\b'))
    page.mouse.up()

    _wait_db(
        lambda: (
            PlaylistItem.objects.filter(
                playlist=playlist, asset_id=unused.asset_id
            ).count()
            == 1
        ),
        description='slot added to the playlist',
    )
    row = _library_row(page, unused.asset_id)
    # Grey, not green: the playlist is not in Enabled, so the asset is
    # kept in it but is not on screen.
    expect(row.locator('.schedule-chip--disabled')).to_contain_text(
        'Lobby loop'
    )
    expect(row.locator('.schedule-chip--on')).to_have_count(0)
    expect(_slot_rows(page, unused.asset_id)).to_have_count(0)
    _open_card(card)
    slot = card.locator(f'li.slot-row[data-asset-id="{unused.asset_id}"]')
    expect(slot).to_be_visible()

    slot.locator('.row-x').click()

    expect(slot).to_have_count(0)
    expect(row).to_be_visible()
    expect(row.locator('.schedule-chip--disabled')).to_have_text('Not playing')
    _wait_db(
        lambda: (
            not PlaylistItem.objects.filter(asset_id=unused.asset_id).exists()
        ),
        description='slot removed from the playlist',
    )
    assert Asset.objects.filter(asset_id=unused.asset_id).exists()
    assert Playlist.objects.filter(pk=playlist.pk).exists()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_playlists_nest_one_level_deep(reset_assets: None, page: Page) -> None:
    """A playlist can hold sub-playlists; a sub-playlist holds assets
    only, and a playlist that holds one cannot go inside another. The
    drag shows no drop place there and says why beside the pointer;
    letting go changes nothing."""
    outer = Playlist.objects.create(name='Lobby loop')
    append_playlist_to_default(outer)
    inner = Playlist.objects.create(name='Menus')
    PlaylistItem.objects.create(playlist=outer, child_playlist=inner)
    other = Playlist.objects.create(name='Specials')
    append_playlist_to_default(other)
    page.goto(ASSETS_URL)
    outer_card = page.locator(f'#playlist-{outer.playlist_id}')
    other_card = page.locator(f'#playlist-{other.playlist_id}')
    expect(outer_card).to_be_visible()
    _disable_asset_poll(page)
    _open_card(outer_card)
    ghost = page.locator('.playlist-drag-ghost')
    inner_head = outer_card.locator(
        f'.playlist-group[data-playlist-id="{inner.playlist_id}"] '
        '> .playlist-head'
    )

    # Into the sub-playlist: nothing but assets.
    _begin_drag(
        page, other_card.locator('.playlist-head [data-drag-handle]').first
    )
    _drag_over(page, inner_head)
    expect(ghost).to_have_text('A sub-playlist holds assets only')
    expect(inner_head).not_to_have_class(re.compile(r'\bis-drop-into\b'))
    page.mouse.up()
    expect(ghost).to_have_count(0)

    # A playlist that holds one, into another playlist.
    other_head = other_card.locator('.playlist-head').first
    _begin_drag(
        page, outer_card.locator('.playlist-head [data-drag-handle]').first
    )
    _drag_over(page, other_head)
    expect(ghost).to_have_text(
        'It holds a playlist, so it cannot go inside one'
    )
    page.mouse.up()
    expect(ghost).to_have_count(0)

    # Nothing moved.
    expect(other_card).to_be_visible()
    expect(outer_card).to_be_visible()
    assert Playlist.objects.get(pk=other.pk).parent_item.playlist.is_default
    assert Playlist.objects.get(pk=outer.pk).parent_item.playlist.is_default
    assert not inner.items.exists()

    # One level is allowed: the flat playlist goes into the other one.
    _begin_drag(
        page, other_card.locator('.playlist-head [data-drag-handle]').first
    )
    _drag_over(page, outer_card.locator('.playlist-head').first)
    expect(ghost).to_have_text('Specials')
    page.mouse.up()
    _wait_db(
        lambda: (
            Playlist.objects.get(pk=other.pk).parent_item.playlist_id
            == outer.playlist_id
        ),
        description='flat playlist nested one level deep',
    )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_a_closed_playlist_opens_when_something_lands_in_it(
    reset_assets: None, page: Page
) -> None:
    """A row dropped on a closed playlist would vanish into it. The
    playlist opens instead, so the operator sees where the row went."""
    playlist = Playlist.objects.create(name='Lobby loop', is_enabled=False)
    append_playlist_to_default(playlist)
    unused = _create_unused(asset_disabled)
    page.goto(ASSETS_URL)
    card = page.locator(f'#playlist-{playlist.playlist_id}')
    title = card.locator('.playlist-card__title').first
    expect(title).to_have_attribute('aria-expanded', 'false')
    _disable_asset_poll(page)

    _begin_drag(
        page,
        _library_row(page, unused.asset_id).locator('[data-drag-handle]'),
    )
    # Let go straight away: resting on the header would open the card
    # by itself, and that is not what this test is about.
    _drag_over(page, card.locator('.playlist-head').first)
    page.mouse.up()

    expect(title).to_have_attribute('aria-expanded', 'true')
    expect(
        card.locator(f'li.slot-row[data-asset-id="{unused.asset_id}"]')
    ).to_be_visible()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_shuffle_is_switched_per_list(reset_assets: None, page: Page) -> None:
    """Enabled and every playlist have a shuffle button of their own.
    A button lights up on the click, before the server has answered,
    and switching one list leaves the others as they were."""
    playlist = Playlist.objects.create(name='Lobby loop', is_enabled=True)
    append_playlist_to_default(playlist)
    page.goto(ASSETS_URL)
    _disable_asset_poll(page)
    enabled = page.locator('#enabled-section .board-head .shuffle-toggle')
    mine = page.locator(
        f'#playlist-{playlist.playlist_id} .playlist-head .shuffle-toggle'
    ).first
    expect(enabled).to_have_attribute('aria-pressed', 'false')
    expect(mine).to_have_attribute('aria-pressed', 'false')

    # Hold the request back: the button must not wait for the answer.
    held: list[Route] = []
    page.route('**/toggle-shuffle/', lambda route: held.append(route))
    mine.click()
    expect(mine).to_have_attribute('aria-pressed', 'true')
    assert not Playlist.objects.get(pk=playlist.pk).shuffle
    held[0].continue_()
    page.unroute('**/toggle-shuffle/')
    _wait_db(
        lambda: Playlist.objects.get(pk=playlist.pk).shuffle,
        description='playlist shuffled',
    )
    expect(mine).to_have_attribute('aria-pressed', 'true')
    expect(enabled).to_have_attribute('aria-pressed', 'false')
    expect(
        page.locator(
            f'#enabled-section li[data-playlist="{playlist.playlist_id}"]'
        )
    ).to_contain_text('Shuffled')

    # Enabled's switch is the device setting; put it back afterwards,
    # because the settings file outlives this test.
    hint = page.locator('#enabled-section .board-head__hint')
    try:
        enabled.click()
        expect(hint).to_contain_text('in a random order')
        expect(enabled).to_have_attribute('aria-pressed', 'true')
        expect(mine).to_have_attribute('aria-pressed', 'true')
    finally:
        page.reload()
        if enabled.get_attribute('aria-pressed') == 'true':
            enabled.click()
    expect(hint).to_contain_text('top to bottom')
    expect(enabled).to_have_attribute('aria-pressed', 'false')
    expect(mine).to_have_attribute('aria-pressed', 'true')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_old_playlists_address_lands_on_assets(
    reset_assets: None, page: Page
) -> None:
    """The Playlists page is gone; its address is kept for bookmarks
    and lands on the Playlists table of the Assets tab."""
    page.goto(f'{BASE_URL}/playlists/')
    expect(page).to_have_url(f'{ASSETS_URL}#playlists')
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    expect(page.locator('#playlists')).to_be_in_viewport()


# ---------------------------------------------------------------------------
# 9. Playing tab
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_playing_page_shows_the_sequence_read_only(
    reset_assets: None, page: Page
) -> None:
    """The Playing tab lists Enabled as plain rows: no grips, no
    tickboxes, no editors, no ``x``. A playlist is one row whose
    chevron shows what is inside it, and it stays open across the
    tab's own refresh."""
    Asset.objects.create(**asset_active)
    nested = Asset.objects.create(**asset_active_2)
    playlist = Playlist.objects.create(name='Lobby loop', is_enabled=True)
    append_playlist_to_default(playlist)
    # Move the second asset's slot out of Enabled and into the playlist.
    PlaylistItem.objects.filter(asset=nested).update(
        playlist=playlist, position=0
    )

    page.goto(PLAYING_URL)
    playing = page.locator('#playing')
    rows = playing.locator(
        'ol.playing-list:not(.playing-list--nested) > li.playing-row'
    )
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text(asset_active['name'])
    expect(rows.nth(1)).to_have_class(re.compile(r'\bplaying-row--playlist\b'))
    expect(rows.nth(1).locator('.playing-row__title').first).to_have_text(
        'Lobby loop'
    )
    expect(rows.nth(1)).to_contain_text('Playlist · 1 item')

    for editing in (
        '[data-drag-handle]',
        '.inline-edit',
        'input[type="checkbox"]',
        'input[type="text"]',
        'input[type="number"]',
        '.row-x',
        '.row-add',
    ):
        expect(playing.locator(editing)).to_have_count(0)

    toggle = rows.nth(1).locator('.playing-row__line--toggle')
    children = rows.nth(1).locator('ol.playing-list--nested > li.playing-row')
    expect(children).to_have_count(1)
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(children).to_be_hidden()

    toggle.click()
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    expect(children).to_be_visible()
    expect(children).to_contain_text(asset_active_2['name'])

    # The tab redraws itself every 5 s. Force one redraw now and wait
    # until the marked (old) markup is gone: the row must still be
    # open in the new one.
    toggle.evaluate("el => el.setAttribute('data-before-swap', '1')")
    page.evaluate("() => window.htmx.trigger(document.body, 'refresh-assets')")
    expect(playing.locator('[data-before-swap]')).to_have_count(0)
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    expect(children).to_be_visible()


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ('title', 'expected_command'),
    [
        ('Play the next item', 'next'),
        ('Play the previous item', 'previous'),
    ],
    ids=['next', 'previous'],
)
def test_skip_buttons_publish_correct_command(
    reset_assets: None,
    page: Page,
    title: str,
    expected_command: str,
) -> None:
    """Regression for #2821: clicking Next / Previous on the Playing
    tab must publish the bare ``next`` / ``previous`` token on the
    ``anthias.viewer`` Redis channel — that's what the viewer's
    command dispatch table (src/anthias_viewer/__init__.py — ``commands``)
    keys on. A previous revision sent ``asset_<command>`` instead,
    which fell through to the ``unknown`` handler so the buttons
    silently no-op'd in production despite returning a clean 302."""
    import redis as _redis

    Asset.objects.create(**asset_active)

    # Subscribe to the viewer channel BEFORE clicking. Using a
    # directly-constructed client (not connect_to_redis) bypasses the
    # autouse fake in conftest.py — uvicorn is a separate process and
    # publishes against the real broker either way.
    # ``pubsub`` typed as Any because redis-py's stubs don't expose
    # get_message / unsubscribe on the PubSub class (matches the
    # workaround in src/anthias_viewer/messaging.py).
    client: Any = _redis.Redis(
        host='redis', port=6379, db=0, decode_responses=True
    )
    sub: Any = client.pubsub()
    try:
        sub.subscribe('anthias.viewer')
        # Wait for the SUBSCRIBE ack frame before clicking — otherwise
        # uvicorn can publish faster than the broker registers the
        # subscription, and the test races. ``get_message`` returning
        # ``None`` just means no frame arrived in this poll window;
        # keep polling until the deadline rather than breaking out
        # early.
        subscribed = False
        deadline = monotonic() + 5.0
        while monotonic() < deadline:
            msg = sub.get_message(timeout=0.2)
            if msg is None:
                continue
            if msg.get('type') == 'subscribe':
                subscribed = True
                break
        assert subscribed, 'redis SUBSCRIBE ack never arrived'

        page.goto(PLAYING_URL)
        expect(
            page.get_by_role('heading', name='Playing', exact=True)
        ).to_be_visible()

        btn = page.locator(f'#playing button[title="{title}"]')
        expect(btn).to_be_visible()
        btn.click()
        # The press swaps the tab's body in place; the page stays.
        expect(
            page.get_by_role('heading', name='Playing', exact=True)
        ).to_be_visible()
        expect(page.locator('#playing')).to_be_visible()

        seen: list[str] = []
        published: str | None = None
        deadline = monotonic() + 5.0
        while monotonic() < deadline:
            msg = sub.get_message(timeout=0.5)
            if msg is None:
                continue
            if msg.get('type') != 'message':
                continue
            data = msg.get('data')
            if not (isinstance(data, str) and data.startswith('viewer ')):
                continue
            command = data[len('viewer ') :]
            seen.append(command)
            # The now-playing card polls over the same channel
            # (``viewer playback_state&<correlation-id>``, formerly
            # ``current_asset_id&…``) whenever the Playing tab renders,
            # so its frames can interleave with the button's publish —
            # skip them instead of asserting on the first frame that
            # happens to arrive.
            if command.startswith(('current_asset_id', 'playback_state')):
                continue
            published = command
            break
        assert published == expected_command, (
            f'expected viewer publish {expected_command!r}, '
            f'got {published!r} (saw {seen!r})'
        )
    finally:
        with contextlib.suppress(Exception):
            sub.unsubscribe()
            sub.close()


# ---------------------------------------------------------------------------
# 10. Other pages
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_settings_page_renders(
    reset_assets: None,
    page: Page,
    marketing_screenshot: MarketingShotFn,
) -> None:
    """Settings must render top-to-bottom on the marketing viewport
    without any 5xx body — also the source of the ``settings@Nx.png``
    capture."""
    page.goto(SETTINGS_URL)
    expect(
        page.get_by_role('heading', name='Settings', exact=True)
    ).to_be_visible()
    body = page.content()
    assert 'Internal Server Error' not in body
    assert 'Gateway Time-out' not in body

    marketing_screenshot('settings')


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_settings_form_persists_default_duration(
    reset_assets: None, page: Page
) -> None:
    """End-to-end: change a setting, save, reload, see the new value
    in the input. Catches form-handler regressions where save returns
    200 but the value never lands in anthias.conf.

    The reset goes through the BROWSER (not via ``settings.save()`` in
    this process) because the running uvicorn keeps its own copy of
    the AnthiasSettings singleton — a host-side write touches only the
    conf file, not the in-memory cache the request handlers read."""
    original = settings['default_duration']
    new_value = original + 7

    def _post_default_duration(value: int) -> None:
        page.goto(SETTINGS_URL)
        expect(
            page.get_by_role('heading', name='Settings', exact=True)
        ).to_be_visible()
        page.locator('#default_duration').fill(str(value))
        page.locator(
            'form[action*="settings/save"] button[type="submit"]'
        ).click()
        # The save handler redirects back to /settings; the next render
        # has the new value in the input.
        expect(page.locator('#default_duration')).to_have_value(str(value))

    try:
        _post_default_duration(new_value)
    finally:
        _post_default_duration(original)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_navbar_links_navigate(reset_assets: None, page: Page) -> None:
    """The top-nav tabs must reach their pages (Integrations is
    balena-gated and absent in the test container)."""
    page.goto(PLAYING_URL)
    # Scoped to the navbar: the Playing tab's own text links to Assets
    # too. Not exact=True: the tabler icon's ::before glyph joins the
    # link's accessible name.
    nav = page.locator('nav.app-nav')
    nav.get_by_role('link', name='Settings').click()
    expect(
        page.get_by_role('heading', name='Settings', exact=True)
    ).to_be_visible()
    nav.get_by_role('link', name='System info').click()
    expect(page.get_by_role('heading', name='System Info')).to_be_visible()
    nav.get_by_role('link', name='Assets').click()
    expect(
        page.get_by_role('heading', name='Assets', exact=True)
    ).to_be_visible()
    expect(page).to_have_url(ASSETS_URL)
    expect(nav.get_by_role('link', name='Assets')).to_have_attribute(
        'aria-current', 'page'
    )
    nav.get_by_role('link', name='Playing').click()
    expect(
        page.get_by_role('heading', name='Playing', exact=True)
    ).to_be_visible()
    expect(page).to_have_url(PLAYING_URL)
    expect(nav.get_by_role('link', name='Playing')).to_have_attribute(
        'aria-current', 'page'
    )


def _save_settings_form(page: Page) -> None:
    page.locator('form[action*="settings/save"] button[type="submit"]').click()
    # The save handler redirects back to /settings.
    expect(
        page.get_by_role('heading', name='Settings', exact=True)
    ).to_be_visible()


def _set_clock_toggle(page: Page, use_24h: bool) -> None:
    """Flip the 'Use 24-hour clock' switch through the browser and
    save. Goes through uvicorn (not settings.save() in this process)
    because the server keeps its own AnthiasSettings singleton."""
    page.goto(SETTINGS_URL)
    box = page.locator('#use_24_hour_clock')
    if box.is_checked() != use_24h:
        page.locator('label[for="use_24_hour_clock"]').click()
    if use_24h:
        expect(box).to_be_checked()
    else:
        expect(box).not_to_be_checked()
    _save_settings_form(page)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_24_hour_clock_play_window_end_to_end(
    reset_assets: None, page: Page
) -> None:
    """Counterpart to the 12-hour regression: with the 24-hour clock
    enabled in Settings, the play-window pickers run without an AM/PM
    toggle, post H:i values, and persist. Restores the 12-hour
    default afterwards so sibling tests keep their precondition."""
    from datetime import time as time_of_day

    Asset.objects.create(**asset_active)
    try:
        _set_clock_toggle(page, use_24h=True)

        page.goto(ASSETS_URL)
        _open_edit_modal(page, asset_active['asset_id'])
        _open_advanced_section(page)

        page.locator('#edit-play-from').click()
        picker = page.locator('.flatpickr-calendar.open')
        expect(picker).to_be_visible()
        # 24-hour mode renders no AM/PM toggle.
        expect(picker.locator('.flatpickr-am-pm')).to_have_count(0)
        picker.locator('input.flatpickr-hour').click()
        page.keyboard.type('14', delay=50)
        picker.locator('input.flatpickr-minute').click()
        page.keyboard.type('30', delay=50)
        page.keyboard.press('Tab')
        page.get_by_role('heading', name='Edit asset').click()
        expect(page.locator('#edit-play-from')).to_have_value('14:30')

        _set_flatpickr_time(page, 'edit-play-to', 23, 45, None)
        expect(page.locator('#edit-play-to')).to_have_value('23:45')

        status = _submit_edit_form(page, asset_active['asset_id'])
        assert status < 500

        def _persisted() -> bool:
            a = Asset.objects.get(asset_id=asset_active['asset_id'])
            return a.play_time_from == time_of_day(14, 30) and (
                a.play_time_to == time_of_day(23, 45)
            )

        _wait_db(_persisted, description='24-hour play window persisted')
    finally:
        _set_clock_toggle(page, use_24h=False)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_settings_player_name_round_trip(
    reset_assets: None, page: Page
) -> None:
    """Player name is the simplest free-text setting — save, reload,
    value sticks, then restore."""
    page.goto(SETTINGS_URL)
    original = page.locator('#player_name').input_value()

    def _set_name(value: str) -> None:
        page.goto(SETTINGS_URL)
        page.locator('#player_name').fill(value)
        _save_settings_form(page)
        expect(page.locator('#player_name')).to_have_value(value)

    try:
        _set_name('Initech Lobby Screen')
    finally:
        _set_name(original)


# Inlined into the system-info marketing capture below. Lives at
# module scope so the script stays diffable and the indentation
# doesn't drift with the test body. Mutating the DOM (vs. patching
# Django context) is the only practical mock here — uvicorn runs in a
# separate process from pytest, so monkeypatching ``page_context``
# from a fixture wouldn't reach the rendering process.
_SYSTEM_INFO_MARKETING_MOCK_JS = """
() => {
  const labelToValue = (label) => {
    for (const card of document.querySelectorAll('.stat-card')) {
      const l = card.querySelector('.stat-card__label');
      if (l && l.textContent.trim() === label) {
        return card.querySelector('.stat-card__value');
      }
    }
    return null;
  };

  // Load average — three rows + trend card.
  const loads = [
    { value: '0.42', pct: 14 },
    { value: '0.51', pct: 17 },
    { value: '0.48', pct: 16 },
  ];
  document.querySelectorAll('.loadavg-row').forEach((row, i) => {
    if (!loads[i]) return;
    row.classList.remove('loadavg-row--warn', 'loadavg-row--high');
    const fill = row.querySelector('.loadavg-row__fill');
    if (fill) fill.style.width = loads[i].pct + '%';
    const v = row.querySelector('.loadavg-row__value');
    if (v) v.textContent = loads[i].value;
  });
  const trend = document.querySelector('.loadavg-trend');
  if (trend) {
    trend.classList.remove('loadavg-trend--up', 'loadavg-trend--down');
    trend.classList.add('loadavg-trend--stable');
    const primary = trend.querySelector('.loadavg-trend__primary');
    if (primary) primary.textContent = 'Steady';
    const secondary = trend.querySelector('.loadavg-trend__secondary');
    if (secondary) secondary.textContent = '4 CPUs · saturation at 4.0';
    const icon = trend.querySelector('i');
    if (icon) icon.className = 'ti ti-minus-circle';
  }

  const uptime = labelToValue('Uptime');
  if (uptime) uptime.textContent = '14 days, 6 hours';

  // Memory — Pi 5 8GB realistic numbers.
  const memPie = document.querySelector('.resource-pie--memory');
  if (memPie) {
    memPie.style.setProperty('--slice-1', '40');
    memPie.style.setProperty('--slice-2', '22');
    const tot = memPie.querySelector('.resource-pie__total');
    if (tot) tot.textContent = '8,192';
    const unit = memPie.querySelector('.resource-pie__unit');
    if (unit) unit.textContent = 'MiB total';
    const card = memPie.closest('.stat-card');
    const rows = card ? card.querySelectorAll('.resource-legend__value') : [];
    const memLegend = [
      '3,277 MiB · 40%',
      '1,802 MiB · 22%',
      '3,113 MiB · 38%',
      '4,915 MiB',
    ];
    rows.forEach((row, i) => {
      if (memLegend[i] !== undefined) row.textContent = memLegend[i];
    });
  }

  // Disk — 64 GB card, ~28% used.
  const diskPie = document.querySelector('.resource-pie--disk');
  if (diskPie) {
    diskPie.style.setProperty('--slice-1', '28');
    diskPie.style.setProperty('--slice-2', '0');
    const tot = diskPie.querySelector('.resource-pie__total');
    if (tot) tot.textContent = '57.3 GB';
    const unit = diskPie.querySelector('.resource-pie__unit');
    if (unit) unit.textContent = 'total';
    const card = diskPie.closest('.stat-card');
    const rows = card ? card.querySelectorAll('.resource-legend__value') : [];
    const diskLegend = ['16.0 GB · 28%', '41.3 GB · 72%'];
    rows.forEach((row, i) => {
      if (diskLegend[i] !== undefined) row.textContent = diskLegend[i];
    });
  }

  const device = labelToValue('Device model');
  if (device) device.textContent = 'Raspberry Pi 5 Model B (8 GB RAM)';

  // Resolution + its source meta line.
  const reso = labelToValue('Resolution');
  if (reso) {
    reso.textContent = '1920×1080';
    const meta = reso.parentElement
      ? reso.parentElement.querySelector('.stat-card__meta')
      : null;
    if (meta) meta.innerHTML = '<i class=\"ti ti-broadcast mr-1\"></i>Reported by viewer';
  }

  const cec = labelToValue('Display Power (CEC)');
  if (cec) cec.textContent = 'On';

  const versionHead = document.querySelector('.version-line__head');
  if (versionHead) {
    while (versionHead.firstChild) versionHead.removeChild(versionHead.firstChild);
    versionHead.textContent = 'v0.20.1';
  }
  const versionMeta = document.querySelector('.version-line__meta');
  if (versionMeta) versionMeta.textContent = 'commit a1b2c3d · 2 weeks ago';
  // Don't show the "Update available" pill in marketing — implies stale.
  const updatePill = document.querySelector('.update-pill');
  if (updatePill) updatePill.remove();

  const mac = labelToValue('MAC address');
  if (mac) mac.textContent = 'DC:A6:32:9F:42:1B';
}
"""


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_system_info_page_renders(
    reset_assets: None,
    page: Page,
    marketing_screenshot: MarketingShotFn,
) -> None:
    """Smoke-test that System Info renders (heading visible, no 5xx)
    against the values the page actually produced — also the source of
    the ``system-info@Nx.png`` marketing capture. Under
    ``MARKETING_SCREENSHOTS=1`` the rendered DOM is overwritten in
    place after those assertions with curated Pi-5-shaped values so
    the slider tile is presentable; the mock never runs before the
    assertions, so this stays a real smoke test in CI."""
    page.goto(SYSTEM_INFO_URL)
    expect(page.get_by_role('heading', name='System Info')).to_be_visible()
    assert 'Internal Server Error' not in page.content()

    if os.environ.get('MARKETING_SCREENSHOTS') == '1':
        page.evaluate(_SYSTEM_INFO_MARKETING_MOCK_JS)
    marketing_screenshot('system-info')


# ---------------------------------------------------------------------------
# 11. Display power (experimental, HDMI-CEC) — issue #2575
# ---------------------------------------------------------------------------
#
# The section is gated on cec_available(), which enumerates /dev/cec*
# and probes each with CEC_ADAP_G_CAPS. No adapter exists in the test
# container by default, so the section is hidden on every other settings
# test. The visible-state tests require real CEC hardware and skip
# without it — see the cec_stub_device fixture for why it can no longer
# be faked.

# Screenshot capture is OFF by default. The original PR (#2886) used
# screenshots for a one-time UX review; running them on every CI cycle
# is pure overhead because the `Upload integration test artifacts` step
# in .github/workflows/test-runner.yml is gated on `if: failure()` —
# the PNGs on a green run get written and immediately discarded. Set
# `PYTEST_CAPTURE_SCREENSHOTS=1` when you want them locally (UX work,
# design tweaks). Relative path mirrors the `--output test-artifacts`
# convention pytest-playwright already uses in pyproject.toml.
_SCREENSHOT_DIR = 'test-artifacts/cec'
# Explicit truthy parse so `PYTEST_CAPTURE_SCREENSHOTS=0` keeps the
# gate OFF — bool(os.environ.get(...)) would flip on for any non-empty
# string, including '0'/'false'.
_CAPTURE_SCREENSHOTS = os.environ.get(
    'PYTEST_CAPTURE_SCREENSHOTS', ''
).lower() in {'1', 'true', 'yes', 'on'}


def _maybe_screenshot(page: Page, filename: str, **kwargs: Any) -> None:
    """No-op unless PYTEST_CAPTURE_SCREENSHOTS is set in the env."""
    if not _CAPTURE_SCREENSHOTS:
        return
    os.makedirs(_SCREENSHOT_DIR, exist_ok=True)
    page.screenshot(path=f'{_SCREENSHOT_DIR}/{filename}', **kwargs)


@pytest.fixture
def cec_stub_device() -> Any:
    """Require a real CEC adapter, skipping when there is none.

    This used to fake availability by creating a plain file at
    `/dev/vchiq`, because the old gate was a bare `os.path.exists`. That
    is no longer possible, and deliberately so: `cec_available()` now
    enumerates `/dev/cec*` and issues `CEC_ADAP_G_CAPS` against each, so
    a regular file fails the ioctl (ENOTTY) and is correctly rejected.
    The gate answers "is there CEC hardware", which a touch-file cannot
    honestly satisfy.

    These are Playwright tests against a separate server process, so
    in-process mocking cannot reach it either. The rendering logic is
    covered without hardware by the unit tests in
    `test_template_views.py`, which mock `diagnostics.cec_available`
    directly; this fixture keeps the browser-level checks meaningful by
    running them only where a real adapter exists.
    """
    from anthias_server.lib import cec

    if not cec.available():
        pytest.skip('no CEC adapter on this host')
    yield '/dev/cec0'


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_display_power_section_hidden_without_cec_adapter(
    reset_assets: None, page: Page
) -> None:
    """No CEC adapter in the container by default — the experimental
    section must NOT render. Guards against accidentally surfacing CEC
    controls on x86 / non-CEC hardware."""
    from anthias_server.lib import cec

    if cec.available():
        pytest.skip('CEC adapter present; cannot test the hidden case')
    page.goto(SETTINGS_URL)
    expect(
        page.get_by_role('heading', name='Settings', exact=True)
    ).to_be_visible()
    expect(page.get_by_role('heading', name='Display power')).to_have_count(0)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_display_power_section_visible_with_cec_adapter(
    reset_assets: None, page: Page, cec_stub_device: str
) -> None:
    """With a CEC device node present, both buttons render under an
    Experimental badge inside the System controls neighbourhood."""
    page.goto(SETTINGS_URL)
    expect(page.get_by_role('heading', name='Display power')).to_be_visible()
    expect(page.get_by_role('button', name='Turn display on')).to_be_visible()
    expect(page.get_by_role('button', name='Turn display off')).to_be_visible()
    # Experimental badge sits next to the heading.
    expect(page.locator('.settings-section__badge')).to_have_text(
        'Experimental'
    )

    # Screenshot 1: full settings page with the new section
    _maybe_screenshot(page, '01-settings-page-with-cec.png', full_page=True)

    # Screenshot 2: just the Display power card (tight crop)
    if _CAPTURE_SCREENSHOTS:
        section = page.locator('section', has_text='Display power').last
        section.scroll_into_view_if_needed()
        box = section.bounding_box()
        assert box, 'display-power section has no bounding box'
        _maybe_screenshot(
            page,
            '02-display-power-card.png',
            clip={
                'x': max(box['x'] - 8, 0),
                'y': max(box['y'] - 8, 0),
                'width': box['width'] + 16,
                'height': box['height'] + 16,
            },
        )


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_display_power_button_click_surfaces_error_toast(
    reset_assets: None, page: Page, cec_stub_device: str
) -> None:
    """Issue #2575's feedback-loop requirement: a failing CEC command
    must surface to the operator as a visible toast, not silently
    succeed or no-op. The container has no real CEC adapter, so the
    inner subprocess fails — exactly the path we want to exercise."""
    page.goto(SETTINGS_URL)
    expect(page.get_by_role('heading', name='Display power')).to_be_visible()

    page.get_by_role('button', name='Turn display on').click()

    # After the form post + redirect, the toast pipeline reads
    # django-messages and pushes an app-toast--error item. Match by
    # the CSS class the toast template sets per-kind.
    error_toast = page.locator('.app-toast--error').first
    expect(error_toast).to_be_visible()
    # The message should namespace the failure as a display action.
    expect(error_toast).to_contain_text('Display turn-on')

    # Screenshot 3: error toast in context
    _maybe_screenshot(page, '03-error-toast.png', full_page=False)
