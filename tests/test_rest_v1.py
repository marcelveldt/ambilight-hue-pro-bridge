"""Tests for the v1 REST emulator using an aiohttp test client."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from ambilight_hue_bridge.config.models import PairedUser, VirtualLight
from ambilight_hue_bridge.config.store import ConfigStore
from ambilight_hue_bridge.const import VERBOSE
from ambilight_hue_bridge.emulator.pairing import PairingManager
from ambilight_hue_bridge.emulator.rest_v1 import HueV1Emulator, log_requests
from ambilight_hue_bridge.engine.engine import Engine
from tests.test_engine import _configured_store, _FakeSession

if TYPE_CHECKING:
    from pathlib import Path

_USERNAME_LEN = 32


def _build_emulator(tmp_path: Path) -> tuple[web.Application, ConfigStore]:
    """Build a v1 emulator app over a fresh temp config store."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    emulator = HueV1Emulator(
        store=store,
        pairing=PairingManager(store),
        host_ip="1.2.3.4",
        mac="aabbccddeeff",
        http_port=80,
    )
    app = web.Application(middlewares=[log_requests])
    emulator.register(app)
    return app, store


@pytest.fixture
def emulator_setup(tmp_path: Path) -> tuple[web.Application, ConfigStore]:
    """Build a v1 emulator app and expose its config store."""
    return _build_emulator(tmp_path)


def _two_lights() -> list[VirtualLight]:
    """Return the two virtual lights an assigned TV exposes in these tests."""
    return [VirtualLight(id="1", name="Left"), VirtualLight(id="2", name="Right")]


class _FakeEngine:
    """Engine stand-in recording the stream lifecycle and submitted colors."""

    def __init__(self) -> None:
        self.stream_owners: frozenset[str] = frozenset()
        self.is_streaming = False
        self.started: list[str] = []
        self.stopped = 0
        self.denied: set[str] = set()
        self.released: list[str] = []
        self.colors: list[tuple[str, str]] = []
        self.identified: list[tuple[str, str, bool]] = []
        self.receiving: set[str] = set()

    def start_stream(self, owner: str) -> bool:
        if owner in self.denied:
            return False
        self.receiving.add(owner)
        self.stream_owners = frozenset({owner})
        self.is_streaming = True
        self.started.append(owner)
        return True

    async def stop_stream(self, _owner: str | None = None) -> None:
        self.is_streaming = False
        self.stream_owners = frozenset()
        self.stopped += 1

    def release_stream(self, owner: str) -> None:
        self.released.append(owner)

    def is_receiving(self, owner: str) -> bool:
        return owner in self.receiving

    def submit_color(self, owner: str, light_id: str, _rgb: tuple[int, int, int]) -> None:
        self.colors.append((owner, light_id))

    def identify(self, owner: str, light_id: str, *, sustained: bool = False) -> None:
        self.identified.append((owner, light_id, sustained))

    def stop_identify(self, light_id: str) -> None:
        self.identified.append(("", light_id, False))


def _build_emulator_with_engine(tmp_path: Path) -> tuple[web.Application, ConfigStore, _FakeEngine]:
    """Build a v1 emulator wired to a fake engine, exposing the store and engine."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    engine = _FakeEngine()
    emulator = HueV1Emulator(
        store=store,
        pairing=PairingManager(store),
        host_ip="1.2.3.4",
        mac="aabbccddeeff",
        http_port=80,
        engine=engine,  # type: ignore[arg-type]
    )
    app = web.Application(middlewares=[log_requests])
    emulator.register(app)
    return app, store, engine


def _assigned_user(username: str) -> PairedUser:
    """Return a paired TV with two assigned lights."""
    return PairedUser(
        username=username,
        clientkey="k",
        devicetype="TV",
        created="2026-06-10",
        entertainment_area="area-1",
        lights=_two_lights(),
    )


async def test_public_config_identifies_as_bsb002(aiohttp_client, emulator_setup) -> None:
    """The unauthenticated short config identifies as a BSB002 bridge."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    resp = await client.get("/api/config")
    config = await resp.json()
    assert config["modelid"] == "BSB002"
    assert config["bridgeid"] == "AABBCCFFFEDDEEFF"


async def test_description_served(aiohttp_client, emulator_setup) -> None:
    """The descriptor is served over HTTP."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    resp = await client.get("/description.xml")
    assert "Philips hue bridge 2015" in await resp.text()


async def test_pairing_returns_credentials(aiohttp_client, emulator_setup) -> None:
    """Pushlink pairing returns a username and (when requested) a clientkey."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    resp = await client.post("/api", json={"devicetype": "unit#test", "generateclientkey": True})
    success = (await resp.json())[0]["success"]
    assert len(success["username"]) == _USERNAME_LEN
    assert len(success["clientkey"]) == _USERNAME_LEN


async def test_repeat_pairing_returns_the_same_username(aiohttp_client, emulator_setup) -> None:
    """A client that pairs again (an Echo every few hours) gets its user back, no new one."""
    app, store = emulator_setup
    client = await aiohttp_client(app)
    names = set()
    for _ in range(3):
        resp = await client.post("/api", json={"devicetype": "Echo"})
        names.add((await resp.json())[0]["success"]["username"])
    assert len(names) == len(store.config.users) == 1
    assert store.config.users[0].address == "127.0.0.1"


async def test_lights_require_authorization(aiohttp_client, emulator_setup) -> None:
    """An unknown username gets an unauthorized error."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    resp = await client.get("/api/nope/lights")
    assert (await resp.json())[0]["error"]["type"] == 1


async def test_nupnp_lists_this_bridge(aiohttp_client, emulator_setup) -> None:
    """The local N-UPnP endpoint returns this bridge's id and LAN address."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    for path in ("/api/nupnp", "/nupnp"):
        found = await (await client.get(path)).json()
        # The nupnp list-of-dicts shape (not the per-user datastore) proves /api/nupnp is
        # registered before the dynamic /api/{user} route and isn't captured as user="nupnp".
        assert found[0]["id"] == "aabbccfffeddeeff"
        assert found[0]["internalipaddress"] == "1.2.3.4"
        assert found[0]["port"] == 80


async def test_config_probe_returns_bridge_identity_for_unknown_user(
    aiohttp_client, emulator_setup
) -> None:
    """GET /api/<unknown>/config returns the public bridge config (IP-scan probe), not an error."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    config = await (await client.get("/api/nouser/config")).json()
    assert config["modelid"] == "BSB002"
    assert config["bridgeid"] == "AABBCCFFFEDDEEFF"
    # It must look like a bridge: swversion/apiversion/name are what clients check for.
    assert {"swversion", "apiversion", "name"} <= config.keys()
    assert "error" not in config


async def test_unassigned_tv_has_no_lights(aiohttp_client, emulator_setup) -> None:
    """A freshly paired TV exposes no lights until an entertainment area is assigned."""
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    pair = await (await client.post("/api", json={"devicetype": "unit"})).json()
    user = pair[0]["success"]["username"]
    assert await (await client.get(f"/api/{user}/lights")).json() == {}


async def test_paired_user_can_list_lights(aiohttp_client, emulator_setup) -> None:
    """After pairing and being assigned lights, the TV lists them with integer state."""
    app, store = emulator_setup
    client = await aiohttp_client(app)
    pair = await (await client.post("/api", json={"devicetype": "unit"})).json()
    user = pair[0]["success"]["username"]
    store.config.users[-1].lights = _two_lights()
    lights = await (await client.get(f"/api/{user}/lights")).json()
    assert set(lights) == {"1", "2"}
    assert isinstance(lights["1"]["state"]["bri"], int)
    assert lights["1"]["capabilities"]["streaming"]["renderer"] is True


def test_ensure_entertainment_group_tracks_the_tv_group(tmp_path: Path) -> None:
    """A stream the TV activates is lazily tracked as a resolvable Entertainment group."""
    store = ConfigStore(tmp_path / "config.yaml")
    store.load()
    store.config.users = [
        PairedUser(
            username="u1",
            clientkey="k",
            devicetype="TV",
            created="2026-06-10",
            entertainment_area="area-1",
            lights=_two_lights(),
        ),
    ]
    emulator = HueV1Emulator(
        store=store,
        pairing=PairingManager(store),
        host_ip="1.2.3.4",
        mac="aabbccddeeff",
        http_port=80,
    )
    lights = store.config.users[0].lights
    group = emulator._ensure_entertainment_group("u1", "200", lights)
    assert group["type"] == "Entertainment"
    assert group["lights"] == ["1", "2"]
    assert "stream" in group
    # Idempotent: a second activation resolves to the same tracked group, not a duplicate.
    assert emulator._ensure_entertainment_group("u1", "200", lights) is group


async def test_put_light_state_echoes_success(aiohttp_client, emulator_setup) -> None:
    """A light state PUT echoes a success entry per key."""
    app, store = emulator_setup
    client = await aiohttp_client(app)
    pair = await (await client.post("/api", json={"devicetype": "unit"})).json()
    user = pair[0]["success"]["username"]
    store.config.users[-1].lights = _two_lights()
    resp = await client.put(f"/api/{user}/lights/1/state", json={"on": True, "bri": 100})
    keys = {next(iter(entry["success"])) for entry in await resp.json()}
    assert keys == {"/lights/1/state/on", "/lights/1/state/bri"}


async def test_malformed_light_state_does_not_500(aiohttp_client, emulator_setup) -> None:
    """Garbage state values from a flaky TV are coerced, not 500'd, and survive a later GET."""
    app, store = emulator_setup
    client = await aiohttp_client(app)
    pair = await (await client.post("/api", json={"devicetype": "unit"})).json()
    user = pair[0]["success"]["username"]
    store.config.users[-1].lights = _two_lights()
    resp = await client.put(f"/api/{user}/lights/1/state", json={"bri": "oops", "xy": [0.1]})
    assert resp.status == 200
    # A later GET must not re-raise on the poisoned state - it was coerced on write.
    got = await (await client.get(f"/api/{user}/lights/1")).json()
    assert isinstance(got["state"]["bri"], int)
    assert isinstance(got["state"]["xy"], list)
    assert len(got["state"]["xy"]) == 2


async def test_create_group_accepts_trailing_slash(aiohttp_client, emulator_setup) -> None:
    """Newer TVs POST to /groups/ with a trailing slash; it must create a group, not 404."""
    app, store = emulator_setup
    client = await aiohttp_client(app)
    pair = await (await client.post("/api", json={"devicetype": "unit"})).json()
    user = pair[0]["success"]["username"]
    store.config.users[-1].lights = _two_lights()
    resp = await client.post(
        f"/api/{user}/groups/",
        json={"lights": ["1", "2"], "type": "Entertainment", "class": "TV"},
    )
    assert resp.status == 200
    assert "id" in (await resp.json())[0]["success"]


async def test_stream_arbitration_denial_is_returned_to_tv(aiohttp_client, tmp_path) -> None:
    """An engine priority denial becomes Hue error 307; the current owner may re-activate."""
    app, store, engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1"), _assigned_user("u2")]
    client = await aiohttp_client(app)

    ok = await (await client.put("/api/u1/groups/200", json={"stream": {"active": True}})).json()
    assert ok[0]["success"]["/groups/200/stream/active"] is True
    assert engine.started == ["u1"]

    engine.denied.add("u2")
    denied = await (
        await client.put("/api/u2/groups/200", json={"stream": {"active": True}})
    ).json()
    assert denied[0]["error"]["type"] == 307

    # The same owner re-activating is not denied.
    again = await (await client.put("/api/u1/groups/200", json={"stream": {"active": True}})).json()
    assert again[0]["success"]["/groups/200/stream/active"] is True


async def test_entertainment_group_state_is_isolated_per_tv(aiohttp_client, tmp_path) -> None:
    """TVs using the same group id each see their own virtual activation owner."""
    app, store, _engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1"), _assigned_user("u2")]
    store.config.users[1].enabled = False
    client = await aiohttp_client(app)

    await client.put("/api/u1/groups/200", json={"stream": {"active": True}})
    await client.put("/api/u2/groups/200", json={"stream": {"active": True}})

    group_u1 = await (await client.get("/api/u1/groups/200")).json()
    group_u2 = await (await client.get("/api/u2/groups/200")).json()
    assert group_u1["stream"] == {
        "proxymode": "auto",
        "proxynode": "/bridge",
        "active": True,
        "owner": "u1",
    }
    assert group_u2["stream"] == {
        "proxymode": "auto",
        "proxynode": "/bridge",
        "active": True,
        "owner": "u2",
    }


async def test_deactivate_keeps_the_stream_warm(aiohttp_client, tmp_path) -> None:
    """A stream active=false does NOT tear down the outbound stream (it idle-times-out instead).

    The TV toggles the stream rapidly in its configure menu; a full reconnect per toggle thrashes
    the real bridge, so we keep it warm and let the engine idle it.
    """
    app, store, engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    await client.put("/api/u1/groups/200", json={"stream": {"active": True}})
    await client.put("/api/u1/groups/200", json={"stream": {"active": False}})
    assert engine.started == ["u1"]
    assert engine.stopped == 0  # not torn down on deactivate
    assert engine.released == ["u1"]


async def test_non_dict_stream_body_does_not_500(aiohttp_client, tmp_path) -> None:
    """A malformed stream value (not an object) is ignored, not crashed on."""
    app, store, _engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    resp = await client.put("/api/u1/groups/200", json={"stream": "on"})
    assert resp.status == 200


async def test_light_state_alert_triggers_identify(aiohttp_client, tmp_path) -> None:
    """An alert=lselect on a light asks the engine to identify (blink) it."""
    app, store, engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    await client.put("/api/u1/lights/1/state", json={"alert": "lselect"})
    assert engine.identified == [("u1", "1", True)]


async def test_delete_group(aiohttp_client, tmp_path) -> None:
    """A group can be deleted (TVs do this to re-configure entertainment)."""
    app, store, _engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    await client.post("/api/u1/groups/", json={"lights": ["1", "2"], "type": "Entertainment"})
    resp = await client.delete("/api/u1/groups/1")
    assert resp.status == 200
    assert "deleted" in (await resp.json())[0]["success"]
    groups = await (await client.get("/api/u1/groups")).json()
    assert "1" not in groups


async def test_group_action_fans_out_to_engine(aiohttp_client, tmp_path) -> None:
    """A group-0 action pushes every one of the TV's lights to the engine under its owner."""
    app, store, engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    resp = await client.put("/api/u1/groups/0/action", json={"on": True, "bri": 200})
    keys = {next(iter(entry["success"])) for entry in await resp.json()}
    assert keys == {"/groups/0/action/on", "/groups/0/action/bri"}
    assert {light_id for _owner, light_id in engine.colors} == {"1", "2"}
    assert all(owner == "u1" for owner, _light_id in engine.colors)


async def test_request_log_redacts_the_home_assistant_token(
    aiohttp_client, caplog: pytest.LogCaptureFixture
) -> None:
    """The Home Assistant settings body (with its access token) never reaches the log."""

    async def ok(_request: web.Request) -> web.Response:
        return web.json_response({})

    app = web.Application(middlewares=[log_requests])
    app.router.add_put("/cfg/homeassistant", ok)
    app.router.add_put("/cfg/tvs/u1", ok)
    client = await aiohttp_client(app)
    caplog.set_level(VERBOSE)
    await client.put("/cfg/homeassistant", json={"url": "http://ha:8123", "token": "s3cret"})
    await client.put("/cfg/tvs/u1", json={"enabled": True})
    assert "s3cret" not in caplog.text
    assert "<redacted>" in caplog.text
    assert '"enabled": true' in caplog.text


async def test_stream_grant_lapses_when_tv_stops_sending(aiohttp_client, tmp_path) -> None:
    """Like a real bridge, an activation the TV no longer streams to reads back as inactive."""
    app, store, engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    await client.put("/api/u1/groups/200", json={"stream": {"active": True}})

    engine.receiving.discard("u1")
    group = await (await client.get("/api/u1/groups/200")).json()
    assert group["stream"]["active"] is False
    assert group["stream"]["owner"] is None


async def test_stream_grant_stays_while_tv_streams(aiohttp_client, tmp_path) -> None:
    """An activation stays visible to its owner while the TV keeps streaming."""
    app, store, _engine = _build_emulator_with_engine(tmp_path)
    store.config.users = [_assigned_user("u1")]
    client = await aiohttp_client(app)
    await client.put("/api/u1/groups/200", json={"stream": {"active": True}})

    group = await (await client.get("/api/u1/groups/200")).json()
    assert group["stream"]["active"] is True
    assert group["stream"]["owner"] == "u1"


async def test_full_config_reports_local_time_zone(
    aiohttp_client, emulator_setup, monkeypatch
) -> None:
    """Like a real bridge, the config carries the host's Olson zone and local time in it."""
    monkeypatch.setenv("TZ", "Europe/Kyiv")
    app, _store = emulator_setup
    client = await aiohttp_client(app)
    user = (await (await client.post("/api", json={"devicetype": "unit"})).json())[0]["success"][
        "username"
    ]
    config = await (await client.get(f"/api/{user}/config")).json()
    assert config["timezone"] == "Europe/Kyiv"
    utc = datetime.fromisoformat(config["UTC"]).replace(tzinfo=UTC)
    local = datetime.fromisoformat(config["localtime"])
    expected = utc.astimezone(ZoneInfo("Europe/Kyiv")).replace(tzinfo=None)
    assert abs((local - expected).total_seconds()) < 5


def _emulator_with_real_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[web.Application, Engine]:
    """Build a v1 emulator wired to a real engine whose outbound sessions are faked."""
    monkeypatch.setattr("ambilight_hue_bridge.outbound.backend.EntertainmentSession", _FakeSession)
    monkeypatch.setattr("ambilight_hue_bridge.engine.engine.IDLE_TIMEOUT_S", 0.2)
    store = _configured_store(tmp_path)
    engine = Engine(store)
    emulator = HueV1Emulator(
        store=store,
        pairing=PairingManager(store),
        host_ip="1.2.3.4",
        mac="aabbccddeeff",
        http_port=80,
        engine=engine,
    )
    app = web.Application(middlewares=[log_requests])
    emulator.register(app)
    return app, engine


async def test_rest_light_commands_do_not_keep_a_lapsed_stream_active(
    aiohttp_client, tmp_path, monkeypatch
) -> None:
    """Identify and light-state REST calls are not stream frames and do not revive a grant."""
    app, engine = _emulator_with_real_engine(tmp_path, monkeypatch)
    client = await aiohttp_client(app)
    await client.put("/api/tv1/groups/200", json={"stream": {"active": True}})
    await asyncio.sleep(0.3)

    await client.put("/api/tv1/lights/1/state", json={"alert": "select"})
    await client.put("/api/tv1/lights/1/state", json={"on": True, "bri": 200})
    group = await (await client.get("/api/tv1/groups/200")).json()
    assert group["stream"]["active"] is False
    assert group["stream"]["owner"] is None
    await engine.stop()


async def test_stream_frames_keep_the_grant_active(aiohttp_client, tmp_path, monkeypatch) -> None:
    """HueStream frames from the owner keep its activation alive past the activation grace."""
    app, engine = _emulator_with_real_engine(tmp_path, monkeypatch)
    client = await aiohttp_client(app)
    await client.put("/api/tv1/groups/200", json={"stream": {"active": True}})
    for _ in range(4):
        await asyncio.sleep(0.1)
        engine.submit_color("tv1", "1", (65535, 0, 0), streamed=True)

    group = await (await client.get("/api/tv1/groups/200")).json()
    assert group["stream"]["active"] is True
    assert group["stream"]["owner"] == "tv1"
    await engine.stop()
