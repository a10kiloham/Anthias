"""Persisted row thumbnails for the asset tables.

Every photo, video and stream asset gets a small JPEG written to
``<assetdir>/.thumbnails/<asset_id>.jpg`` so the Schedule and Playlists
tables can show what the content *is* instead of a type icon. Webpages
keep their icon — a browser engine is too heavy to run for a table row.

Generation happens in a celery task (one asset per task, serialized by
the worker's concurrency=1), stamped into ``metadata['thumb_at']`` on
success — the templates key the ``<img>`` and its cache-buster on that.
Streams get their frame re-grabbed every time the viewer starts playing
them (the internal ``/api/v2/assets/<id>/thumbnail`` refresh endpoint);
between sessions the last grabbed frame keeps standing in, per design.

The hidden ``.thumbnails`` directory lives inside the assets dir so it
is mounted wherever the assets are; the hourly ``cleanup`` task skips
directories, so the sweep there can't eat it.
"""

import io
import logging
import subprocess
from os import makedirs, path, remove, replace
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageOps

from anthias_server.settings import settings

logger = logging.getLogger(__name__)

THUMBNAIL_DIR_NAME = '.thumbnails'
THUMBNAIL_MAX_WIDTH = 480
JPEG_QUALITY = 80
# Connecting to a camera, waiting for its next keyframe and decoding it
# can legitimately take a while; a source that needs longer is treated
# as unavailable and the old thumbnail (if any) stays.
GRAB_TIMEOUT_S = 15

# Sources ffmpeg may be pointed at. Everything else (file paths outside
# the assets dir, exotic schemes from a hand-edited row) is refused.
_REMOTE_SCHEMES = frozenset(
    {'http', 'https', 'rtsp', 'rtmp', 'rtmps', 'srt', 'udp', 'mms', 'mmsh'}
)


def thumbnail_dir() -> str:
    return path.join(settings['assetdir'], THUMBNAIL_DIR_NAME)


def thumbnail_path(asset_id: str) -> str:
    return path.join(thumbnail_dir(), f'{asset_id}.jpg')


def has_thumbnail(asset_id: str) -> bool:
    return path.isfile(thumbnail_path(asset_id))


def _safe_source(uri: str) -> str | None:
    """The asset's content source, if it is safe to hand to a decoder.

    A local path must resolve inside the assets dir (same containment
    rule as the preview/download views); a URL must use a scheme from
    the known media set. Anything else returns None and the asset
    simply keeps its type icon.
    """
    scheme = urlparse(uri).scheme.lower()
    if scheme in _REMOTE_SCHEMES:
        return uri
    if scheme in ('', 'file'):
        candidate = uri.removeprefix('file://')
        real = path.realpath(candidate)
        asset_dir = path.realpath(settings['assetdir'])
        if real.startswith(asset_dir + path.sep) and path.isfile(real):
            return real
    return None


def grab_video_frame(
    src: str,
    *,
    max_width: int = THUMBNAIL_MAX_WIDTH,
    seek_s: int | None = None,
    timeout_s: int = GRAB_TIMEOUT_S,
) -> bytes | None:
    """One frame of ``src`` as JPEG bytes, or None if the grab failed.

    ``src`` must already be validated (``_safe_source`` here, or the
    view's own mimetype/URL gate) so the argument can't be an ffmpeg
    option or an arbitrary local file. With ``seek_s`` the grab starts
    that far in (local files: frame 0 is so often black); without it,
    the first *keyframe* is taken — joining a stream mid-GOP, earlier
    frames reference pictures that were never received and decode to a
    grey smear.
    """
    command = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin']
    if urlparse(src).scheme.lower() == 'rtsp':
        # TCP: a UDP session through a container bridge commonly loses
        # the packets that carry the keyframe.
        command += ['-rtsp_transport', 'tcp']
    if seek_s:
        command += ['-ss', str(seek_s)]
    else:
        command += ['-skip_frame', 'nokey']
    command += [
        '-i',
        src,
        '-an',
        '-frames:v',
        '1',
        '-vf',
        f"scale='min({max_width},iw)':-2",
        '-q:v',
        '5',
        '-f',
        'image2pipe',
        '-vcodec',
        'mjpeg',
        'pipe:1',
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout:
        return None
    return bytes(result.stdout)


def _downscale_image(local_path: str) -> bytes | None:
    try:
        with Image.open(local_path) as source:
            image = ImageOps.exif_transpose(source) or source
            image = image.convert('RGB')
            image.thumbnail(
                (THUMBNAIL_MAX_WIDTH, THUMBNAIL_MAX_WIDTH * 3),
                Image.Resampling.LANCZOS,
            )
            buffer = io.BytesIO()
            image.save(buffer, format='JPEG', quality=JPEG_QUALITY)
            return buffer.getvalue()
    except Exception:  # Pillow raises a small zoo; a thumb is best-effort
        logger.warning('thumbnail: could not downscale %s', local_path)
        return None


def generate(asset: Any) -> bool:
    """Write (or refresh) the thumbnail for ``asset``.

    Returns True when a fresh JPEG landed on disk. False means "no
    thumbnail possible right now" — webpage mimetype, unsafe source, or
    the grab failed — and is not an error: the row falls back to its
    type icon (or keeps the previous thumbnail file, which is never
    deleted here).
    """
    uri = asset.uri or ''
    if not uri or asset.mimetype == 'webpage':
        return False
    src = _safe_source(uri)
    if src is None:
        return False

    data: bytes | None = None
    if asset.mimetype == 'image' and path.isfile(src):
        data = _downscale_image(src)
    else:
        # Local/remote video, remote image, or a live stream — ffmpeg
        # decodes all of them. Videos seek a second in (frame 0 is so
        # often black) and fall back to the first keyframe for clips
        # shorter than that.
        seek = 1 if asset.mimetype == 'video' else None
        data = grab_video_frame(src, seek_s=seek)
        if data is None and seek:
            data = grab_video_frame(src, seek_s=None)
    if not data:
        return False

    makedirs(thumbnail_dir(), exist_ok=True)
    final = thumbnail_path(asset.asset_id)
    staging = final + '.tmp'
    try:
        with open(staging, 'wb') as handle:
            handle.write(data)
        replace(staging, final)
    except OSError:
        logger.warning('thumbnail: could not write %s', final)
        try:
            remove(staging)
        except OSError:
            pass
        return False
    return True
