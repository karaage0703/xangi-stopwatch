"""Load and pack the selected Agent's workspace pet for StopWatch."""

import io
import json
import struct
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

from PIL import Image

MAX_ATLAS_BYTES = 16 * 1024 * 1024
MAX_PET_BYTES = 384 * 1024
CELL = (192, 208)
ROWS = (0, 6, 8, 3)  # idle, recording, thinking, talking


def pack_frames(data):
    with Image.open(io.BytesIO(data)) as source:
        if source.format != "WEBP" or source.size != (1536, 1872):
            raise ValueError("invalid xangi-pets spritesheet")
        atlas = source.convert("RGBA")
    packed = bytearray()
    width, height = CELL
    for row in ROWS:
        frames = []
        for column in range(8):
            x, y = column * width, row * height
            tile = atlas.crop((x, y, x + width, y + height))
            mask = tile.getchannel("A").point(lambda alpha: 255 if alpha > 5 else 0)
            if mask.getbbox() is None:
                continue
            background = Image.new("RGB", CELL)
            background.paste(tile, mask=tile.getchannel("A"))
            frame = io.BytesIO()
            background.save(frame, "JPEG", quality=72, optimize=True)
            frames.append(frame.getvalue())
        if not frames:
            raise ValueError("missing xangi-pets animation row")
        packed.append(len(frames))
        for frame in frames:
            if len(frame) > 65535:
                raise ValueError("encoded workspace pet frame exceeds 65535 bytes")
            packed.extend(struct.pack("<H", len(frame)))
            packed.extend(frame)
    if len(packed) > MAX_PET_BYTES:
        raise ValueError("encoded workspace pet exceeds the device limit")
    return bytes(packed)


def workspace_pet_update(service, previous_url):
    """Return the new revision and payload, or the previous revision and no change."""
    path = "/api/agents/" + quote(service.agent_id or "xangi:default", safe="") + "/pet"
    try:
        with service.request(service.host_url + path, None, timeout=3) as response:
            metadata = json.loads(response.read(65537))
    except HTTPError as exc:
        exc.close()
        if exc.code != 404:
            raise
        return None, None
    if not isinstance(metadata, dict):
        raise ValueError("invalid workspace pet metadata")
    if metadata.get("enabled") is False or metadata.get("status") in (
        "hidden",
        "missing",
        "invalid",
    ):
        return None, None
    url = metadata.get("imageUrl")
    if metadata.get("status") != "ready" or not isinstance(url, str):
        raise ValueError("invalid workspace pet metadata")
    target = urlsplit(url)
    if (
        target.scheme
        or target.netloc
        or target.path != path + "/image"
        or target.fragment
    ):
        raise ValueError("invalid workspace pet image URL")
    if url == previous_url:
        return previous_url, None
    with service.request(service.host_url + url, None, timeout=3) as response:
        data = response.read(MAX_ATLAS_BYTES + 1)
    try:
        if len(data) > MAX_ATLAS_BYTES:
            raise ValueError("workspace pet spritesheet exceeds 16 MiB")
        return url, pack_frames(data)
    except (ValueError, OSError, Image.DecompressionBombError):
        # This revision is unusable. Drop its predecessor and retry on revision change.
        return url, b""
