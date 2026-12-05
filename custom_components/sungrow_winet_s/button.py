"""Button platform for Sungrow WINET-S integration."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONNECTION_MODE_MODBUS, CONF_CONNECTION_MODE, DOMAIN
from .coordinator import SungrowDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

BUTTON_DESCRIPTIONS: tuple[ButtonEntityDescription, ...] = (
    ButtonEntityDescription(
        key="reboot_inverter",
        name="Reboot Inverter (Stop+Start)",
        icon="mdi:restart",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Sungrow buttons based on a config entry."""
    # Only available in Modbus mode
    if entry.data.get(CONF_CONNECTION_MODE, CONNECTION_MODE_MODBUS) != CONNECTION_MODE_MODBUS:
        return

    coordinator: SungrowDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        SungrowRebootButton(coordinator, description)
        for description in BUTTON_DESCRIPTIONS
    ]
    async_add_entities(entities)


class SungrowRebootButton(
    CoordinatorEntity[SungrowDataUpdateCoordinator], ButtonEntity
):
    """Button that performs a soft inverter restart (stop then start)."""

    entity_description: ButtonEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SungrowDataUpdateCoordinator,
        description: ButtonEntityDescription,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{description.key}"
        self._attr_device_info = coordinator.device_info

    async def async_press(self) -> None:
        """Handle the button press."""
        _LOGGER.info("User requested inverter reboot (stop+start)")
        success = await self.coordinator.async_reboot_inverter()
        if not success:
            _LOGGER.error("Inverter reboot command failed")
