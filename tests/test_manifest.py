"""The manifest and the translations: what hassfest checks, checked here too.

hassfest runs in the workflows of GitHub; this keeps the same mistakes out of
a commit.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from custom_components.bticino_easykit.const import DOMAIN, VERSION

COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def python_sources() -> list[Path]:
    return sorted(COMPONENT.rglob("*.py"))


def test_the_manifest_says_what_home_assistant_requires() -> None:
    manifest = read_json(COMPONENT / "manifest.json")
    assert manifest["domain"] == DOMAIN == COMPONENT.name
    assert manifest["version"] == VERSION
    for key in ("documentation", "issue_tracker", "codeowners", "name", "version"):
        assert manifest.get(key), f"the catalog requires {key}"
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
    assert manifest["config_flow"] is True
    assert manifest["issue_tracker"].startswith(manifest["documentation"].split("#")[0])
    assert 1 <= len(manifest["categories"]) <= 3
    assert len(set(manifest["categories"])) == len(manifest["categories"])
    # No requirement of its own: everything it needs, Home Assistant ships.
    assert "requirements" not in manifest
    # The order hassfest wants: domain and name first, the rest alphabetical.
    assert list(manifest) == [
        "domain",
        "name",
        *sorted(k for k in manifest if k not in ("domain", "name")),
    ]


def test_every_component_used_is_declared() -> None:
    """A component the integration imports must be a dependency, or be loaded
    after one (that is how the requirements of "stream" get installed)."""
    manifest = read_json(COMPONENT / "manifest.json")
    declared = set(manifest.get("dependencies", [])) | set(
        manifest["after_dependencies"]
    )
    platforms = {path.stem for path in COMPONENT.glob("*.py")} & {
        "binary_sensor",
        "button",
        "camera",
        "event",
        "select",
        "sensor",
        "switch",
    }
    used: set[str] = set()
    for path in python_sources():
        used |= set(
            re.findall(r"from homeassistant\.components\.([a-z_]+)", path.read_text())
        )
    assert used - platforms == {"http"}
    assert not (used - platforms) - declared


def test_hacs_json_matches() -> None:
    hacs = read_json(COMPONENT.parent.parent / "hacs.json")
    assert hacs["name"] == read_json(COMPONENT / "manifest.json")["name"]
    # A version Home Assistant really has: the suite ran on it.
    assert hacs["homeassistant"] in {"2026.12.0", "2026.12.2"}


# --- Translations --------------------------------------------------------------------


@pytest.fixture(scope="module")
def english() -> dict:
    return read_json(COMPONENT / "translations" / "en.json")


@pytest.mark.parametrize("language", ["es", "it"])
def test_other_languages_have_the_keys_of_english(language: str, english: dict) -> None:
    translated = read_json(COMPONENT / "translations" / f"{language}.json")

    def shape(node, path: str = "") -> set[str]:
        if isinstance(node, dict):
            return {
                key
                for name, value in node.items()
                for key in shape(value, f"{path}/{name}")
            }
        return {path}

    assert shape(translated) == shape(english)


def test_the_english_file_is_complete(english: dict) -> None:
    def texts(node) -> list[str]:
        if isinstance(node, dict):
            return [text for value in node.values() for text in texts(value)]
        return [node]

    # Every leaf is a text with something in it.
    for text in texts(english):
        assert isinstance(text, str) and text.strip(), text
    step = english["config"]["step"]
    # Every step of the flow is translated, and every error and abort.
    assert {"user", "manual", "guided", "plant", "register"} <= set(step)
    assert {"reauth", "reauth_manual", "reauth_guided"} <= set(step)
    assert set(step["guided"]) == {"title", "description", "data", "data_description"}
    errors = english["config"]["error"]
    assert {
        "invalid_redirect_url",
        "login_rejected",
        "state_mismatch",
        "invalid_auth",
        "cannot_connect",
        "login_not_completed",
        "login_expired",
        "port_in_use",
    } == set(errors)
    for key, value in errors.items():
        # An error of a config flow is a text. hassfest refuses an object here.
        assert isinstance(value, str), key


def test_the_placeholders_of_the_flow_are_filled(english: dict) -> None:
    """A placeholder a text uses must be one the flow provides."""
    provided = {
        "manual": {"login_url"},
        "guided": {"login_url", "valid_minutes"},
        "reauth_manual": {"login_url"},
        "reauth_guided": {"login_url", "valid_minutes"},
        "register": set(),
        "plant": set(),
        "user": set(),
        "reauth": set(),
    }
    for step, text in english["config"]["step"].items():
        used = set(re.findall(r"\{(\w+)\}", text.get("description", "")))
        assert used <= provided[step], (step, used)
    assert set(
        re.findall(r"\{(\w+)\}", english["config"]["abort"]["registration_failed"])
    ) == {"error"}
