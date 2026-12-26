"""Shrink images that are too big to send, in memory (the root filesystem is read-only)."""

from __future__ import annotations

import io

from PIL import Image, ImageOps

# (longest side in px, JPEG quality), tried in order. Screenshots stay readable at the first.
_STEPS = ((2000, 88), (1500, 80), (1000, 70))
# Decoding takes 3–4 bytes a pixel, and the pod has 512Mi: more than this isn't decoded.
# JPEGs are decoded at a reduced size, so for them it's the reduced size that counts.
MAX_PIXELS = 40_000_000


def shrink(data: bytes, max_bytes: int) -> bytes | None:
    """The image as a JPEG of at most ``max_bytes``; None if it can't be read or doesn't
    fit. CPU-bound: call it off the event loop."""
    try:
        with Image.open(io.BytesIO(data)) as source:
            longest = _STEPS[0][0]
            source.draft("RGB", (longest, longest))
            if source.width * source.height > MAX_PIXELS:
                return None
            source.thumbnail((longest, longest))
            # The re-encoded file has no EXIF, so the rotation has to be applied.
            image = ImageOps.exif_transpose(source)
            if image.has_transparency_data:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
        for side, quality in _STEPS:
            image.thumbnail((side, side))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=quality)
            if out.tell() <= max_bytes:
                return out.getvalue()
    except OSError, ValueError, SyntaxError, Image.DecompressionBombError:
        # Pillow's ways of saying "broken or not an image".
        return None
    return None
