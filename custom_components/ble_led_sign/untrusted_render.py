"""Home Assistant glue for rendering a payload a language model wrote.

The safety layer (static limits, public-only image fetching, the resource-limited
child process) lives in `imagespec.untrusted`; this module only supplies the
integration's policy, fonts and palette, and turns its errors into
`HomeAssistantError`. It renders the way the `ble_led_sign.write` action does: the
sign's resolution, its palette, the bundled default font, `rotate_mode` "canvas" and
no dithering. Renders run one at a time per Home Assistant instance, dry runs
included.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey
from imagespec import RenderError
from imagespec.untrusted import (
    ALLOWED_TYPES,
    DEFAULT_POLICY,
    Sandbox,
    validate_untrusted_payload,
)
from PIL import Image

from .const import DOMAIN
from .renderer import DEFAULT_FONT, preprocess_payload, render_palette

POLICY = replace(
    DEFAULT_POLICY,
    user_agent="HomeAssistant-ble_led_sign",
    # `plot` reads the recorder history of any entity the agent names and would put
    # that sensor data on a sign anyone can read (and, through the preview, in the
    # agent's context). A 12-row to 32-row matrix cannot draw a legible chart anyway,
    # and leaving it out means no recorder history has to be prefetched for the
    # sandbox's worker. Everything else imagespec reviewed for untrusted use stays.
    allowed_types=ALLOWED_TYPES - {"plot"},
)
"""The untrusted-payload limits: imagespec's defaults minus `plot`, and our user agent."""

_SANDBOX: HassKey[Sandbox] = HassKey(f"{DOMAIN}_untrusted_sandbox")


def font_dirs(hass: HomeAssistant) -> list[str]:
    """Where fonts are looked up by file name, in the order `write` tries them."""
    fonts = Path(__file__).with_name("fonts")
    return [str(fonts), str(fonts / "galmuri"), hass.config.path("www/fonts")]


def get_sandbox(hass: HomeAssistant) -> Sandbox:
    """The one sandbox of this Home Assistant instance (created on first use)."""
    if (sandbox := hass.data.get(_SANDBOX)) is None:
        sandbox = hass.data[_SANDBOX] = Sandbox(
            policy=POLICY, font_dirs=font_dirs(hass), default_font=DEFAULT_FONT
        )
    return sandbox


def canvas_of(width: int, height: int, rotate: int) -> tuple[int, int]:
    """The canvas payload coordinates are checked against (swapped for 90/270)."""
    return (height, width) if int(rotate) % 180 else (width, height)


def validate_payload(
    payload: list[dict[str, Any]], width: int, height: int, rotate: int
) -> None:
    """The static checks, including decoding inline images (blocking: use an executor)."""
    try:
        validate_untrusted_payload(
            payload, True, canvas_of(width, height, rotate), POLICY
        )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err


async def render_untrusted(
    hass: HomeAssistant,
    color_type: int,
    payload: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    rotate: int = 0,
    background: str = "black",
) -> Image.Image:
    """Render an LLM-written payload for the sign in the sandbox (one at a time).

    The output is exactly `width` x `height`; with rotate 90/270 the drawing is made
    on the swapped canvas and turned back (rotate_mode "canvas"), as `write` does.
    """
    try:
        # The cheap static checks first, so a refused payload never starts a process.
        validate_untrusted_payload(
            payload, False, canvas_of(width, height, rotate), POLICY
        )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    prepared = copy.deepcopy(payload)
    preprocess_payload(prepared)  # weather-* icons, as in `write`
    try:
        return await get_sandbox(hass).render(
            prepared,
            width,
            height,
            palette=[list(color) for color in render_palette(color_type)],
            rotate=int(rotate),
            rotate_mode="canvas",
            background=background,
            dither=False,
        )
    except RenderError as err:  # SandboxError included
        raise HomeAssistantError(str(err)) from err
