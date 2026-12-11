"""The examples: every automation is one Home Assistant accepts, and every
entity they name is one the integration creates (or one of the few that come
from elsewhere, like the sun or a light). One of them runs on a started
integration."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_setup_component
import yaml

from custom_components.bticino_easykit.const import (
    CONF_LOCKS,
    CONF_PLANT_ID,
    CONF_PLANT_NAME,
    DOMAIN,
)
from custom_components.bticino_easykit.protocol.sip import build_response
from tests.conftest import LOCK_DOOR_ID, LOCK_GATE_ID, eventually, make_entry_data

EXAMPLES = Path(__file__).parent.parent / "examples"
# What the examples use that is not made by the integration.
OUTSIDE = {
    "light.outside_door": "the lamp at the door",
    "sun.sun": "the sun",
    "browser.wall_tablet": "Browser Mod",
}
# The actions of the examples that a stand-in answers for in the tests: those
# of the phone app and of Browser Mod, and the logbook, which needs the recorder.
STAND_INS = {
    "notify.mobile_app_my_phone": ("notify", "mobile_app_my_phone"),
    "browser_mod.popup": ("browser_mod", "popup"),
    "logbook.log": ("logbook", "log"),
}
AUTOMATION_FILES = [
    "automation-connection-lost.yaml",
    "automation-light-at-night.yaml",
    "automation-lock-opened.yaml",
    "automation-missed-call.yaml",
    "automation-ring-notification.yaml",
    "automation-tablet-popup.yaml",
]


def documents(path: Path) -> list[dict]:
    """Every YAML document of a file, each a mapping with string keys."""
    docs = [doc for doc in yaml.safe_load_all(path.read_text()) if doc is not None]
    for doc in docs:
        assert isinstance(doc, dict), path
        assert all(isinstance(key, str) for key in doc), (path, "unquoted on/off?")
    return docs


def entity_ids(node) -> set[str]:
    """The entity ids written as "entity" or "entity_id"."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("entity", "entity_id") and isinstance(value, str):
                found.add(value)
            else:
                found |= entity_ids(value)
    elif isinstance(node, list):
        for value in node:
            found |= entity_ids(value)
    return found


def named_actions(node) -> set[str]:
    """The actions ("domain.service") an automation calls."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if (key == "action" and isinstance(value, str) and "." in value) or (
                key == "perform_action" and isinstance(value, str) and "." in value
            ):
                found.add(value)
            else:
                found |= named_actions(value)
    elif isinstance(node, list):
        for value in node:
            found |= named_actions(value)
    return found


@pytest.fixture
async def entities_of_a_plant_named_home(
    hass: HomeAssistant, sip_patch
) -> AsyncIterator[set[str]]:
    """Set up a door entry system named "Home" with a gate and a door."""
    data = make_entry_data(
        **{
            CONF_PLANT_NAME: "Home",
            CONF_LOCKS: [
                {"id": LOCK_GATE_ID, "name": "Gate"},
                {"id": LOCK_DOOR_ID, "name": "Door"},
            ],
        }
    )
    entry = MockConfigEntry(domain=DOMAIN, data=data, unique_id=data[CONF_PLANT_ID])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.wait_for(sip_patch.registered.wait(), 10)
    # Included: the ones that stay disabled until the user enables them.
    yield set(er.async_get(hass).entities)
    await hass.config_entries.async_unload(entry.entry_id)


# --- What the files contain ------------------------------------------------------------


def test_the_examples_are_complete() -> None:
    assert sorted(path.name for path in EXAMPLES.glob("*.yaml")) == [
        *AUTOMATION_FILES,
        "dashboard-intercom.yaml",
    ]
    assert len(documents(EXAMPLES / "automation-missed-call.yaml")) == 2
    assert len(documents(EXAMPLES / "automation-connection-lost.yaml")) == 2


def test_only_entities_that_exist_are_named(
    entities_of_a_plant_named_home: set[str],
) -> None:
    """A name that was never created would fail quietly in a dashboard."""
    named: set[str] = set()
    for path in EXAMPLES.glob("*.yaml"):
        for doc in documents(path):
            for entity_id in entity_ids(doc):
                if "{" not in entity_id:  # not a template
                    named.add(entity_id)
    assert not named - entities_of_a_plant_named_home - set(OUTSIDE)
    # They use the locks, which are disabled until the user enables them...
    assert {"button.home_open_gate", "button.home_open_door"} <= named
    # ... and everything that comes from elsewhere is declared above.
    assert named & set(OUTSIDE) == set(OUTSIDE)


def test_the_dashboard_is_a_view_of_sections() -> None:
    [view] = documents(EXAMPLES / "dashboard-intercom.yaml")
    assert view["type"] == "sections"
    assert view["path"] == "intercom"
    cards = [card for section in view["sections"] for card in section["cards"]]
    assert all(isinstance(card["type"], str) for card in cards)
    # Exactly the two buttons that open something ask before they run.
    asking = {
        card["entity"] for card in cards if "confirmation" in card.get("tap_action", {})
    }
    assert asking == {"button.home_open_gate", "button.home_open_door"}
    assert {card["type"] for card in cards} >= {"picture-entity", "button", "entities"}


def test_the_actions_are_known() -> None:
    """Nothing is called that the test below could not stand in for."""
    called: set[str] = set()
    for name in AUTOMATION_FILES:
        for doc in documents(EXAMPLES / name):
            called |= named_actions(doc)
    of_home_assistant = {
        "button.press",
        "light.turn_off",
        "light.turn_on",
        "notify.persistent_notification",
    }
    assert called == of_home_assistant | set(STAND_INS)


# --- What Home Assistant says about them -----------------------------------------------


async def test_home_assistant_accepts_every_automation(hass: HomeAssistant) -> None:
    """The same validation as the editor of an automation."""
    from homeassistant.components.automation.config import async_validate_config_item

    # The integrations whose actions the examples call, and the stand-ins.
    for domain in ("button", "light", "notify"):
        assert await async_setup_component(hass, domain, {})
    hass.states.async_set("sun.sun", "below_horizon")
    for domain, name in STAND_INS.values():
        hass.services.async_register(domain, name, lambda call: None)

    count = 0
    for name in AUTOMATION_FILES:
        for doc in documents(EXAMPLES / name):
            count += 1
            validated = await async_validate_config_item(hass, str(count), dict(doc))
            assert validated is not None, name
    # Eight automations in six files.
    assert count == 8


async def test_one_automation_runs_on_a_started_integration(
    hass: HomeAssistant, started_entry, sip_server
) -> None:
    """The record of an opening: a real run from the lock to the notification."""
    from homeassistant.components.automation.config import async_validate_config_item

    logbook: list[dict] = []
    phone: list[dict] = []
    hass.services.async_register(
        "logbook", "log", lambda call: logbook.append(dict(call.data))
    )
    hass.services.async_register(
        "notify", "mobile_app_my_phone", lambda call: phone.append(dict(call.data))
    )

    [automation] = documents(EXAMPLES / "automation-lock-opened.yaml")
    assert await async_validate_config_item(hass, "1", dict(automation)) is not None
    assert await async_setup_component(hass, "automation", {"automation": [automation]})
    await hass.async_block_till_done()

    # The user enabled the button of the gate, as the example assumes.
    entry, _hub = started_entry
    registry = er.async_get(hass)
    registry.async_update_entity("button.test_home_open_cancello", disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await eventually(lambda: entry.runtime_data.connected)
    await eventually(
        lambda: hass.states.get("button.test_home_open_cancello") is not None
    )

    def accepted(message, writer) -> None:
        writer.write(build_response(200, "OK", message, to_tag="relay"))

    sip_server.on_request = accepted
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.test_home_open_cancello"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    # The automation of the example ran with what the event carries.
    [line] = logbook
    assert line["name"] == "Intercom"
    assert line["message"] == "Cancello was opened from Home Assistant"
    assert line["entity_id"] == "button.test_home_open_cancello"
    [notification] = phone
    assert notification["title"] == "Intercom"
    assert notification["message"].startswith("Cancello was opened at ")
    assert set(line) == {"name", "message", "entity_id"}
