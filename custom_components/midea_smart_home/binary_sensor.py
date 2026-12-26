import json
import logging
from datetime import timedelta

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorDeviceClass,
)
from homeassistant.const import EntityCategory, Platform
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .const import DOMAIN
from .coordinator import MideaCoordinator
from .entity import MideaBaseEntity, iter_midea_device_configs
from .midea_lib.app_stats import async_fetch_room_ai

_LOGGER = logging.getLogger(__name__)

MAX_ATTRIBUTES_BYTES = 16000

async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensor entities for Midea devices."""
    entities = []
    room_devices = {}

    for coordinator, device_id, device_type, sn, sn8, device_name, model, device_mapping in iter_midea_device_configs(hass, entry):
        if sn8 in ("22396963", "22396965", "22396969"):
            runtime = hass.data[DOMAIN][entry.entry_id][str(device_id)]
            if cloud := runtime.get("room_cloud"):
                room_devices.setdefault(cloud, []).append(device_id)

        entities.append(
            MideaDeviceStatusSensorEntity(
                coordinator, device_id, device_type, sn, sn8, device_name, model
            )
        )
        entities_config = device_mapping.get("entities", {})
        binary_sensor_config = entities_config.get(Platform.BINARY_SENSOR, {})

        if binary_sensor_config:
            for sensor_id, config in binary_sensor_config.items():
                device_class = config.get("device_class")
                rationale = config.get("rationale", [])
                entities.append(
                    MideaBinarySensorEntity(
                        coordinator, device_id, device_type, sn, sn8, device_name,
                        sensor_id, device_class, rationale, model, config
                    )
                )

    async_add_entities(entities)

    # Room settings are shared by every indoor unit in the same Meiju room.
    rooms = set()
    for cloud, device_ids in room_devices.items():
        appliances = await cloud.list_appliances(home_id=None)
        if appliances is None:
            _LOGGER.warning("Could not read Meiju rooms for AI climate status")
            continue
        for device_id in device_ids:
            info = appliances.get(device_id)
            if not info or not info.get("home_id") or not info.get("room_id") or not info.get("room_name"):
                continue
            key = (info["home_id"], info["room_id"])
            if key in rooms:
                continue
            rooms.add(key)
            async_add_entities([
                MideaRoomAiSensor(hass, entry, cloud, *key, info["room_name"])
            ])


class MideaRoomAiSensor(CoordinatorEntity, BinarySensorEntity):
    """Report the shared AI climate setting for a Meiju room."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "ai_climate_room"
    _attr_icon = "mdi:home-thermometer"

    def __init__(self, hass, entry, cloud, home_id, room_id, room_name):
        async def update():
            return await async_fetch_room_ai(cloud, home_id, room_id)

        self._attr_unique_id = f"{DOMAIN}_{home_id}_{room_id}_ai_climate"
        self._attr_translation_placeholders = {"room": room_name}
        coordinator = DataUpdateCoordinator(
            hass, _LOGGER, config_entry=entry,
            name=f"Meiju AI climate ({room_name})",
            update_method=update, update_interval=timedelta(minutes=5),
        )
        super().__init__(coordinator)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        await self.coordinator.async_refresh()

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data


class MideaDeviceStatusSensorEntity(MideaBaseEntity, BinarySensorEntity):
    """Device status binary sensor showing connectivity and all device attributes."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_translation_key = "device_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: MideaCoordinator,
        device_id: int,
        device_type: str,
        sn: str,
        sn8: str,
        device_name: str,
        model: str = None,
    ):
        super().__init__(
            coordinator, device_id, device_type, sn, sn8, device_name, "device_status", model,
            platform_name="binary_sensor"
        )

    @property
    def is_on(self) -> bool:
        """Return if the device is connected."""
        return self.coordinator.last_update_success

    @property
    def icon(self) -> str:
        """Return the icon."""
        if self.is_on:
            return "mdi:devices"
        return "mdi:devices-off"

    @property
    def extra_state_attributes(self) -> dict:
        """Return extra state attributes with all device data."""
        data = self.coordinator.data or {}
        device_type_int = int(self._device_type, 16) if isinstance(self._device_type, str) else 0
        device_type_str = f"T0x{device_type_int:02X}" if device_type_int else self._device_type
        base_attrs = {
            "device_id": str(self._device_id),
            "sn": self._sn,
            "sn8": self._sn8,
            "model": self._model,
            "device_type": device_type_str,
        }

        other_attrs = {}
        for key, value in data.items():
            if value is None:
                continue
            if isinstance(value, (str, int, float, bool)):
                other_attrs[key] = value
            elif isinstance(value, dict):
                for sub_key, sub_value in value.items():
                    if sub_value is not None and isinstance(sub_value, (str, int, float, bool)):
                        other_attrs[f"{key}_{sub_key}"] = sub_value

        # Fast path: add all attributes and validate the total size with a
        # single json.dumps. Only when the limit is exceeded do we fall back
        # to the original per-pair measurement, avoiding N+1 serializations
        # on the common (under-limit) path.
        attributes = dict(base_attrs)
        for key in sorted(other_attrs.keys()):
            attributes[key] = other_attrs[key]
        if len(json.dumps(attributes, default=str)) <= MAX_ATTRIBUTES_BYTES:
            return attributes

        # Over the limit: rebuild incrementally, measuring each pair so we
        # stop as soon as adding the next key would exceed the cap.
        attributes = dict(base_attrs)
        current_size = len(json.dumps(attributes, default=str))
        for key in sorted(other_attrs.keys()):
            pair_size = len(json.dumps({key: other_attrs[key]}, default=str))
            if current_size + pair_size > MAX_ATTRIBUTES_BYTES:
                break
            attributes[key] = other_attrs[key]
            current_size += pair_size

        return attributes


class MideaBinarySensorEntity(MideaBaseEntity, BinarySensorEntity):
    def __init__(
        self,
        coordinator: MideaCoordinator,
        device_id: int,
        device_type: str,
        sn: str,
        sn8: str,
        device_name: str,
        sensor_id: str,
        device_class: str = None,
        rationale: list = None,
        model: str = None,
        config: dict = None,
    ):
        super().__init__(
            coordinator, device_id, device_type, sn, sn8, device_name, sensor_id, model,
            platform_name="binary_sensor", config=config or {}
        )
        self._sensor_id = sensor_id
        self._rationale = rationale or []
        if device_class:
            try:
                self._attr_device_class = BinarySensorDeviceClass(device_class)
            except ValueError:
                pass

    @property
    def is_on(self) -> bool | None:
        """Return if the binary sensor is on."""
        if not self.available:
            return False

        data = self.coordinator.data or {}
        value = data.get(self._sensor_id)

        if self._rationale and len(self._rationale) == 2:
            try:
                return bool(self._rationale.index(value))
            except ValueError:
                pass

        if isinstance(value, bool):
            return value
        return value == 1 or value == "1" or value == "on" or value == "true" or value == "yes"
