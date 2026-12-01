"""LLM API: lets an AI agent (for example through Home Assistant's MCP Server) list
the BLE LED signs and show something on them.

An LED sign is not a printer: nothing is consumed and the next write replaces what is
shown, so there is no opt-in switch and no preview-first step. What the agent gets is
deliberately small: `list_signs`, `get_payload_guide` and `show_on_sign`. The write
goes through the same code as the `ble_led_sign.write` (imagespec payload) and
`ble_led_sign.send_text` actions, with the payload rendered in the untrusted sandbox
(see untrusted_render and `imagespec.untrusted`): the agent's content may have been
steered by text it read elsewhere, so it gets no local files and only public https
images. Nothing that changes the sign's configuration (brightness, power, modes,
commands, music, icons, animations, JT files) is offered.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import wraps
from io import BytesIO
from pathlib import Path
from typing import Any, Concatenate

import voluptuous as vol
from blesession import DeviceError
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.json import JsonObjectType
from imagespec.registry import get_spec, known_types
from imagespec.spec import COMMON_FIELDS, UNSET
from imagespec.validate import validate
from PIL import Image

from .ble import async_send
from .const import DOMAIN
from .drivers import send_text
from .drivers.coolled.colors import get_palette
from .drivers.coolled.text import image_file_to_png_bytes
from .renderer import DEFAULT_FONT
from .services import (
    async_deliver_image,
    parse_rgb,
    text_send_args,
)
from .untrusted_render import POLICY, font_dirs, render_untrusted, validate_payload

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.10 describes tools to MCP clients, and a tool that declares
# nothing counts as writing. The MCP Server's read-only mode keeps only read-only tools.
_ToolAnnotations: Any = getattr(llm, "ToolAnnotations", None)
_READ_ONLY_ANNOTATIONS = (
    _ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    if _ToolAnnotations is not None
    else None
)
# Showing something replaces what the sign shows (nothing is lost for good, nothing
# is consumed), and showing the same thing twice is the same as once. Images may be
# fetched from the internet and the radio is used: an open world.
_WRITE_ANNOTATIONS = (
    _ToolAnnotations(
        read_only=False, destructive=False, idempotent=True, open_world=True
    )
    if _ToolAnnotations is not None
    else None
)

# Home Assistant is deprecating tools that return a bare JSON object: a tool should
# return an `llm.ToolResult`. That class does not exist in the older releases this
# integration supports (2025.1 and up), so wrap only when it is there and return the
# plain dict otherwise. Failures stay HomeAssistantError exceptions, which every
# version understands.
_ToolResult: Any = getattr(llm, "ToolResult", None)


def _tool_result(data: JsonObjectType) -> Any:
    """The tool's answer in the form this Home Assistant expects."""
    return data if _ToolResult is None else _ToolResult(data=data)


def _returns_tool_result[T: llm.Tool, **P](
    call: Callable[Concatenate[T, P], Awaitable[JsonObjectType]],
) -> Callable[Concatenate[T, P], Awaitable[Any]]:
    """Wrap a tool's async_call, which builds a plain dict, into a ToolResult."""

    @wraps(call)
    async def wrapper(self: T, *args: P.args, **kwargs: P.kwargs) -> Any:
        return _tool_result(await call(self, *args, **kwargs))

    return wrapper


API_ID = DOMAIN
API_NAME = "BLE LED Sign"

MIN_DRY_RUN_INTERVAL_S = 3.0
"""Least time between two dry runs for the same sign (each renders in a child process)."""
MIN_WRITE_INTERVAL_S = 10.0
"""Least time between two LLM writes to the same sign (a transfer takes seconds)."""
WAIT_TIMEOUT_S = 40.0
"""How long show_on_sign waits for the transfer before answering `in_progress`."""
MAX_TEXT_CHARS = 80
"""Longest `text`: the CoolLED protocol keeps 80 character widths."""
TEXT_SPEED_MAX = 100
TEXT_EFFECT_MAX = 7
"""The ranges of the `send_text` action's `speed` and `animation` fields."""
MAX_PREVIEW_DATA_URL = 256 * 1024
"""Longest preview data URL returned to the agent (it lands in the model's context)."""
_PREVIEW_MAX_SIZE = (640, 320)
"""The preview is scaled up (whole pixels) to fit this box."""
_PREVIEW_MAX_SCALE = 16
MAX_SUMMARY_SIGNS = 20
"""Signs named in show_on_sign's description; the rest are left to list_signs."""

_STATUS_NOTES = {
    "preview": "dry_run: rendered only; nothing was sent to the sign.",
}

_WRITES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_writes")
"""entry_id -> time.monotonic() of the last LLM write to that sign."""

_DRY_RUNS: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_dry_runs")
"""entry_id -> time.monotonic() of the last dry run of that sign."""

API_PROMPT = (
    "BLE LED signs (small LED matrices): call list_signs for the signs and their size "
    "and colors, get_payload_guide before drawing, then show_on_sign. Use `text` for a "
    "plain message and `payload` for drawings; dry_run renders a preview first. Showing "
    "something replaces what the sign shows; nothing is consumed. Each sign accepts one "
    f"write per {int(MIN_WRITE_INTERVAL_S)} s."
)


def async_setup_llm_api(hass: HomeAssistant) -> None:
    """Register the API once per Home Assistant instance."""
    llm.async_register_api(hass, BleLedSignLLMAPI(hass=hass, id=API_ID, name=API_NAME))


class BleLedSignLLMAPI(llm.API):
    """The BLE LED Sign tools, offered to LLM agents."""

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        # MCP clients mostly see tool descriptions only (not the prompt), so the
        # signs go in show_on_sign's description (and not in the prompt, which an
        # Assist agent would then get twice). The shared /api/mcp endpoint is open to
        # every user: names and addresses are listed for administrators only.
        summary = ""
        if await _is_admin(self.hass, llm_context):
            summary = _sign_summary(self.hass)
        extra: dict[str, Any] = {}
        if (serializer := getattr(llm, "selector_serializer", None)) is not None:
            # The serializer Home Assistant's own Assist API uses: it returns the
            # "unsupported" marker of whichever schema converter the MCP Server has.
            # Older releases (2025.1) only have a private one, so none is passed there.
            extra["custom_serializer"] = serializer
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[ListSignsTool(), PayloadGuideTool(), ShowOnSignTool(summary)],
            **extra,
        )


async def _is_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> bool:
    """Whether the caller is an active administrator."""
    context = llm_context.context
    user = None
    if context is not None and context.user_id:
        user = await hass.auth.async_get_user(context.user_id)
    return user is not None and user.is_active and user.is_admin


async def _require_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Only an administrator may use the tools.

    Home Assistant checks admin only for the API-specific MCP endpoint, not the
    generic one, and a payload can make the integration fetch images and change what
    everyone sees, so the tools check for themselves.
    """
    if not await _is_admin(hass, llm_context):
        raise HomeAssistantError(
            "The BLE LED Sign tools are available to administrators only."
        )


# -- Signs ----------------------------------------------------------------


@dataclass(frozen=True)
class Sign:
    """A loaded sign: its config entry and the entry's runtime dict."""

    entry: ConfigEntry
    runtime: dict[str, Any]

    @property
    def address(self) -> str:
        return self.runtime["address"]

    @property
    def device(self) -> Any:
        """The parsed metadata (rows/columns/color_type), None before the first advert."""
        return self.runtime["data"].device

    @property
    def driver(self) -> Any:
        return self.runtime.get("driver")

    @property
    def size(self) -> tuple[int, int] | None:
        """(width, height) in pixels, None while the sign has not reported it."""
        device = self.device
        if device is None or not (device.columns and device.rows):
            return None
        return device.columns, device.rows


def _loaded_signs(hass: HomeAssistant) -> list[Sign]:
    signs = []
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if isinstance(runtime, dict) and "data" in runtime:
            signs.append(Sign(entry, runtime))
    return signs


def _device_of(hass: HomeAssistant, sign: Sign) -> dr.DeviceEntry | None:
    device_id = sign.runtime.get("device_id")
    return dr.async_get(hass).async_get(device_id) if device_id else None


def _device_name(hass: HomeAssistant, sign: Sign) -> str:
    device = _device_of(hass, sign)
    return (device and (device.name_by_user or device.name)) or sign.entry.title


def _area_name(hass: HomeAssistant, device: dr.DeviceEntry | None) -> str | None:
    if device is None or device.area_id is None:
        return None
    area = ar.async_get(hass).async_get_area(device.area_id)
    return area.name if area else None


_ALIAS_COLORS = frozenset({"on", "off", "magenta"})


def palette_names(color_type: int) -> list[str]:
    """The color names the sign's renderer snaps to, one per distinct color."""
    names: list[str] = []
    seen: set[tuple[int, ...]] = set()
    for name, rgba in get_palette(color_type).items():
        if name in _ALIAS_COLORS or rgba in seen:
            continue
        seen.add(rgba)
        names.append(name)
    return names


def _light_state(hass: HomeAssistant, sign: Sign) -> tuple[str | None, int | None]:
    """The sign's light entity as Home Assistant last saw it (power, brightness 0-255)."""
    device_id = sign.runtime.get("device_id")
    if not device_id:
        return None, None
    for entity in er.async_entries_for_device(er.async_get(hass), device_id):
        if entity.domain != "light":
            continue
        state = hass.states.get(entity.entity_id)
        if state is None or state.state not in ("on", "off"):
            return None, None
        brightness = state.attributes.get("brightness")
        return state.state, brightness if isinstance(brightness, int) else None
    return None, None


def _last_write(sign: Sign) -> tuple[dict[str, Any] | None, str | None]:
    """(a short account of the last BLE session, its error if it failed)."""
    reports = sign.runtime.get("reports")
    report = reports.last if reports is not None else None
    if not report:
        return None, None
    ok = bool(report.get("success"))
    summary: dict[str, Any] = {"success": ok}
    if report.get("operation"):
        summary["operation"] = report["operation"]
    error = None
    if not ok:
        failure = reports.last_failure or report
        stage = failure.get("failed_stage")
        message = str(failure.get("error") or "")[:200]
        error = f"{stage}: {message}" if stage and message else (message or stage)
    return summary, error


def sign_info(hass: HomeAssistant, sign: Sign) -> dict[str, Any]:
    """What an agent needs to know about one sign."""
    device = sign.device
    driver = sign.driver
    registry_device = _device_of(hass, sign)
    size = sign.size
    power, brightness = _light_state(hass, sign)
    last_write, last_error = _last_write(sign)
    info: dict[str, Any] = {
        "name": _device_name(hass, sign),
        "device_id": sign.runtime.get("device_id"),
        "address": sign.address,
        "driver": driver.driver_id if driver is not None else None,
        "driver_name": driver.name if driver is not None else None,
        "model": device.name if device is not None else None,
        "manufacturer": (device.manufacturer if device is not None else None) or None,
        "area": _area_name(hass, registry_device),
        "available": bluetooth.async_address_present(
            hass, sign.address, connectable=True
        ),
        "connected": bool(sign.runtime.get("connected")),
        "ready": size is not None,
        "power": power,
        "brightness": brightness,
        "last_write": last_write,
        "last_error": last_error,
    }
    if size is not None and device is not None:
        info["width"], info["height"] = size
        info["color_mode"] = "mono" if device.color_type == 0 else "color"
        info["color_type"] = device.color_type_name
        info["palette"] = palette_names(device.color_type)
        info["text"] = _text_info(driver, device)
    else:
        info["note"] = (
            "The panel size is not known yet (some signs report it over a Bluetooth "
            "connection once they are in range); nothing can be shown until it is."
        )
    return {key: value for key, value in info.items() if value not in (None, [])}


def _text_info(driver: Any, device: Any) -> dict[str, Any]:
    """How `text` behaves on this sign."""
    effects = bool(driver is not None and driver.supports_text_effects)
    info: dict[str, Any] = {
        "max_chars": MAX_TEXT_CHARS,
        "colors": (
            "any CSS color name or #RRGGBB"
            if effects
            else "a palette color name or #RRGGBB (snapped to the nearest palette color)"
        ),
        "speed_and_effect": effects,
    }
    if effects:
        info["effect_range"] = [0, TEXT_EFFECT_MAX]
        info["speed_range"] = [0, TEXT_SPEED_MAX]
    return info


def _sort_signs(signs: list[dict[str, Any]]) -> None:
    signs.sort(key=lambda sign: (str(sign.get("name", "")).lower(), sign["address"]))


def _sign_summary(hass: HomeAssistant) -> str:
    """One compact line naming the loaded signs with size and palette, or "" if none.

    Never raises: a sign whose info cannot be built is left out.
    """
    signs = []
    for sign in _loaded_signs(hass):
        try:
            signs.append(sign_info(hass, sign))
        except Exception:
            _LOGGER.debug("No summary for sign %s", sign.entry.title, exc_info=True)
    _sort_signs(signs)
    parts = []
    for sign in signs[:MAX_SUMMARY_SIGNS]:
        size = (
            f"{sign['width']}x{sign['height']}" if "width" in sign else "size unknown"
        )
        colors = "/".join(sign.get("palette", []))
        parts.append(
            f"{sign.get('name', sign['address'])} ({sign['address']}) {size} {colors}".rstrip()
        )
    if not parts:
        return ""
    if len(signs) > MAX_SUMMARY_SIGNS:
        parts.append(f"{len(signs) - MAX_SUMMARY_SIGNS} more: call list_signs")
    return "Signs: " + "; ".join(parts)


def _compact(address: str) -> str:
    return address.replace(":", "").replace("-", "").strip().upper()


def resolve_sign(hass: HomeAssistant, text: str) -> Sign:
    """The one loaded sign that `text` names: address, device id, device name or title.

    An exact match on one of those wins; failing that, a name that contains the
    text. Several matches or none is an error that lists the candidates.
    """
    signs = _loaded_signs(hass)
    wanted = text.strip()
    lowered = wanted.lower()

    def exact(sign: Sign) -> bool:
        return (
            _compact(sign.address) == _compact(wanted)
            or sign.runtime.get("device_id") == wanted
            or _device_name(hass, sign).lower() == lowered
            or sign.entry.title.lower() == lowered
        )

    found = [sign for sign in signs if exact(sign)]
    if not found and lowered:
        found = [sign for sign in signs if lowered in _device_name(hass, sign).lower()]
    if len(found) == 1:
        return found[0]

    def describe(sign: Sign) -> str:
        return f"{_device_name(hass, sign)} (address {sign.address})"

    if found:
        raise HomeAssistantError(
            f"{wanted!r} matches several signs; use an address: "
            + "; ".join(describe(sign) for sign in found)
        )
    available = "; ".join(describe(sign) for sign in signs) or "none loaded"
    raise HomeAssistantError(
        f"No sign matches {wanted!r}. Available signs: {available}"
    )


# -- Tools ----------------------------------------------------------------


class ListSignsTool(llm.Tool):
    """List the signs with their size and colors."""

    name = "list_signs"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "List the BLE LED signs (small LED matrices): name, device_id, address, driver, "
        "area, whether it is in Bluetooth range, canvas width/height in px, color mode "
        "(mono or color) and the palette it can show, how `text` behaves on it, the "
        "last known power and brightness (as last commanded, not read from the sign) "
        "and the last write or error."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "query",
                description="Only signs whose name, area or address contains this",
            ): cv.string
        }
    )

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        query = args.get("query", "").strip().lower()
        signs = []
        for sign in _loaded_signs(hass):
            info = sign_info(hass, sign)
            haystack = [
                info["address"],
                str(info.get("name", "")),
                str(info.get("area", "")),
            ]
            if not query or any(query in text.lower() for text in haystack):
                signs.append(info)
        _sort_signs(signs)
        return {"signs": signs}


# Element types worth a line in the guide, with the keys most used (checked against
# imagespec's own specs at run time, so nothing here can drift).
_GUIDE_ELEMENTS: dict[str, tuple[str, ...]] = {
    "text": (
        "x",
        "y",
        "value",
        "size",
        "font",
        "color",
        "anchor",
        "align",
        "max_width",
    ),
    "text_fit": ("x", "y", "width", "height", "value", "fit", "size", "min_size"),
    "rectangle": ("x_start", "y_start", "x_end", "y_end", "fill", "outline", "width"),
    "circle": ("x", "y", "radius", "fill", "outline", "width"),
    "line": ("x_start", "x_end", "y_start", "y_end", "fill", "width"),
    "icon": ("x", "y", "value", "size", "color"),
    "dlimg": ("x", "y", "url", "xsize", "ysize", "mode"),
    "progress_bar": ("x_start", "y_start", "x_end", "y_end", "progress", "fill"),
}
_GUIDE_RULES = (
    "payload = JSON list of elements, drawn in order (later ones on top). Every element "
    "has `type`; x and y are pixels from the top-left of the canvas (width x height "
    "from list_signs). The canvas is tiny (for example 48x12 px, up to a few hundred "
    "px wide and 32 px high): anything finer than one pixel is lost, so keep it simple.",
    "Colors: use only the colors in the sign's `palette` (list_signs); a single-color "
    "sign shows lit or dark pixels only. Other colors and anti-aliased edges are "
    "snapped to the nearest palette color. `background` (default black = LEDs off) "
    "must be a palette color. Bright color on black reads best.",
    "Text: the default font is Galmuri14.ttf, a pixel font drawn crisp at size 14 (and "
    "28); for a canvas about 12 px high set `font: Galmuri11.ttf` with size 11, which "
    "is crisp at 11 (and 22). Other sizes blur. Give text 1 px of room (y 0 or 1); "
    "anchor `lt` (left-top) is the default. Latin and Korean are supported. Text is "
    "not wrapped unless `max_width` is set and is clipped at the canvas edge: for a "
    "longer message use the `text` argument of show_on_sign, which the sign scrolls "
    "itself where it can.",
    "Icons: `icon` value `mdi:name` (Material Design Icons) at size 8-16 stays "
    "readable; `weather-*` names (for example weather-sunny) work too. Avoid fine "
    "detail, gradients, thin 1 px outlines on busy backgrounds and more than 2-3 colors.",
    "Images: dlimg `url` must be https:// or a data: URL; xsize/ysize resize it, mode "
    "fit (letterbox), fill (crop) or stretch. Local files and http are refused. Draw "
    "an image at exactly xsize x ysize in the palette colors, flat fills.",
    "Containers: `group` / `stack` (also `row`, `column`) hold child `elements`. An "
    "element can take `visible: false`. Use show_on_sign dry_run to check, then show it.",
    "Showing something replaces whatever the sign showed before; nothing is consumed. "
    "`plot` (history charts) is not available.",
)


def _field_label(item: Any) -> str:
    label = item.name + ("*" if item.required else "")
    if item.enum:
        label += "=" + "|".join(str(value) for value in item.enum)
    elif item.default is not UNSET and item.default is not None:
        label += f"={item.default}"
    return label


def _guide_lines() -> list[str]:
    """One line per common element type, built from the installed imagespec."""
    lines = []
    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        if spec is None or name not in POLICY.allowed_types:
            continue
        fields = [spec.field(key) for key in keys]
        lines.append(
            f"{name}: " + ", ".join(_field_label(item) for item in fields if item)
        )
    return lines


def _allowed_types() -> list[str]:
    return sorted(POLICY.allowed_types & set(known_types()))


def _element_reference(name: str) -> dict[str, Any]:
    """The full field list of one element type."""
    spec = get_spec(name)
    if spec is None or name not in POLICY.allowed_types:
        raise HomeAssistantError(
            f"Unknown or disallowed element type {name!r}. Allowed: "
            + ", ".join(_allowed_types())
        )
    fields = []
    for item in (
        *spec.fields,
        *(f for f in COMMON_FIELDS if f.name in ("visible", "dither")),
    ):
        entry: dict[str, Any] = {"name": item.name, "kind": item.kind}
        if item.required:
            entry["required"] = True
        if item.enum:
            entry["values"] = list(item.enum)
        if item.default is not UNSET:
            entry["default"] = item.default
        if item.doc:
            entry["doc"] = item.doc
        fields.append(entry)
    return {
        "type": spec.name,
        "aliases": list(spec.names[1:]),
        "doc": spec.doc,
        "fields": fields,
    }


def _font_names(hass: HomeAssistant) -> list[str]:
    """Font files by name from the directories the sandbox looks in (blocking)."""
    names: set[str] = set()
    for directory in font_dirs(hass):
        path = Path(directory)
        if path.is_dir():
            names.update(
                item.name
                for item in path.iterdir()
                if item.suffix.lower() in (".ttf", ".otf")
            )
    return sorted(names)


class PayloadGuideTool(llm.Tool):
    """How to write a payload."""

    name = "get_payload_guide"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "Rules and the main elements of a show_on_sign payload, with advice for tiny "
        "low-resolution LED matrices (fonts, sizes, colors) and the fonts available. "
        "Pass `element` for the full options of one type."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "element", description="Element type, for example text"
            ): cv.string
        }
    )

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        if element := args.get("element", "").strip():
            return _element_reference(element)
        return {
            "rules": list(_GUIDE_RULES),
            "elements": _guide_lines(),
            "legend": "* required; =value is the default or the allowed values",
            "all_types": _allowed_types(),
            "fonts": await hass.async_add_executor_job(_font_names, hass),
            "default_font": DEFAULT_FONT,
            "example": [
                {
                    "type": "text",
                    "x": 1,
                    "y": 0,
                    "value": "Hello",
                    "font": "Galmuri11.ttf",
                    "size": 11,
                    "color": "red",
                },
            ],
        }


def _payload_issues(payload: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(errors, warnings) from imagespec's own validation of the payload."""
    errors, warnings = [], []
    for issue in validate(payload):
        # A key no element reads is ignored by the renderer: tell, do not refuse.
        (warnings if "unknown key" in issue.message else errors).append(str(issue))
    return errors, warnings


def _color_check(color: str, device: Any, driver: Any) -> None:
    """Refuse a text color the sign cannot take (a typo must not turn the text off)."""
    wanted = color.strip().lower()
    names = palette_names(device.color_type) + sorted(_ALIAS_COLORS)
    if driver is not None and driver.supports_text_effects:
        if parse_rgb(color) is None:
            raise HomeAssistantError(
                f"Unknown color {color!r}: use a CSS color name or #RRGGBB."
            )
        return
    if wanted in names:
        return
    # The palette drivers read only the 6-digit form (`#f00` would turn the text off).
    if wanted.startswith("#") and len(wanted) == 7 and parse_rgb(wanted):
        return
    raise HomeAssistantError(
        f"Unknown color {color!r}: use one of {', '.join(palette_names(device.color_type))} "
        "or #RRGGBB."
    )


def _preview_data_url(image: Image.Image) -> str | None:
    """The rendered image scaled up in whole pixels as a PNG data URL, None if too big.

    Blocking: run in an executor.
    """
    scale = max(
        1,
        min(
            _PREVIEW_MAX_SCALE,
            _PREVIEW_MAX_SIZE[0] // image.width,
            _PREVIEW_MAX_SIZE[1] // image.height,
        ),
    )
    for factor in dict.fromkeys((scale, 1)):
        shown = (
            image
            if factor == 1
            else image.resize(
                (image.width * factor, image.height * factor), Image.Resampling.NEAREST
            )
        )
        buffer = BytesIO()
        shown.convert("RGB").save(buffer, format="PNG", optimize=True)
        url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
        if len(url) <= MAX_PREVIEW_DATA_URL:
            return url
    return None


class SignChanged(DeviceError):
    """The sign was reloaded, removed or resized while the write waited its turn."""

    stage = "transfer"
    retryable = False


@dataclass
class _Job:
    """One show_on_sign call, once its arguments are checked."""

    sign: Sign
    size: tuple[int, int]
    dry_run: bool
    payload: list[dict[str, Any]] | None = None
    rotate: int = 0
    background: str = "black"
    text: str | None = None
    text_data: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    attempted: bool = False
    """True once the write reached the radio (the rate limit is then spent)."""


def _ensure_current(hass: HomeAssistant, job: _Job) -> None:
    """Refuse (SignChanged) when the sign is not the one the job was checked against."""
    sign = job.sign
    if (
        sign.entry.state is not ConfigEntryState.LOADED
        or hass.data.get(DOMAIN, {}).get(sign.entry.entry_id) is not sign.runtime
    ):
        raise SignChanged(
            "The sign was reloaded or removed before the content could be sent; "
            "nothing was sent. Call list_signs and try again."
        )
    if sign.size != job.size:
        raise SignChanged(
            "The sign's resolution changed before the content could be sent; nothing "
            "was sent. Call list_signs and draw again at the new size."
        )


class ShowOnSignTool(llm.Tool):
    """Show content on a sign."""

    name = "show_on_sign"
    integration = DOMAIN
    if _WRITE_ANNOTATIONS is not None:
        annotations = _WRITE_ANNOTATIONS
    description = (
        "Show something on a BLE LED sign (a small LED matrix with few colors); it "
        "replaces what the sign shows and nothing is consumed. First get the sign's "
        "canvas width x height and palette (list_signs, or the Signs line below). Give "
        "exactly one of `payload` (a list of drawing elements, rendered at the sign's "
        "resolution in its palette colors; see get_payload_guide; use it for drawings "
        "and icons) or `text` (one short line, at most "
        f"{MAX_TEXT_CHARS} characters, shown with the sign's own font and scrolling; "
        "optional `color`, and `speed` (0-100) and `effect` (0-7) on signs that support "
        "them, see list_signs). `dry_run` only checks and renders: a payload dry run "
        "returns a scaled-up PNG data URL preview. "
        f"One write per sign per {int(MIN_WRITE_INTERVAL_S)} s. Statuses: written, "
        "preview, in_progress (the transfer continues; check list_signs). Read the "
        "result's `warnings`."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "sign",
                description="Address, device name or device_id from list_signs (look up "
                "its width x height and palette first)",
            ): cv.string,
            vol.Optional(
                "payload",
                description="Drawing elements (see get_payload_guide), within the sign's "
                "width x height, in its palette colors",
            ): [dict],
            vol.Optional(
                "text",
                description=f"One line of plain text, at most {MAX_TEXT_CHARS} characters",
            ): cv.string,
            vol.Optional(
                "color", description="Text color: a palette color name or #RRGGBB"
            ): cv.string,
            vol.Optional(
                "speed",
                description="Text scroll speed 0-100 (signs that support it)",
            ): vol.All(vol.Coerce(int), vol.Range(min=0, max=TEXT_SPEED_MAX)),
            vol.Optional(
                "effect",
                description="Text effect 0-7, 0 = static (signs that support it)",
            ): vol.All(vol.Coerce(int), vol.Range(min=0, max=TEXT_EFFECT_MAX)),
            vol.Optional(
                "rotate",
                default=0,
                description="Payload only: degrees 0/90/180/270; 90 and 270 swap the "
                "canvas width and height",
            ): vol.All(vol.Coerce(int), vol.In([0, 90, 180, 270])),
            vol.Optional(
                "background",
                default="black",
                description="Payload only: a palette color name (black = LEDs off)",
            ): cv.string,
            vol.Optional("dry_run", default=False): cv.boolean,
            vol.Optional(
                "wait", default=True, description="Wait for the transfer to finish"
            ): cv.boolean,
        }
    )

    def __init__(self, sign_summary: str = "") -> None:
        """`sign_summary` (see _sign_summary) is appended to the description."""
        if sign_summary:
            self.description = f"{type(self).description}\n{sign_summary}"

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = self.parameters(tool_input.tool_args)
        sign = resolve_sign(hass, args["sign"])

        has_payload, has_text = "payload" in args, "text" in args
        if has_payload == has_text:
            raise HomeAssistantError("Give exactly one of `payload` or `text`.")
        size = sign.size
        device = sign.device
        if size is None or device is None:
            raise HomeAssistantError(
                "The sign's panel size is not known yet (it is read over Bluetooth "
                "when the sign is in range); try again later."
            )
        driver = sign.driver
        if driver is None:
            raise HomeAssistantError("The sign's driver is not known yet.")

        job = _Job(sign=sign, size=size, dry_run=args["dry_run"])
        if has_payload:
            await self._check_payload(hass, args, job)
        else:
            self._check_text(args, job, device, driver)

        entry_id = sign.entry.entry_id
        writes = hass.data.setdefault(_WRITES, {})
        previous = writes.get(entry_id)
        mine: float | None = None
        if job.dry_run:
            _take_dry_run_slot(hass, entry_id)
        else:
            if previous is not None:
                wait_s = previous + MIN_WRITE_INTERVAL_S - time.monotonic()
                if wait_s > 0:
                    raise HomeAssistantError(
                        f"Sign {sign.address} was written to moments ago; "
                        f"retry after {int(wait_s) + 1} seconds."
                    )
            mine = writes[entry_id] = time.monotonic()

        task = hass.async_create_background_task(
            self._write(hass, job, (mine, previous)),
            name=f"{DOMAIN} llm write {sign.address}",
        )
        task.add_done_callback(_log_task_failure)
        canvas = {"canvas": {"width": size[0], "height": size[1]}}
        if not args["wait"]:
            return {"status": "in_progress", "sign": sign.address, **canvas}

        # asyncio.wait leaves the task running when it times out or when this call is
        # cancelled, so the write continues either way.
        await asyncio.wait({task}, timeout=WAIT_TIMEOUT_S)
        if not task.done():
            return {
                "status": "in_progress",
                "sign": sign.address,
                "note": "Still transferring; check list_signs for the result.",
                **canvas,
                **_warnings(job.warnings),
            }
        if task.cancelled():
            raise HomeAssistantError(
                "The write was cancelled because the sign was reloaded or removed; "
                "nothing more will be sent."
            )
        result = task.result()
        if result["status"] == "error":
            raise HomeAssistantError(result["error"])
        return result

    async def _check_payload(
        self, hass: HomeAssistant, args: dict[str, Any], job: _Job
    ) -> None:
        """Validate a payload and the options that go with it (before any BLE work)."""
        payload = args["payload"]
        if not payload:
            raise HomeAssistantError("payload is empty; add at least one element.")
        for key in ("color", "speed", "effect"):
            if key in args:
                raise HomeAssistantError(f"`{key}` applies to `text` only.")
        device = job.sign.device
        palette = get_palette(device.color_type)
        background = args["background"].strip().lower()
        if background not in palette:
            raise HomeAssistantError(
                f"background {args['background']!r} is not one of the sign's colors: "
                + ", ".join(palette_names(device.color_type))
            )
        # The renderer reads CSS color names, not the sign's: `off` would light every
        # LED and `lime` is CSS green. Pass the palette color itself.
        red, green, blue = palette[background][:3]
        background = f"#{red:02x}{green:02x}{blue:02x}"
        # Decodes inline images: not on the event loop.
        await hass.async_add_executor_job(
            validate_payload, payload, job.size[0], job.size[1], args["rotate"]
        )
        errors, warnings = _payload_issues(payload)
        if errors:
            raise HomeAssistantError(
                "Invalid payload: "
                + "; ".join(errors[:10])
                + " (see get_payload_guide)"
            )
        job.payload = payload
        job.rotate = args["rotate"]
        job.background = background
        job.warnings = warnings

    def _check_text(
        self, args: dict[str, Any], job: _Job, device: Any, driver: Any
    ) -> None:
        """Validate `text` and the options that go with it."""
        if not driver.supports_text:
            raise HomeAssistantError(
                "This sign does not support `text`; use `payload`."
            )
        text = args["text"].strip()
        if not text:
            raise HomeAssistantError("text is empty.")
        if len(text) > MAX_TEXT_CHARS:
            raise HomeAssistantError(
                f"text is {len(text)} characters; at most {MAX_TEXT_CHARS}."
            )
        if not text.isprintable():
            raise HomeAssistantError(
                "text must be one line of printable characters (no line breaks)."
            )
        data: dict[str, Any] = {}
        if "color" in args:
            _color_check(args["color"], device, driver)
            data["color"] = args["color"].strip()
        for key, option in (("speed", "speed"), ("effect", "animation")):
            if key not in args:
                continue
            if driver.supports_text_effects:
                data[option] = args[key]
            else:
                job.warnings.append(
                    f"`{key}` is ignored: this sign shows text with its own settings."
                )
        job.text = text
        job.text_data = data

    async def _write(
        self, hass: HomeAssistant, job: _Job, stamps: tuple[float | None, float | None]
    ) -> dict[str, Any]:
        """Run the write; the answer is always a dict (`error` status for a refusal)."""
        address = job.sign.address
        try:
            result = await self._execute(hass, job)
        except asyncio.CancelledError:
            _refund(hass, job, *stamps)
            raise
        except HomeAssistantError as err:
            _refund(hass, job, *stamps)
            _LOGGER.warning("LLM write to %s failed: %s", address, err)
            return {"status": "error", "error": str(err)}
        except KeyError as err:
            # The entry's runtime data went away while the write was queued.
            _refund(hass, job, *stamps)
            _LOGGER.warning("LLM write to %s lost its sign: %s", address, err)
            return {
                "status": "error",
                "error": "The sign was reloaded or removed; nothing was sent.",
            }
        except Exception as err:
            _refund(hass, job, *stamps)
            _LOGGER.exception("LLM write to %s failed unexpectedly", address)
            return {"status": "error", "error": f"{type(err).__name__}: {err}"}
        return result

    async def _execute(self, hass: HomeAssistant, job: _Job) -> dict[str, Any]:
        sign = job.sign
        width, height = job.size
        _ensure_current(hass, job)
        result: dict[str, Any] = {
            "sign": sign.address,
            "canvas": {"width": width, "height": height},
        }
        if job.payload is not None:
            image = await render_untrusted(
                hass,
                sign.device.color_type,
                job.payload,
                width,
                height,
                rotate=job.rotate,
                background=job.background,
            )
            png_bytes = await hass.async_add_executor_job(
                image_file_to_png_bytes, image
            )
            _ensure_current(hass, job)
            sign.runtime["preview_coordinator"].async_set_updated_data(png_bytes)

            def before_send() -> None:
                _ensure_current(hass, job)
                job.attempted = True

            await async_deliver_image(
                hass,
                sign.entry.entry_id,
                image,
                png_bytes,
                threshold=128,
                invert=False,
                dry_run=job.dry_run,
                before_send=before_send,
            )
            if job.dry_run:
                url = await hass.async_add_executor_job(_preview_data_url, image)
                if url is not None:
                    result["preview_image"] = url
                else:
                    job.warnings.append(
                        "The preview image is too large to return; it is shown on the "
                        "sign's preview image entity."
                    )
        else:
            assert job.text is not None
            text_color, options = text_send_args(
                sign.driver, sign.device, job.text_data
            )
            if job.dry_run:
                result["text"] = job.text
                result["text_color"] = list(text_color)
                if options:
                    result["options"] = options
                job.warnings.append(
                    "Text is drawn by the sign itself, so there is no image preview."
                )
            else:
                text = job.text

                def sender(client_args):
                    _ensure_current(hass, job)
                    job.attempted = True
                    return send_text(
                        *client_args, text, text_color=text_color, **options
                    )

                await async_send(
                    hass, sign.entry.entry_id, sender, operation="send_text"
                )
        status = "preview" if job.dry_run else "written"
        result["status"] = status
        if note := _STATUS_NOTES.get(status):
            result["note"] = note
        result.update(_warnings(job.warnings))
        return result


def _take_dry_run_slot(hass: HomeAssistant, entry_id: str) -> None:
    """Count a dry run of this sign, or refuse when one ran moments ago."""
    dry_runs = hass.data.setdefault(_DRY_RUNS, {})
    last_dry = dry_runs.get(entry_id)
    if last_dry is not None:
        wait_s = last_dry + MIN_DRY_RUN_INTERVAL_S - time.monotonic()
        if wait_s > 0:
            raise HomeAssistantError(
                f"Retry the dry run after {int(wait_s) + 1} seconds."
            )
    dry_runs[entry_id] = time.monotonic()


def _refund(
    hass: HomeAssistant,
    job: _Job,
    mine: float | None,
    previous: float | None,
) -> None:
    """Nothing reached the sign: give back the rate limit this call took.

    Only while the sign still holds this call's own timestamp; a newer write's is
    left alone (and a dry run, which took none, gives nothing back). A write that
    reached the radio and failed keeps its slot: the sign was tried.
    """
    if job.attempted:
        return
    refund_write(hass, job.sign.entry.entry_id, mine, previous)


def refund_write(
    hass: HomeAssistant, entry_id: str, mine: float | None, previous: float | None
) -> None:
    writes = hass.data.setdefault(_WRITES, {})
    if mine is None or writes.get(entry_id) != mine:
        return
    if previous is None:
        del writes[entry_id]
    else:
        writes[entry_id] = previous


def _warnings(warnings: list[str]) -> dict[str, Any]:
    return {"warnings": warnings[:10]} if warnings else {}


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    """Retrieve a background write's exception so it is logged, not left unretrieved."""
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.error("LLM write failed unexpectedly", exc_info=err)
