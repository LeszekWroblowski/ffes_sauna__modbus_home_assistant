"""Tests for FFESSaunaClimate HA 2026.11+ native temperature property compatibility."""
from __future__ import annotations

import importlib
from pathlib import Path
import sys
import types
from typing import Any
import unittest
from unittest.mock import patch


def _load_climate_module(supports_native_props: bool, pkg_suffix: str):
    """Load climate.py with a ClimateEntity stub matching either HA 2026.11+ or older HA."""
    climate_mod_stub = types.ModuleType("homeassistant.components.climate")

    class ClimateEntityStub:
        pass

    if supports_native_props:
        ClimateEntityStub.native_temperature_unit = None

    class ClimateEntityFeature:
        TARGET_TEMPERATURE = 1
        TURN_OFF = 2
        TURN_ON = 4

    class HVACAction:
        HEATING = "heating"
        IDLE = "idle"
        OFF = "off"

    class HVACMode:
        OFF = "off"
        HEAT = "heat"

    climate_mod_stub.ClimateEntity = ClimateEntityStub
    climate_mod_stub.ClimateEntityFeature = ClimateEntityFeature
    climate_mod_stub.HVACAction = HVACAction
    climate_mod_stub.HVACMode = HVACMode

    const_stub = types.ModuleType("homeassistant.const")
    const_stub.ATTR_TEMPERATURE = "temperature"

    class UnitOfTemperature:
        CELSIUS = "°C"

    const_stub.UnitOfTemperature = UnitOfTemperature

    coord_stub_mod = types.ModuleType("homeassistant.helpers.update_coordinator")

    class CoordinatorEntityStub:
        def __class_getitem__(cls, item: Any) -> type:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

    class DataUpdateCoordinatorStub:
        def __class_getitem__(cls, item: Any) -> type:
            return cls

    coord_stub_mod.CoordinatorEntity = CoordinatorEntityStub
    coord_stub_mod.DataUpdateCoordinator = DataUpdateCoordinatorStub
    coord_stub_mod.UpdateFailed = Exception

    stubs = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.components": types.ModuleType("homeassistant.components"),
        "homeassistant.components.climate": climate_mod_stub,
        "homeassistant.config_entries": types.ModuleType("homeassistant.config_entries"),
        "homeassistant.const": const_stub,
        "homeassistant.core": types.ModuleType("homeassistant.core"),
        "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
        "homeassistant.helpers.entity_platform": types.ModuleType(
            "homeassistant.helpers.entity_platform"
        ),
        "homeassistant.helpers.update_coordinator": coord_stub_mod,
    }
    stubs["homeassistant.config_entries"].ConfigEntry = object
    stubs["homeassistant.core"].HomeAssistant = object
    stubs["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object

    package_name = f"_ffes_climate_test_{pkg_suffix}"
    package = types.ModuleType(package_name)
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "ffes_sauna")
    ]
    sys.modules[package_name] = package
    with patch.dict(sys.modules, stubs):
        return importlib.import_module(f"{package_name}.climate")


class _DummyCoordinator:
    def __init__(self) -> None:
        self.data = {
            "temperature_actual": 45,
            "temperature_set": 85,
            "software_version": 12,
        }
        self.last_update_success = True


class _DummyEntry:
    entry_id = "entry_1"
    data = {"name": "FFES Sauna"}


class ClimateCompatibilityTests(unittest.TestCase):
    """Ensure climate entity uses native properties on HA 2026.11+ without breaking older HA."""

    def test_uses_native_properties_on_ha_2026_11_plus(self) -> None:
        mod = _load_climate_module(supports_native_props=True, pkg_suffix="native")
        cls = mod.FFESSaunaClimate
        entity = cls(_DummyCoordinator(), _DummyEntry())

        self.assertEqual(cls._attr_native_temperature_unit, "°C")
        self.assertEqual(entity.native_current_temperature, 45)
        self.assertEqual(entity.native_target_temperature, 85)

        self.assertNotIn("_attr_temperature_unit", cls.__dict__)
        self.assertNotIn("current_temperature", cls.__dict__)
        self.assertNotIn("target_temperature", cls.__dict__)

    def test_keeps_legacy_properties_on_older_ha(self) -> None:
        mod = _load_climate_module(supports_native_props=False, pkg_suffix="legacy")
        cls = mod.FFESSaunaClimate
        entity = cls(_DummyCoordinator(), _DummyEntry())

        self.assertEqual(cls._attr_temperature_unit, "°C")
        self.assertEqual(entity.current_temperature, 45)
        self.assertEqual(entity.target_temperature, 85)

        self.assertNotIn("_attr_native_temperature_unit", cls.__dict__)
        self.assertNotIn("native_current_temperature", cls.__dict__)
        self.assertNotIn("native_target_temperature", cls.__dict__)


if __name__ == "__main__":
    unittest.main()
