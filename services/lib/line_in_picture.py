"""The picture shown while a Sonos speaker plays Line-in.

Line-in has no cover art. The owner can choose a picture on the setup page:
beo-input stores it here, and the Sonos player shows it. It lives next to
config.json, where updates and deploys leave it alone.
"""

import base64
import os
from io import BytesIO

MAX_SIDE = 1000            # the artwork on PLAYING is smaller than this
MAX_PIXELS = 50_000_000    # refuse to unpack anything larger

# What Sonos plays when the source is a line-in, its own or another speaker's
LINE_IN_SCHEME = "x-rincon-stream:"


def path() -> str:
    return os.path.join(os.getenv("BS5C_CONFIG_DIR", "/etc/beosound5c"),
                        "line_in_picture.jpg")


def save(data: bytes) -> None:
    """Store an uploaded picture as a JPEG of a sensible size.

    Raises ValueError if it isn't a picture, OSError if it can't be written."""
    from PIL import Image, ImageOps
    try:
        image = Image.open(BytesIO(data))
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("too large")
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.thumbnail((MAX_SIDE, MAX_SIDE))
        out = BytesIO()
        image.save(out, "JPEG", quality=85)
    except Exception as e:
        raise ValueError(f"not a usable picture: {e}") from e
    tmp = path() + ".tmp"
    with open(tmp, "wb") as f:
        f.write(out.getvalue())
    os.replace(tmp, path())


def remove() -> None:
    try:
        os.remove(path())
    except FileNotFoundError:
        pass


def load() -> dict | None:
    """``{'base64', 'size'}`` like PlayerBase.fetch_artwork, or None."""
    from PIL import Image
    try:
        with open(path(), "rb") as f:
            data = f.read()
        size = Image.open(BytesIO(data)).size
    except FileNotFoundError:
        return None
    return {"base64": base64.b64encode(data).decode("ascii"), "size": size}
