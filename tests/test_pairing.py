"""Tests for the pushlink pairing manager and its area auto-assignment."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ambilight_hue_bridge.config.models import CachedArea, CachedChannel, RealBridge
from ambilight_hue_bridge.config.store import ConfigStore
from ambilight_hue_bridge.emulator.pairing import PairingManager

if TYPE_CHECKING:
    from pathlib import Path


def _store_with_cached_bridge(tmp_path: Path) -> ConfigStore:
    """Build a store with an active bridge whose entertainment areas are already cached."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    store.config.real_bridges = [
        RealBridge(
            id="b",
            host="1.2.3.4",
            app_key="u",
            client_key="k",
            cached_areas=[
                CachedArea(
                    id="area-1",
                    name="Living",
                    channels=[
                        CachedChannel(channel_id=0, name="Left", position=[-0.9, 0.8, 0.0]),
                        CachedChannel(channel_id=1, name="Right", position=[0.9, 0.8, 0.0]),
                    ],
                ),
            ],
        ),
    ]
    store.config.active_real_bridge = "b"
    return store


def test_pair_auto_assigns_first_area(tmp_path: Path) -> None:
    """A new TV gets the active bridge's first cached area (and its lights) by default."""
    store = _store_with_cached_bridge(tmp_path)
    pairing = PairingManager(store)
    user = pairing.pair("TV", "192.168.1.20", generate_clientkey=True)
    assert user.entertainment_area == "area-1"
    assert [light.name for light in user.lights] == ["Left", "Right"]
    assert store.config.users[0].entertainment_area == "area-1"


def test_pair_without_bridge_has_no_lights(tmp_path: Path) -> None:
    """With no bridge configured, a new TV is left unassigned (no lights, no stream)."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    pairing = PairingManager(store)
    user = pairing.pair("TV", "192.168.1.20", generate_clientkey=True)
    assert user.entertainment_area == ""
    assert user.lights == []


def test_repeat_pairing_returns_the_same_user(tmp_path: Path) -> None:
    """A client that pairs again from the same address keeps its user and settings."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    pairing = PairingManager(store)
    first = pairing.pair("Echo", "192.168.1.30", generate_clientkey=False)
    first.name = "Kept"
    again = pairing.pair("Echo", "192.168.1.30", generate_clientkey=False)
    assert again is first
    assert [user.name for user in store.config.users] == ["Kept"]


def test_pairing_from_another_address_or_devicetype_adds_a_user(tmp_path: Path) -> None:
    """Two TVs of the same model, or two apps on one host, each get their own user."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    pairing = PairingManager(store)
    users = {
        pairing.pair("55OLED807/12", "192.168.1.20", generate_clientkey=True).username,
        pairing.pair("55OLED807/12", "192.168.1.21", generate_clientkey=True).username,
        pairing.pair("Echo", "192.168.1.20", generate_clientkey=False).username,
    }
    assert len(users) == len(store.config.users) == 3


def test_pairing_without_address_always_adds_a_user(tmp_path: Path) -> None:
    """Without a known address a pairing can not be matched, so each one adds a user."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    pairing = PairingManager(store)
    pairing.pair("TV", None, generate_clientkey=False)
    pairing.pair("TV", None, generate_clientkey=False)
    assert len(store.config.users) == 2


def test_repeat_pairing_adds_a_missing_clientkey_and_keeps_it(tmp_path: Path) -> None:
    """A repeat pairing that asks for a client key gets one once, then always the same."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    pairing = PairingManager(store)
    assert pairing.pair("TV", "192.168.1.20", generate_clientkey=False).clientkey == ""
    key = pairing.pair("TV", "192.168.1.20", generate_clientkey=True).clientkey
    assert key
    assert pairing.pair("TV", "192.168.1.20", generate_clientkey=True).clientkey == key
    reloaded = ConfigStore(tmp_path / "config.yaml")
    reloaded.load()
    assert [(u.address, u.clientkey) for u in reloaded.config.users] == [("192.168.1.20", key)]
