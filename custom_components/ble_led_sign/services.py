from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from PIL import Image, ImageColor

from .ble import async_send
from .const import DOMAIN
from .drivers import send_image
from .drivers.coolled.text import image_to_draw_bytes, resolve_text_color

SERVICE_NAMES = (
    "write",
    "send_text",
    "send_image",
    "send_animation",
    "send_jt",
    "set_icon",
    "set_music",
    "send_command",
)

# These read local files (image_path, jt_path, font) named by the caller, so
# they are admin only. Automations run without a user context and are unaffected.
ADMIN_SERVICE_NAMES = (
    "send_text",
    "send_image",
    "send_animation",
    "send_jt",
)


# Helpers shared by the service handlers in ``__init__`` and the LLM API
# (``llm_api``), so both reach the sign through the same code.
def parse_rgb(value: str | None) -> tuple[int, int, int] | None:
    """Parse a hex/named color into an RGB tuple, or None."""
    if not value:
        return None
    try:
        rgb = ImageColor.getrgb(value if str(value).startswith("#") else f"#{value}")
    except ValueError:
        try:
            rgb = ImageColor.getrgb(str(value))
        except ValueError:
            return None
    return (rgb[0], rgb[1], rgb[2])


def text_send_args(
    driver: Any, device: Any, data: Mapping[str, Any]
) -> tuple[tuple[int, int, int], dict[str, Any]]:
    """The text color and driver options a ``send_text`` call passes on."""
    raw_color = data.get("color")
    # Full-color drivers take a true RGB color; CoolLED snaps to its palette.
    if driver is not None and getattr(driver, "driver_id", "") == "ipixel_color":
        text_color = parse_rgb(raw_color) or (255, 255, 255)
    else:
        text_color = resolve_text_color(raw_color, device.color_type)

    options: dict[str, Any] = {}
    for key in ("animation", "speed", "rainbow", "save_slot"):
        if data.get(key) is not None:
            options[key] = int(data[key])
    if (bg := parse_rgb(data.get("bg_color"))) is not None:
        options["bg_color"] = bg
    if data.get("font"):
        options["font_path"] = data["font"]
    return text_color, options


async def async_deliver_image(
    hass: HomeAssistant,
    entry_id: str,
    image: Image.Image,
    png_bytes: bytes,
    *,
    threshold: int,
    invert: bool,
    dry_run: bool,
    before_send: Callable[[], None] | None = None,
) -> bool:
    """Check a rendered image encodes for the sign and, unless ``dry_run``, send it.

    ``before_send`` runs inside the BLE session, after any wait for the radio
    lock and right before the first byte is written; it may raise to stop the
    send. Returns True when the image was sent.
    """
    runtime = hass.data[DOMAIN][entry_id]
    device = runtime["data"].device
    assert device is not None
    if device.columns and device.rows:
        await hass.async_add_executor_job(
            lambda: image_to_draw_bytes(
                image,
                device.columns,
                device.rows,
                threshold=threshold,
                invert=invert,
                color_type=device.color_type,
            )
        )

    if dry_run:
        return False

    def sender(args):
        if before_send is not None:
            before_send()
        return send_image(
            args[0],
            args[1],
            args[2],
            args[3],
            image,
            threshold=threshold,
            invert=invert,
        )

    success = await async_send(hass, entry_id, sender, operation="write")
    if success:
        runtime["image_coordinator"].async_set_updated_data(png_bytes)
    return bool(success)
