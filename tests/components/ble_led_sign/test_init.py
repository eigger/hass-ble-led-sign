"""Test component setup, unload, and reload lifecycles."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ble_led_sign.const import DOMAIN
from custom_components.ble_led_sign.services import (
    ADMIN_SERVICE_NAMES,
    SERVICE_NAMES,
)


async def test_setup_and_unload(
    hass: HomeAssistant, loaded_entry: MockConfigEntry
) -> None:
    """Test full setup, registry population, and clean unload."""
    assert loaded_entry.state is ConfigEntryState.LOADED
    assert loaded_entry.entry_id in hass.data[DOMAIN]

    # Check services are registered
    for service_name in SERVICE_NAMES:
        assert hass.services.has_service(DOMAIN, service_name)

    # Check entity registry has entries
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, loaded_entry.entry_id)
    assert len(entries) > 0

    # Unload entry
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
    assert loaded_entry.entry_id not in hass.data.get(DOMAIN, {})

    # Since all entries unloaded, services should be removed
    for service_name in SERVICE_NAMES:
        assert not hass.services.has_service(DOMAIN, service_name)


async def test_reload_entry(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """Test reloading the config entry."""
    assert loaded_entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert loaded_entry.entry_id in hass.data[DOMAIN]


async def test_failed_platform_setup_rolls_back(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    advertisement: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test platform setup failure rolls back cleanly."""

    async def fail_forward(*_args, **_kwargs):
        raise RuntimeError("simulated platform load failure")

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", fail_forward)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert not hass.services.has_service(DOMAIN, "write")
    assert not hass.services.has_service(DOMAIN, "send_text")
    assert not hass.services.has_service(DOMAIN, "send_command")


async def test_multi_entry_service_cleanup(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    loaded_ipixel_entry: MockConfigEntry,
) -> None:
    """Test that services remain when one entry is unloaded and removed when both are."""
    assert hass.services.has_service(DOMAIN, "write")

    # Unload first entry
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()

    # Second entry is still loaded, services must remain
    assert hass.services.has_service(DOMAIN, "write")

    # Unload second entry
    assert await hass.config_entries.async_unload(loaded_ipixel_entry.entry_id)
    await hass.async_block_till_done()

    # Now all services should be removed
    for service_name in SERVICE_NAMES:
        assert not hass.services.has_service(DOMAIN, service_name)


@pytest.mark.parametrize("service_name", ADMIN_SERVICE_NAMES)
async def test_file_services_reject_non_admin(
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    hass_read_only_user,
    service_name: str,
) -> None:
    """Services that read caller-supplied paths are admin only."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            service_name,
            {},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_signs_work_when_the_llm_helper_cannot_be_imported(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    transport,
    advertisement,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Older releases need the conversation integration's hassil for the llm helper:
    without it the AI tools are skipped and everything else still loads."""
    import importlib
    from unittest.mock import patch

    real_import = importlib.import_module

    def import_module(name, *args, **kwargs):
        if name == "custom_components.ble_led_sign.llm_api":
            raise ImportError("No module named 'hassil'")
        return real_import(name, *args, **kwargs)

    with patch("importlib.import_module", import_module):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    for service_name in SERVICE_NAMES:
        assert hass.services.has_service(DOMAIN, service_name)
    assert "AI agent tools are unavailable" in caplog.text
    try:
        from homeassistant.helpers import llm
    except ImportError:  # the very release this test is about
        return
    assert DOMAIN not in {api.id for api in llm.async_get_apis(hass)}
