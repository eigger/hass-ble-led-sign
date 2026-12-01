"""The LLM API (Assist / MCP Server tools) through a real Home Assistant."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from PIL import Image
from pytest_homeassistant_custom_component.common import MockConfigEntry

llm = pytest.importorskip("homeassistant.helpers.llm")

from custom_components.ble_led_sign import llm_api  # noqa: E402
from custom_components.ble_led_sign.const import DOMAIN  # noqa: E402
from custom_components.ble_led_sign.llm_api import _DRY_RUNS, _WRITES  # noqa: E402

from .conftest import COOLLED_ADDRESS, IPIXEL_ADDRESS, BleakTransport  # noqa: E402

try:  # The converter the MCP Server uses: probatio from 2026, voluptuous_openapi before.
    from probatio import to_openapi
except ImportError:
    from voluptuous_openapi import convert as to_openapi

PAYLOAD = [
    {
        "type": "rectangle",
        "x_start": 0,
        "y_start": 0,
        "x_end": 10,
        "y_end": 5,
        "fill": "white",
    }
]


@pytest.fixture(autouse=True)
def no_dry_run_wait(monkeypatch):
    """Most tests run several dry runs in a row."""
    monkeypatch.setattr(llm_api, "MIN_DRY_RUN_INTERVAL_S", 0.0)


def ctx(user=None) -> llm.LLMContext:
    return llm.LLMContext(
        platform="test",
        context=Context(user_id=user.id) if user else Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def raw_call(hass, llm_context, tool: str, args: dict[str, Any]) -> Any:
    """The tool's answer as returned: a ToolResult or, on older Home Assistant, a dict."""
    instance = await llm.async_get_api(hass, DOMAIN, llm_context)
    for candidate in instance.tools:
        if candidate.name == tool:
            return await candidate.async_call(
                hass, llm.ToolInput(tool_name=tool, tool_args=args), llm_context
            )
    raise AssertionError(tool)


async def call_with(hass, llm_context, tool: str, args: dict[str, Any]):
    result = await raw_call(hass, llm_context, tool, args)
    return result.data if hasattr(result, "data") else result


async def call(hass, user, tool: str, **args: Any) -> dict[str, Any]:
    return await call_with(hass, ctx(user), tool, args)


async def settle(hass: HomeAssistant, condition) -> None:
    """Background tasks are not awaited by async_block_till_done: poll."""
    for _ in range(200):
        await hass.async_block_till_done()
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition never became true")


def runtime_of(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    return hass.data[DOMAIN][entry.entry_id]


@pytest.fixture
async def ipixel_sized(hass, loaded_ipixel_entry):
    """An iPixel sign whose panel size has been read (the advertisement lacks it)."""
    runtime = runtime_of(hass, loaded_ipixel_entry)
    # The background size queries must be over before the size is set by hand.
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not runtime.get("info_fetching")
    device = runtime["data"].device
    device.columns, device.rows = 64, 16
    return loaded_ipixel_entry


def png_of(url: str) -> Image.Image:
    assert url.startswith("data:image/png;base64,")
    return Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1])))


def data_url(size=(4, 4), color="red") -> str:
    buffer = BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


@dataclasses.dataclass
class FakeToolResult:
    data: dict[str, Any]
    error: bool = False


# -- registration, tool list, schemas ----------------------------------------


async def test_api_registered_with_serializable_tools(
    hass: HomeAssistant, loaded_entry
) -> None:
    instance = await llm.async_get_api(hass, DOMAIN, ctx())
    assert [tool.name for tool in instance.tools] == [
        "list_signs",
        "get_payload_guide",
        "show_on_sign",
    ]
    schemas = {
        tool.name: to_openapi(
            tool.parameters, custom_serializer=instance.custom_serializer
        )
        for tool in instance.tools
    }
    json.dumps(schemas)
    show = schemas["show_on_sign"]
    assert show["required"] == ["sign"]
    assert show["properties"]["payload"]["type"] == "array"
    assert show["properties"]["payload"]["items"]["type"] == "object"
    assert show["properties"]["text"]["type"] == "string"
    assert list(show["properties"]["rotate"]["enum"]) == [0, 90, 180, 270]
    assert show["properties"]["dry_run"]["default"] is False
    assert show["properties"]["wait"]["default"] is True
    # Nothing that configures the sign (or reads local files) is a tool argument.
    assert set(show["properties"]) == {
        "sign",
        "payload",
        "text",
        "color",
        "speed",
        "effect",
        "rotate",
        "background",
        "dry_run",
        "wait",
    }


async def test_dangerous_services_are_not_exposed(
    hass: HomeAssistant, loaded_entry
) -> None:
    instance = await llm.async_get_api(hass, DOMAIN, ctx())
    names = {tool.name for tool in instance.tools}
    for service in (
        "send_command",
        "send_jt",
        "set_music",
        "send_animation",
        "set_icon",
        "send_image",
        "send_text",
        "write",
    ):
        assert service not in names
    # No tool argument names a local file or a configuration change.
    arguments = {
        key
        for tool in instance.tools
        for key in tool.parameters.schema
        if isinstance(key, vol.Marker)
        for key in [str(key.schema)]
    }
    assert not arguments & {
        "image_path",
        "jt_path",
        "font",
        "command",
        "value",
        "brightness",
        "icon_id",
        "heights",
        "save_slot",
    }


async def test_tools_name_their_integration(
    hass: HomeAssistant, loaded_entry, caplog: pytest.LogCaptureFixture
) -> None:
    instance = await llm.async_get_api(hass, DOMAIN, ctx())
    assert {
        type(tool).__name__: vars(type(tool)).get("integration")
        for tool in instance.tools
    } == {
        "ListSignsTool": DOMAIN,
        "PayloadGuideTool": DOMAIN,
        "ShowOnSignTool": DOMAIN,
    }
    assert "without an integration" not in caplog.text


@pytest.mark.skipif(
    not hasattr(llm, "ToolAnnotations"), reason="this Home Assistant has no annotations"
)
async def test_read_only_annotations(hass: HomeAssistant, loaded_entry) -> None:
    instance = await llm.async_get_api(hass, DOMAIN, ctx())
    by_name = {tool.name: tool.annotations for tool in instance.tools}
    assert by_name["list_signs"].read_only
    assert by_name["get_payload_guide"].read_only
    show = by_name["show_on_sign"]
    assert not show.read_only
    assert not show.destructive


@pytest.mark.skipif(
    not hasattr(llm, "ToolResult"), reason="this Home Assistant has no ToolResult"
)
async def test_tools_return_the_real_tool_result(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    result = await raw_call(hass, ctx(hass_admin_user), "list_signs", {})
    assert isinstance(result, llm.ToolResult)
    assert "signs" in result.data


async def test_tools_return_tool_result_when_home_assistant_has_it(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "_ToolResult", FakeToolResult)
    context = ctx(hass_admin_user)
    for tool, args in (
        ("list_signs", {}),
        ("get_payload_guide", {}),
        (
            "show_on_sign",
            {"sign": COOLLED_ADDRESS, "payload": PAYLOAD, "dry_run": True},
        ),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, FakeToolResult)
        assert isinstance(result.data, dict)


async def test_tools_return_a_plain_dict_without_tool_result(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "_ToolResult", None)
    context = ctx(hass_admin_user)
    for tool, args in (
        ("list_signs", {}),
        ("get_payload_guide", {}),
        (
            "show_on_sign",
            {"sign": COOLLED_ADDRESS, "payload": PAYLOAD, "dry_run": True},
        ),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, dict)


def test_annotations_are_optional(monkeypatch) -> None:
    """Releases without llm.ToolAnnotations import the module with none."""
    import importlib

    class Bare:
        """An llm helper namespace without ToolAnnotations / ToolResult."""

        def __getattr__(self, name):
            if name in ("ToolAnnotations", "ToolResult"):
                raise AttributeError(name)
            return getattr(llm, name)

    real_getattr = getattr
    monkeypatch.setattr(
        "builtins.getattr",
        lambda obj, name, *default: (
            default[0]
            if obj is llm and name in ("ToolAnnotations", "ToolResult") and default
            else real_getattr(obj, name, *default)
        ),
    )
    module = importlib.reload(llm_api)
    try:
        assert module._READ_ONLY_ANNOTATIONS is None
        assert module._WRITE_ANNOTATIONS is None
        assert module._ToolResult is None
        assert module._tool_result({"a": 1}) == {"a": 1}
        assert not hasattr(module.ListSignsTool, "annotations") or (
            module.ListSignsTool.annotations is llm.Tool.annotations
        )
    finally:
        monkeypatch.undo()
        importlib.reload(llm_api)


async def test_api_works_without_the_public_selector_serializer(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    """2025.1 has only a private serializer: the API must not ask for the public one."""
    monkeypatch.delattr(llm, "selector_serializer", raising=False)
    instance = await llm.async_get_api(hass, DOMAIN, ctx(hass_admin_user))
    assert instance.custom_serializer is None
    assert "signs" in await call(hass, hass_admin_user, "list_signs")


# -- admin -------------------------------------------------------------------


@pytest.mark.parametrize(
    "who", ["no_context", "no_user", "read_only", "inactive_admin"]
)
async def test_tools_require_an_admin(
    hass: HomeAssistant, loaded_entry, hass_read_only_user, who: str
) -> None:
    llm_context = ctx()
    if who == "no_context":
        llm_context.context = None
    elif who == "read_only":
        llm_context = ctx(hass_read_only_user)
    elif who == "inactive_admin":
        user = await hass.auth.async_create_user("gone", group_ids=["system-admin"])
        await hass.auth.async_update_user(user, is_active=False)
        llm_context = ctx(user)
    for tool in ("list_signs", "get_payload_guide", "show_on_sign"):
        args = (
            {"sign": COOLLED_ADDRESS, "payload": PAYLOAD}
            if tool == "show_on_sign"
            else {}
        )
        with pytest.raises(HomeAssistantError, match="administrators only"):
            await call_with(hass, llm_context, tool, args)


async def test_description_lists_signs_for_admin_only(
    hass: HomeAssistant, loaded_entry, hass_admin_user, hass_read_only_user
) -> None:
    def show(instance):
        return next(t for t in instance.tools if t.name == "show_on_sign").description

    admin = await llm.async_get_api(hass, DOMAIN, ctx(hass_admin_user))
    assert f"{COOLLED_ADDRESS}) 48x12" in show(admin)
    other = await llm.async_get_api(hass, DOMAIN, ctx(hass_read_only_user))
    assert COOLLED_ADDRESS not in show(other)
    anonymous = await llm.async_get_api(hass, DOMAIN, ctx())
    assert COOLLED_ADDRESS not in show(anonymous)
    assert "Signs:" not in show(anonymous)


async def test_description_caps_the_sign_list_and_survives_a_broken_sign(
    hass: HomeAssistant, loaded_entry, ipixel_sized, monkeypatch
) -> None:
    assert llm_api._sign_summary(hass).startswith("Signs: ")
    monkeypatch.setattr(llm_api, "MAX_SUMMARY_SIGNS", 1)
    assert "1 more: call list_signs" in llm_api._sign_summary(hass)
    monkeypatch.setattr(llm_api, "MAX_SUMMARY_SIGNS", 20)

    def boom(*args):
        raise RuntimeError("broken")

    monkeypatch.setattr(llm_api, "sign_info", boom)
    assert llm_api._sign_summary(hass) == ""


# -- list_signs ----------------------------------------------------------------


async def test_list_signs(
    hass: HomeAssistant, loaded_entry, hass_admin_user, advertisement
) -> None:
    result = await call(hass, hass_admin_user, "list_signs")
    (sign,) = result["signs"]
    assert sign["address"] == COOLLED_ADDRESS
    assert sign["device_id"] == runtime_of(hass, loaded_entry)["device_id"]
    assert sign["driver"] == "coolled"
    assert sign["width"] == 48 and sign["height"] == 12
    assert sign["ready"] is True
    assert sign["available"] is True
    assert sign["color_mode"] == "mono"
    assert sign["palette"] == ["black", "white"]
    assert sign["text"]["speed_and_effect"] is False
    assert sign["text"]["max_chars"] == llm_api.MAX_TEXT_CHARS
    json.dumps(result)

    assert (await call(hass, hass_admin_user, "list_signs", query="nomatch"))[
        "signs"
    ] == []
    assert (
        len(
            (
                await call(
                    hass, hass_admin_user, "list_signs", query=COOLLED_ADDRESS[:5]
                )
            )["signs"]
        )
        == 1
    )


async def test_list_signs_reports_color_palette_state_and_errors(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, entity_id
) -> None:
    device = runtime_of(hass, loaded_entry)["data"].device
    device.color_type = 2  # colorful
    hass.states.async_set(entity_id("light", "display"), "on", {"brightness": 200})
    transport.fail_connect = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "send_command",
            {
                "device_id": runtime_of(hass, loaded_entry)["device_id"],
                "command": "turn_on",
            },
            blocking=True,
        )
    (sign,) = (await call(hass, hass_admin_user, "list_signs"))["signs"]
    assert sign["color_mode"] == "color"
    assert sign["palette"] == [
        "black",
        "white",
        "red",
        "yellow",
        "green",
        "cyan",
        "blue",
        "purple",
        "orange",
        "pink",
        "lime",
    ]
    assert sign["power"] == "on" and sign["brightness"] == 200
    assert sign["last_write"]["success"] is False
    assert sign["last_error"]


async def test_list_signs_for_a_sign_that_has_not_reported_its_size(
    hass: HomeAssistant, loaded_ipixel_entry, hass_admin_user
) -> None:
    (sign,) = (await call(hass, hass_admin_user, "list_signs"))["signs"]
    assert sign["driver"] == "ipixel_color"
    assert sign["ready"] is False
    assert "width" not in sign and "note" in sign
    with pytest.raises(HomeAssistantError, match="size is not known yet"):
        await call(
            hass, hass_admin_user, "show_on_sign", sign=IPIXEL_ADDRESS, text="hi"
        )


async def test_list_signs_ipixel_text_options(
    hass: HomeAssistant, ipixel_sized, hass_admin_user
) -> None:
    (sign,) = (await call(hass, hass_admin_user, "list_signs"))["signs"]
    assert (sign["width"], sign["height"]) == (64, 16)
    assert sign["color_mode"] == "color"
    assert sign["text"]["speed_and_effect"] is True
    assert sign["text"]["effect_range"] == [0, 7]


async def test_list_signs_names_every_loaded_sign(
    hass: HomeAssistant, loaded_entry, ipixel_sized, hass_admin_user
) -> None:
    signs = (await call(hass, hass_admin_user, "list_signs"))["signs"]
    assert {sign["address"] for sign in signs} == {COOLLED_ADDRESS, IPIXEL_ADDRESS}


async def test_resolve_sign(
    hass: HomeAssistant, loaded_entry, ipixel_sized, enable_bluetooth
) -> None:
    runtime = runtime_of(hass, loaded_entry)
    by_address = llm_api.resolve_sign(hass, "aa-bb-cc-dd-ee-ff")
    assert by_address.address == COOLLED_ADDRESS
    assert llm_api.resolve_sign(hass, runtime["device_id"]).address == COOLLED_ADDRESS
    assert llm_api.resolve_sign(hass, "coolled_1248").address == COOLLED_ADDRESS
    with pytest.raises(HomeAssistantError, match="several signs"):
        llm_api.resolve_sign(hass, "led")
    with pytest.raises(HomeAssistantError, match="Available signs"):
        llm_api.resolve_sign(hass, "nothing")


# -- guide ---------------------------------------------------------------------


async def test_payload_guide(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    assert any("Galmuri11" in rule for rule in guide["rules"])
    assert "Galmuri14.ttf" in guide["fonts"] and "Galmuri11.ttf" in guide["fonts"]
    assert guide["default_font"] == "Galmuri14.ttf"
    assert any(line.startswith("text: ") for line in guide["elements"])
    assert "plot" not in guide["all_types"] and "text" in guide["all_types"]
    assert not any(line.startswith("plot:") for line in guide["elements"])
    json.dumps(guide)

    text = await call(hass, hass_admin_user, "get_payload_guide", element="text")
    assert text["type"] == "text"
    assert any(item["name"] == "size" for item in text["fields"])
    with pytest.raises(HomeAssistantError, match="disallowed element type"):
        await call(hass, hass_admin_user, "get_payload_guide", element="plot")


def test_guide_keys_exist_in_imagespec() -> None:
    from imagespec.registry import get_spec

    for name, keys in llm_api._GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        assert spec is not None, name
        for key in keys:
            assert spec.field(key) is not None, (name, key)


# -- dry run -------------------------------------------------------------------


async def test_dry_run_returns_a_scaled_preview_and_sends_nothing(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport: BleakTransport
) -> None:
    transport.clear()
    calls = transport.connect_calls
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=PAYLOAD,
        dry_run=True,
    )
    assert result["status"] == "preview"
    assert result["canvas"] == {"width": 48, "height": 12}
    assert "note" in result
    image = png_of(result["preview_image"])
    # Whole-pixel scale: 48x12 fits 640x320 at 13x.
    assert image.size == (48 * 13, 12 * 13)
    assert image.getpixel((2 * 13, 2 * 13)) == (255, 255, 255)
    assert image.getpixel((30 * 13, 8 * 13)) == (0, 0, 0)
    assert transport.writes == [] and transport.connect_calls == calls
    # The sign's preview image entity shows the render; the rate limit is untouched.
    assert runtime_of(hass, loaded_entry)["preview_coordinator"].data
    assert loaded_entry.entry_id not in hass.data.get(_WRITES, {})
    assert loaded_entry.entry_id in hass.data[_DRY_RUNS]


async def test_render_follows_the_sign_palette(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    """A single-color sign snaps red to off (black), a color one keeps it."""
    red = [{**PAYLOAD[0], "fill": "red"}]
    base = {"sign": COOLLED_ADDRESS, "payload": red, "dry_run": True}
    mono = png_of(
        (await call(hass, hass_admin_user, "show_on_sign", **base))["preview_image"]
    )
    assert {color for _, color in mono.convert("RGB").getcolors()} == {(0, 0, 0)}
    runtime_of(hass, loaded_entry)["data"].device.color_type = 2
    colorful = png_of(
        (await call(hass, hass_admin_user, "show_on_sign", **base))["preview_image"]
    )
    assert (255, 0, 0) in {color for _, color in colorful.convert("RGB").getcolors()}


async def test_render_uses_the_bundled_default_font_and_weather_icons(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    payload = [
        {"type": "text", "x": 0, "y": 0, "value": "Hi", "color": "white"},
        {"type": "icon", "x": 30, "y": 0, "value": "weather-partlycloudy", "size": 10},
    ]
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=payload,
        dry_run=True,
    )
    assert result["status"] == "preview"
    image = png_of(result["preview_image"]).convert("RGB")
    assert image.getbbox() is not None  # something was drawn


async def test_rotate_swaps_the_canvas_the_payload_is_checked_against(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    from custom_components.ble_led_sign import untrusted_render

    canvases = []
    real = untrusted_render.validate_untrusted_payload

    def spy(payload, decode, canvas, policy):
        canvases.append(canvas)
        return real(payload, decode, canvas, policy)

    monkeypatch.setattr(untrusted_render, "validate_untrusted_payload", spy)
    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD, "dry_run": True}
    plain = await call(hass, hass_admin_user, "show_on_sign", **base)
    rotated = await call(hass, hass_admin_user, "show_on_sign", rotate=90, **base)
    assert canvases[0] == (48, 12) and canvases[-1] == (12, 48)
    # rotate_mode "canvas": the output stays the panel's size.
    assert png_of(plain["preview_image"]).size == png_of(rotated["preview_image"]).size
    assert png_of(rotated["preview_image"]).size == (48 * 13, 12 * 13)
    assert untrusted_render.canvas_of(48, 12, 270) == (12, 48)
    assert untrusted_render.canvas_of(48, 12, 180) == (48, 12)


async def test_preview_size_cap(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MAX_PREVIEW_DATA_URL", 50)
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=PAYLOAD,
        dry_run=True,
    )
    assert result["status"] == "preview"
    assert "preview_image" not in result
    assert "too large" in result["warnings"][0]


def test_preview_is_scaled_in_whole_pixels_and_capped() -> None:
    wide = llm_api._preview_data_url(Image.new("RGB", (448, 32)))
    assert png_of(wide).size == (448, 32)  # already as wide as the box allows
    tiny = llm_api._preview_data_url(Image.new("RGB", (2, 2)))
    assert png_of(tiny).size == (32, 32)  # at most 16x
    assert len(wide) <= llm_api.MAX_PREVIEW_DATA_URL


async def test_text_dry_run_checks_without_sending(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    transport.clear()
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        text="Hello",
        color="white",
        dry_run=True,
    )
    assert result["status"] == "preview"
    assert result["text_color"] == [255, 255, 255]
    assert "preview_image" not in result
    assert transport.writes == []


async def test_dry_runs_are_rate_limited_per_sign(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MIN_DRY_RUN_INTERVAL_S", 60.0)
    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD, "dry_run": True}
    assert (await call(hass, hass_admin_user, "show_on_sign", **base))[
        "status"
    ] == "preview"
    with pytest.raises(HomeAssistantError, match="Retry the dry run after"):
        await call(hass, hass_admin_user, "show_on_sign", **base)
    # A real write is not held up by a dry run.
    sent = await call(
        hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
    )
    assert sent["status"] == "written"


# -- argument checks (nothing may reach BLE) ---------------------------------------


async def test_payload_xor_text(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    for args in (
        {},
        {"payload": PAYLOAD, "text": "hi"},
    ):
        with pytest.raises(HomeAssistantError, match="exactly one of"):
            await call(
                hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, **args
            )
    with pytest.raises(HomeAssistantError, match="payload is empty"):
        await call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=[]
        )
    assert transport.connect_calls == 0


@pytest.mark.parametrize(
    ("payload", "match"),
    [
        ([{"type": "plot", "data": [], "x_start": 0, "y_start": 0}], "plot"),
        ([{"type": "no_such_element"}], ".+"),
        ([{"type": "text", "value": "x", "x": 0, "y": 0, "size": "big"}], ".+"),
        (
            [{"type": "dlimg", "x": 0, "y": 0, "url": "http://example.com/a.png"}],
            "https",
        ),
        (
            [{"type": "dlimg", "x": 0, "y": 0, "url": "/config/www/secret.png"}],
            "https",
        ),
        (
            [{"type": "dlimg", "x": 0, "y": 0, "url": "file:///etc/passwd"}],
            "https",
        ),
        (
            [{"type": "dlimg", "x": 0, "y": 0, "url": "https://127.0.0.1/a.png"}],
            ".+",
        ),
        (
            [
                {
                    "type": "dlimg",
                    "x": 0,
                    "y": 0,
                    "xsize": 8,
                    "ysize": 8,
                    "url": "data:image/png;base64,AAAA",
                }
            ],
            ".+",
        ),
        (
            [
                {
                    "type": "dlimg",
                    "x": 0,
                    "y": 0,
                    "url": "data:image/png;base64," + "A" * 8_000_000,
                }
            ],
            "over",
        ),
        (
            [
                {
                    "type": "rectangle",
                    "x_start": 0,
                    "y_start": 0,
                    "x_end": 100000,
                    "y_end": 5,
                }
            ],
            ".+",
        ),
    ],
)
async def test_bad_payloads_are_refused_before_ble(
    hass: HomeAssistant,
    loaded_entry,
    hass_admin_user,
    transport,
    payload,
    match,
) -> None:
    calls = transport.connect_calls
    with pytest.raises(HomeAssistantError, match=match):
        await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=COOLLED_ADDRESS,
            payload=payload,
        )
    assert transport.connect_calls == calls and transport.writes == []
    # Refused before a rate-limit slot was taken.
    assert loaded_entry.entry_id not in hass.data.get(_WRITES, {})


async def test_oversized_payload_is_refused(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    payload = [{"type": "text", "x": 0, "y": 0, "value": "x"} for _ in range(500)]
    with pytest.raises(HomeAssistantError, match="elements"):
        await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=COOLLED_ADDRESS,
            payload=payload,
        )


async def test_inline_image_inside_the_payload_is_accepted(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    payload = [
        {
            "type": "dlimg",
            "x": 0,
            "y": 0,
            "xsize": 4,
            "ysize": 4,
            "url": data_url(),
        }
    ]
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=payload,
        dry_run=True,
    )
    assert result["status"] == "preview"


async def test_unknown_key_is_a_warning(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=[{"type": "text", "x": 0, "y": 0, "value": "a", "colour": "red"}],
        dry_run=True,
    )
    assert result["status"] == "preview" and "colour" in result["warnings"][0]


async def test_background_must_be_a_sign_color(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    with pytest.raises(HomeAssistantError, match="not one of the sign's colors"):
        await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=COOLLED_ADDRESS,
            payload=PAYLOAD,
            background="chartreuse",
        )


@pytest.mark.parametrize(
    ("color_type", "background", "expected"),
    [
        (0, "off", (0, 0, 0)),
        (0, "on", (255, 255, 255)),
        (0, "Black", (0, 0, 0)),
        (2, "lime", (128, 255, 0)),
        (2, "magenta", (255, 0, 255)),
    ],
)
async def test_background_is_the_sign_color_it_names(
    hass: HomeAssistant, loaded_entry, hass_admin_user, color_type, background, expected
) -> None:
    """Sign color names are not CSS names: `off` must not light every LED."""
    runtime_of(hass, loaded_entry)["data"].device.color_type = color_type
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        payload=PAYLOAD,
        background=background,
        dry_run=True,
    )
    image = png_of(result["preview_image"]).convert("RGB")
    assert image.getpixel((image.width - 1, image.height - 1)) == expected


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({"text": "hi", "color": "#fff"}, "Unknown color"),
        ({"text": "   "}, "empty"),
        ({"text": "x" * 81}, "at most 80"),
        ({"text": "a\nb"}, "one line"),
        ({"text": "hi", "color": "chartreuse"}, "Unknown color"),
        ({"text": "hi", "color": "#zzz"}, "Unknown color"),
        ({"payload": PAYLOAD, "color": "red"}, "applies to `text` only"),
        ({"payload": PAYLOAD, "speed": 5}, "applies to `text` only"),
        ({"payload": PAYLOAD, "effect": 1}, "applies to `text` only"),
    ],
)
async def test_bad_text_arguments_are_refused(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, args, match
) -> None:
    with pytest.raises(HomeAssistantError, match=match):
        await call(hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, **args)
    assert transport.connect_calls == 0
    assert loaded_entry.entry_id not in hass.data.get(_WRITES, {})


@pytest.mark.parametrize(
    "args",
    [{"speed": 101}, {"speed": -1}, {"effect": 8}, {"rotate": 45}],
)
async def test_option_ranges_come_from_the_services(
    hass: HomeAssistant, loaded_entry, hass_admin_user, args
) -> None:
    with pytest.raises(vol.Invalid):
        await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=COOLLED_ADDRESS,
            text="hi",
            **args,
        )


async def test_ipixel_accepts_any_css_color_but_not_typos(
    hass: HomeAssistant, ipixel_sized, hass_admin_user
) -> None:
    ok = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=IPIXEL_ADDRESS,
        text="hi",
        color="#12ab34",
        dry_run=True,
    )
    assert ok["text_color"] == [0x12, 0xAB, 0x34]
    with pytest.raises(HomeAssistantError, match="Unknown color"):
        await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=IPIXEL_ADDRESS,
            text="hi",
            color="notacolor",
        )


# -- writes through the real drivers ------------------------------------------------


async def test_coolled_payload_write(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport: BleakTransport
) -> None:
    transport.clear()
    result = await call(
        hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
    )
    assert result["status"] == "written"
    assert result["canvas"] == {"width": 48, "height": 12}
    assert len(transport.writes) > 0
    assert hass.data[_WRITES][loaded_entry.entry_id]
    assert runtime_of(hass, loaded_entry)["image_coordinator"].data


async def test_coolled_text_write(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport: BleakTransport
) -> None:
    transport.clear()
    result = await call(
        hass,
        hass_admin_user,
        "show_on_sign",
        sign=COOLLED_ADDRESS,
        text="Hello",
        color="white",
        speed=10,
        effect=2,
    )
    assert result["status"] == "written"
    # CoolLED shows text with its own settings: speed and effect are ignored, said so.
    assert len(result["warnings"]) == 2
    assert all("ignored" in warning for warning in result["warnings"])
    assert len(transport.writes) > 0


IPIXEL_WRITER = "custom_components.ble_led_sign.drivers.ipixel_color.writer"


async def test_ipixel_payload_write(
    hass: HomeAssistant, ipixel_sized, hass_admin_user
) -> None:
    with patch(f"{IPIXEL_WRITER}.send_image", AsyncMock(return_value=True)) as sent:
        result = await call(
            hass, hass_admin_user, "show_on_sign", sign=IPIXEL_ADDRESS, payload=PAYLOAD
        )
    assert result["status"] == "written"
    assert result["canvas"] == {"width": 64, "height": 16}
    (args, kwargs) = sent.call_args
    assert args[2] == 15  # the write delay option
    assert args[3].size == (64, 16)
    assert runtime_of(hass, ipixel_sized)["image_coordinator"].data


async def test_ipixel_text_write_passes_effect_and_speed(
    hass: HomeAssistant, ipixel_sized, hass_admin_user
) -> None:
    with patch(f"{IPIXEL_WRITER}.send_text", AsyncMock(return_value=True)) as sent:
        result = await call(
            hass,
            hass_admin_user,
            "show_on_sign",
            sign=IPIXEL_ADDRESS,
            text="Hi",
            color="#ff0000",
            speed=40,
            effect=3,
        )
    assert result["status"] == "written" and "warnings" not in result
    (args, kwargs) = sent.call_args
    assert args[3] == "Hi"
    assert kwargs["text_color"] == (255, 0, 0)
    assert kwargs["speed"] == 40 and kwargs["animation"] == 3
    # Nothing from outside the allowed options reaches the driver.
    assert kwargs["font_path"] is None and kwargs["save_slot"] == 0
    assert kwargs["bg_color"] is None


async def test_ipixel_text_defaults_to_white(
    hass: HomeAssistant, ipixel_sized, hass_admin_user
) -> None:
    with patch(f"{IPIXEL_WRITER}.send_text", AsyncMock(return_value=True)) as sent:
        await call(
            hass, hass_admin_user, "show_on_sign", sign=IPIXEL_ADDRESS, text="Hi"
        )
    assert sent.call_args.kwargs["text_color"] == (255, 255, 255)


async def test_payload_write_goes_through_the_driver_with_the_default_threshold(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    with patch(
        "custom_components.ble_led_sign.services.send_image",
        AsyncMock(return_value=True),
    ) as sent:
        result = await call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    assert result["status"] == "written"
    (args, kwargs) = sent.call_args
    assert isinstance(args[4], Image.Image) and args[4].size == (48, 12)
    assert kwargs == {"threshold": 128, "invert": False}


# -- rate limit, refund, wait ---------------------------------------------------------


async def test_write_rate_limit_and_refund(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD}
    assert (await call(hass, hass_admin_user, "show_on_sign", **base))[
        "status"
    ] == "written"
    with pytest.raises(HomeAssistantError, match=r"retry after \d+ seconds"):
        await call(hass, hass_admin_user, "show_on_sign", **base)
    # Text counts against the same limit.
    with pytest.raises(HomeAssistantError, match="retry after"):
        await call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, text="hi"
        )
    # A dry run neither needs the slot nor gives it back.
    stamp = hass.data[_WRITES][loaded_entry.entry_id]
    await call(hass, hass_admin_user, "show_on_sign", dry_run=True, **base)
    assert hass.data[_WRITES][loaded_entry.entry_id] == stamp

    hass.data[_WRITES][loaded_entry.entry_id] -= 11
    assert (await call(hass, hass_admin_user, "show_on_sign", **base))[
        "status"
    ] == "written"


async def test_a_refused_write_gives_the_slot_back(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    """Nothing reached the sign (no route to it): the slot is returned."""
    from blesession import Unreachable

    def unreachable(*args, **kwargs):
        raise Unreachable("out of range")

    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD}
    with (
        patch("custom_components.ble_led_sign.ble.ble_device_or_raise", unreachable),
        pytest.raises(HomeAssistantError),
    ):
        await call(hass, hass_admin_user, "show_on_sign", **base)
    assert loaded_entry.entry_id not in hass.data[_WRITES]
    assert (await call(hass, hass_admin_user, "show_on_sign", **base))[
        "status"
    ] == "written"


async def test_a_write_that_reached_the_radio_and_failed_keeps_the_slot(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    transport.fail_connect = True
    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD}
    with pytest.raises(HomeAssistantError):
        await call(hass, hass_admin_user, "show_on_sign", **base)
    assert loaded_entry.entry_id in hass.data[_WRITES]
    with pytest.raises(HomeAssistantError, match="retry after"):
        await call(hass, hass_admin_user, "show_on_sign", **base)


async def test_unexpected_error_becomes_an_error_and_refunds(
    hass: HomeAssistant, loaded_entry, hass_admin_user
) -> None:
    async def boom(*args, **kwargs):
        raise UnicodeError("label too long")

    with (
        patch.object(llm_api, "render_untrusted", boom),
        pytest.raises(HomeAssistantError, match="UnicodeError"),
    ):
        await call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    assert loaded_entry.entry_id not in hass.data[_WRITES]


async def test_stale_refund_does_not_erase_a_newer_write(
    hass: HomeAssistant, loaded_entry
) -> None:
    writes = hass.data.setdefault(_WRITES, {})
    entry_id = loaded_entry.entry_id
    writes[entry_id] = 200.0  # a newer call's stamp
    llm_api.refund_write(hass, entry_id, 100.0, None)  # an older call gives back
    assert writes[entry_id] == 200.0
    llm_api.refund_write(hass, entry_id, None, 5.0)  # a dry run took nothing
    assert writes[entry_id] == 200.0
    llm_api.refund_write(hass, entry_id, 200.0, 50.0)
    assert writes[entry_id] == 50.0
    llm_api.refund_write(hass, entry_id, 50.0, None)
    assert entry_id not in writes


async def test_wait_timeout_and_background(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, monkeypatch
) -> None:
    release = asyncio.Event()
    real_render = llm_api.render_untrusted

    async def slow(*args, **kwargs):
        await release.wait()
        return await real_render(*args, **kwargs)

    monkeypatch.setattr(llm_api, "render_untrusted", slow)
    monkeypatch.setattr(llm_api, "WAIT_TIMEOUT_S", 0.05)
    base = {"sign": COOLLED_ADDRESS, "payload": PAYLOAD}
    result = await call(hass, hass_admin_user, "show_on_sign", **base)
    assert result["status"] == "in_progress" and "note" in result
    release.set()
    runtime = runtime_of(hass, loaded_entry)
    await settle(hass, lambda: runtime["reports"].last is not None)
    assert runtime["reports"].last["success"] is True

    # wait=False answers at once; the write still runs.
    hass.data[_WRITES][loaded_entry.entry_id] -= 11
    transport.clear()
    result = await call(hass, hass_admin_user, "show_on_sign", wait=False, **base)
    assert result["status"] == "in_progress"
    await settle(hass, lambda: len(transport.writes) > 0)


# -- the sign changes while the write waits -------------------------------------------


async def _hold_render(monkeypatch):
    """Make the sandbox render wait for the test, then run normally."""
    release = asyncio.Event()
    real_render = llm_api.render_untrusted

    async def slow(*args, **kwargs):
        await release.wait()
        return await real_render(*args, **kwargs)

    monkeypatch.setattr(llm_api, "render_untrusted", slow)
    return release


async def test_entry_unloaded_while_the_write_waits(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, monkeypatch
) -> None:
    release = await _hold_render(monkeypatch)
    transport.clear()
    waiting = asyncio.ensure_future(
        call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    )
    await asyncio.sleep(0.05)
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    release.set()
    with pytest.raises(HomeAssistantError, match="reloaded or removed"):
        await waiting
    assert transport.writes == []
    # Nothing was sent: the slot is back.
    assert loaded_entry.entry_id not in hass.data[_WRITES]


async def test_entry_reloaded_while_the_write_waits(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, monkeypatch
) -> None:
    release = await _hold_render(monkeypatch)
    transport.clear()
    waiting = asyncio.ensure_future(
        call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    )
    await asyncio.sleep(0.05)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert loaded_entry.state is ConfigEntryState.LOADED
    release.set()
    with pytest.raises(HomeAssistantError, match="reloaded or removed"):
        await waiting
    assert transport.writes == []
    assert loaded_entry.entry_id not in hass.data[_WRITES]


async def test_entry_gone_after_the_lock_wait_is_caught_before_sending(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    """The check runs inside the BLE session, after the radio lock was acquired."""
    lock = hass.data[DOMAIN]["lock"]
    await lock.acquire()
    transport.clear()
    waiting = asyncio.ensure_future(
        call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    )
    await asyncio.sleep(0.5)  # rendered, now queued behind the lock
    runtime = runtime_of(hass, loaded_entry)
    # The sign is replaced without the queued task being cancelled.
    runtime["session_tasks"].clear()
    hass.data[DOMAIN][loaded_entry.entry_id] = dict(runtime)
    lock.release()
    with pytest.raises(HomeAssistantError, match="reloaded or removed"):
        await waiting
    assert transport.writes == []
    assert loaded_entry.entry_id not in hass.data[_WRITES]


async def test_resolution_change_while_waiting_is_refused(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport, monkeypatch
) -> None:
    release = await _hold_render(monkeypatch)
    transport.clear()
    waiting = asyncio.ensure_future(
        call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    )
    await asyncio.sleep(0.05)
    runtime_of(hass, loaded_entry)["data"].device.columns = 96
    release.set()
    with pytest.raises(HomeAssistantError, match="resolution changed"):
        await waiting
    assert transport.writes == []
    assert loaded_entry.entry_id not in hass.data[_WRITES]


async def test_text_write_rechecks_the_sign_too(
    hass: HomeAssistant, loaded_entry, hass_admin_user, transport
) -> None:
    lock = hass.data[DOMAIN]["lock"]
    await lock.acquire()
    transport.clear()
    waiting = asyncio.ensure_future(
        call(hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, text="hi")
    )
    await asyncio.sleep(0.1)
    runtime_of(hass, loaded_entry)["data"].device.rows = 16
    lock.release()
    with pytest.raises(HomeAssistantError, match="resolution changed"):
        await waiting
    assert transport.writes == []


async def test_cancelled_write_answers_with_an_error(
    hass: HomeAssistant, loaded_entry, hass_admin_user, monkeypatch
) -> None:
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(llm_api, "render_untrusted", cancelled)
    with pytest.raises(HomeAssistantError, match="cancelled"):
        await call(
            hass, hass_admin_user, "show_on_sign", sign=COOLLED_ADDRESS, payload=PAYLOAD
        )
    assert loaded_entry.entry_id not in hass.data[_WRITES]


# -- Sandbox glue -----------------------------------------------------------------------


def test_policy_drops_plot_and_names_the_integration() -> None:
    from custom_components.ble_led_sign.untrusted_render import POLICY

    assert POLICY.user_agent == "HomeAssistant-ble_led_sign"
    assert "plot" not in POLICY.allowed_types
    assert "text" in POLICY.allowed_types and "dlimg" in POLICY.allowed_types


async def test_sandbox_uses_the_integration_fonts(hass: HomeAssistant) -> None:
    from custom_components.ble_led_sign.untrusted_render import (
        font_dirs,
        get_sandbox,
    )

    sandbox = get_sandbox(hass)
    assert get_sandbox(hass) is sandbox
    assert sandbox.default_font == "Galmuri14.ttf"
    assert any(path.endswith("fonts/galmuri") for path in font_dirs(hass))
    assert font_dirs(hass)[-1].endswith("www/fonts")


async def test_render_errors_become_home_assistant_errors(hass: HomeAssistant) -> None:
    from imagespec import RenderError

    from custom_components.ble_led_sign import untrusted_render

    async def broken(*args, **kwargs):
        raise RenderError("worker died")

    with (
        patch.object(untrusted_render.get_sandbox(hass), "render", broken),
        pytest.raises(HomeAssistantError, match="worker died"),
    ):
        await untrusted_render.render_untrusted(hass, 0, PAYLOAD, 48, 12)
