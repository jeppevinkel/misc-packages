"""Music-reactive lights: Music Assistant (Sendspin visualizer) -> Home Assistant lights.

Registers with Music Assistant as a silent Sendspin player + visualizer, joins whichever
living room player is playing, and turns the beat/loudness frames MA streams (about 3 s
ahead of playback) into colour changes on the living room lamp, scheduled so they land
on the beat.

Only acts while the HA switch `ENABLE_ENTITY` is on. Everything is configured through
environment variables, see README.md.
"""
from __future__ import annotations

import asyncio
import colorsys
import json
import logging
import os
import signal
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiosendspin.client import SendspinClient
from aiosendspin.models.core import DeviceInfo
from aiosendspin.models.player import ClientHelloPlayerSupport, SupportedAudioFormat
from aiosendspin.models.types import AudioCodec, Roles
from aiosendspin.models.visualizer import ClientHelloVisualizerSupport, VisualizerStatePayload
from aiosendspin.noise import FileClientPairingStore, Identity
from aiosendspin.client import PairingSupport
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519

LOG = logging.getLogger("lights-bridge")


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise SystemExit(f"missing environment variable {name}")
    return value


def secret(name: str) -> str:
    """Read NAME directly, or from the file named by NAME_FILE (a KEY=value or bare token file)."""
    if os.environ.get(name):
        return os.environ[name]
    path = os.environ.get(name + "_FILE")
    if not path:
        raise SystemExit(f"set {name} or {name}_FILE")
    text = Path(path).read_text().strip()
    return text.split("=", 1)[1] if "=" in text.split("\n")[0] else text


STATE_DIR = Path(env("STATE_DIR", str(Path(__file__).parent / "state")))
MA_URL = env("MA_URL").rstrip("/")  # e.g. http://homeassistant.local:8095
HA_URL = env("HA_URL").rstrip("/")  # e.g. http://homeassistant.local:8123
SENDSPIN_URL = env("SENDSPIN_URL", f"ws://{urlparse(MA_URL).hostname}:8927/sendspin")
HA_WS = HA_URL.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
CLIENT_NAME = env("CLIENT_NAME", "Sendspin lights")
LAMP = [x.strip() for x in env("LAMP_ENTITIES").split(",") if x.strip()]
# How the lights in LAMP_ENTITIES behave: "color" = a new hue on every beat, "white" = the
# brightness pulse for lights that can only do white (see WHITE_ENTITIES). A colour bulb works in
# both modes.
LAMP_MODE = env("LAMP_MODE", "color")
# "all" = every beat goes to all lights of the group, "rotate" = every beat goes to the next light
# only. Rotating sends a third of the commands for three bulbs, so every beat can be used even at
# fast tempos, and it makes a chase effect.
LAMP_PATTERN = env("LAMP_PATTERN", "all")
# White-only lights (colour temperature, no colour), for example a floor lamp. They get a brightness
# pulse on every beat and a slow warm/cool sweep instead of hue changes.
WHITE = [x.strip() for x in env("WHITE_ENTITIES", "").split(",") if x.strip()]
WHITE_PATTERN = env("WHITE_PATTERN", "all")
WHITE_KELVIN_MIN = int(env("WHITE_KELVIN_MIN", "2200"))
WHITE_KELVIN_MAX = int(env("WHITE_KELVIN_MAX", "4000"))
# A colour temperature change is far slower than a brightness change on a Zigbee bulb, and one on
# every beat made the queue back up (reports up to 6 s late in testing). Change it this rarely.
WHITE_KELVIN_EVERY_S = float(env("WHITE_KELVIN_EVERY_S", "4"))
PULSE_HOLD_S = float(env("PULSE_HOLD_S", "0.12"))  # how long the peak of a pulse is held
for _name, _value, _allowed in (("LAMP_MODE", LAMP_MODE, ("color", "white")),
                                ("LAMP_PATTERN", LAMP_PATTERN, ("all", "rotate")),
                                ("WHITE_PATTERN", WHITE_PATTERN, ("all", "rotate"))):
    if _value not in _allowed:
        raise SystemExit(f"{_name} must be one of {', '.join(_allowed)}, not {_value!r}")
# Optional HA switch (input_boolean) that must be on for the bridge to act. Empty = always active.
ENABLE_ENTITY = env("ENABLE_ENTITY", "")
FORCE_ON = env("FORCE_ON", "0") == "1"  # ignore the switch (testing)
DRY_RUN = env("DRY_RUN", "0") == "1"  # print commands instead of sending them
# Music Assistant player names to follow, in priority order
FOLLOW_PLAYERS = [x.strip() for x in env("FOLLOW_PLAYERS").split(",") if x.strip()]
LATENCY_MS = float(env("LATENCY_MS", "105"))  # measured HA -> bulb report time, sent this much early
OFFSET_MS = float(env("OFFSET_MS", "0"))  # + = lights later; tune by eye
# Longest rate at which one group may be commanded: about 3 commands/s, the measured limit for a lamp
# of three Thread bulbs when every command goes to all of them. A rotating group is allowed
# n times as many commands (n = its number of lights), each one only goes to a single light.
MIN_INTERVAL_S = float(env("MIN_INTERVAL_S", "0.34"))
MIN_BRIGHTNESS = int(env("MIN_BRIGHTNESS", "25"))
MAX_BRIGHTNESS = int(env("MAX_BRIGHTNESS", "100"))
HUE_STEP = int(env("HUE_STEP", "47"))
# Approve this client's own pairing through the Music Assistant API (needs a token that may configure players)
AUTO_PAIR = env("AUTO_PAIR", "1") == "1"
TYPES = ["loudness", "beat", "peak"]


# --------------------------------------------------------------------------- Home Assistant
class HomeAssistant:
    """Minimal HA websocket client: fire-and-forget service calls and state tracking."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._id = 0
        self.states: dict[str, dict] = {}
        self.enabled = asyncio.Event()
        self._session: aiohttp.ClientSession | None = None
        self.connected = asyncio.Event()

    async def run(self) -> None:
        while True:
            try:
                await self._connect_and_read()
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as err:
                LOG.warning("Home Assistant connection lost: %s", err)
            self.connected.clear()
            await asyncio.sleep(5)

    async def _connect_and_read(self) -> None:
        self._session = self._session or aiohttp.ClientSession()
        async with self._session.ws_connect(HA_WS, max_msg_size=0, heartbeat=30) as ws:
            self._ws = ws
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": self._token})
            if (await ws.receive_json())["type"] != "auth_ok":
                raise SystemExit("Home Assistant rejected the token")
            await self._send({"type": "subscribe_events", "event_type": "state_changed"})
            await self._send({"type": "get_states"})
            self.connected.set()
            LOG.info("Connected to Home Assistant")
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                d = json.loads(msg.data)
                if d.get("type") == "result" and isinstance(d.get("result"), list):
                    for s in d["result"]:
                        self._store(s["entity_id"], s)
                elif d.get("type") == "result" and not d.get("success"):
                    LOG.warning("HA call failed: %s", d.get("error"))
                elif d.get("type") == "event":
                    data = d["event"]["data"]
                    self._store(data["entity_id"], data.get("new_state"))

    def _store(self, entity_id: str, state: dict | None) -> None:
        if state is None:
            self.states.pop(entity_id, None)
            return
        self.states[entity_id] = state
        if ENABLE_ENTITY and entity_id == ENABLE_ENTITY:
            (self.enabled.set if state["state"] == "on" else self.enabled.clear)()

    async def _send(self, payload: dict) -> None:
        assert self._ws is not None
        self._id += 1
        await self._ws.send_json({"id": self._id, **payload})

    async def light(self, service: str, data: dict, entities: list[str] | None = None) -> None:
        targets = entities if entities is not None else LAMP
        payload = {"type": "call_service", "domain": "light", "service": service,
                   "target": {"entity_id": targets}, "service_data": data}
        if DRY_RUN:
            LOG.info("DRY light.%s %s -> %s", service, data, targets)
            return
        if self._ws is None or self._ws.closed:
            return
        await self._send(payload)

    def is_enabled(self) -> bool:
        return FORCE_ON or not ENABLE_ENTITY or self.enabled.is_set()

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


# --------------------------------------------------------------------------- Music Assistant API
class MusicAssistant:
    def __init__(self, token: str) -> None:
        self._headers = {"Authorization": "Bearer " + token}

    async def api(self, session: aiohttp.ClientSession, command: str, **args):
        async with session.post(f"{MA_URL}/api", json={"command": command, "args": args}, headers=self._headers,
                                timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            body = await r.text()
        return json.loads(body) if body else None

    async def players(self, session: aiohttp.ClientSession) -> dict[str, dict]:
        return {p["display_name"]: p for p in await self.api(session, "players/all")}


# --------------------------------------------------------------------------- the effect
class Group:
    """Lights that get the same effect, either all at once or one per beat in turn."""

    def __init__(self, entities: list[str], mode: str, rotate: bool) -> None:
        self.entities = entities
        self.mode = mode
        self.rotate = rotate and len(entities) > 1
        self.index = 0
        self.last_cmd = 0.0
        self.last_kelvin = 0.0
        self.min_interval = MIN_INTERVAL_S / len(entities) if self.rotate else MIN_INTERVAL_S

    def targets(self) -> list[str]:
        if not self.rotate:
            return self.entities
        entity = self.entities[self.index % len(self.entities)]
        self.index += 1
        return [entity]


def build_groups() -> list[Group]:
    groups = []
    if LAMP:
        groups.append(Group(LAMP, LAMP_MODE, LAMP_PATTERN == "rotate"))
    if WHITE:
        groups.append(Group(WHITE, "white", WHITE_PATTERN == "rotate"))
    return groups


class Effect:
    """Turns visualizer frames into light commands."""

    def __init__(self, ha: HomeAssistant, client: SendspinClient, groups: list[Group] | None = None) -> None:
        self.ha = ha
        self.client = client
        self.groups = groups if groups is not None else build_groups()
        self.hue = 0.0
        self.last_beat_seen = 0.0
        self.last_peak_seen = 0.0
        self.loud = 0.0
        self.loud_hist: deque[int] = deque(maxlen=150)
        self.active = False
        self.snapshot: dict[str, dict] = {}
        self.last_frame = 0.0
        self.sent = 0
        self.skipped = 0

    @property
    def entities(self) -> list[str]:
        return list(dict.fromkeys(e for g in self.groups for e in g.entities))

    @property
    def last_cmd(self) -> float:
        return max((g.last_cmd for g in self.groups), default=0.0)

    # -- brightness from loudness, relative to the recent range of this track
    def brightness(self) -> int:
        if len(self.loud_hist) < 20:
            return 70
        vals = sorted(self.loud_hist)
        lo, hi = vals[len(vals) // 10], vals[(len(vals) * 9) // 10]
        if hi - lo < 1500:
            return 70
        x = max(0.0, min(1.0, (self.loud - lo) / (hi - lo)))
        return round(MIN_BRIGHTNESS + (MAX_BRIGHTNESS - MIN_BRIGHTNESS) * x)

    def on_frames(self, frames) -> None:
        now = time.monotonic()
        self.last_frame = now
        for f in frames:
            if f.loudness is not None:
                self.loud = 0.7 * self.loud + 0.3 * f.loudness if self.loud else float(f.loudness)
                self.loud_hist.append(f.loudness)
                continue
            if f.is_downbeat is None and f.peak_strength is None:
                continue
            kind = "beat" if f.is_downbeat is not None else "peak"
            if kind == "peak" and (f.peak_strength or 0) < 120:
                continue
            try:
                delay = (self.client.compute_play_time(f.timestamp_us) - self.client.now_us()) / 1e6
            except Exception:  # clock not synchronised yet
                continue
            delay += (OFFSET_MS - LATENCY_MS) / 1000
            if delay < -0.05:
                continue
            asyncio.get_running_loop().call_later(max(0.0, delay), self._fire, kind)

    def _fire(self, kind: str) -> None:
        if not self.active:
            return
        now = time.monotonic()
        if kind == "beat":
            self.last_beat_seen = now
        else:
            self.last_peak_seen = now
            if now - self.last_beat_seen < 3:  # beats are available, ignore peaks
                return
        due = [g for g in self.groups if now - g.last_cmd >= g.min_interval]
        if not due:
            self.skipped += 1
            return
        self.hue = (self.hue + HUE_STEP) % 360
        level = self.brightness()
        for g in due:
            g.last_cmd = now
            self.sent += 1
            targets = g.targets()
            if g.mode == "color":
                asyncio.ensure_future(self.ha.light("turn_on", {
                    "hs_color": [round(self.hue), 100],
                    "brightness_pct": level,
                    "transition": 0.12,
                }, targets))
            else:
                asyncio.ensure_future(self._pulse(g, targets, level, now))

    def kelvin(self) -> int:
        """Warm to cool and back again as the hue goes round (a triangle wave, so it never snaps)."""
        t = abs((self.hue % 360) / 180 - 1)
        return round(WHITE_KELVIN_MIN + (WHITE_KELVIN_MAX - WHITE_KELVIN_MIN) * t)

    def _kelvin_due(self, group: Group, now: float) -> bool:
        if now - group.last_kelvin < WHITE_KELVIN_EVERY_S:
            return False
        group.last_kelvin = now
        return True

    async def _pulse(self, group: Group, targets: list[str], level: int, now: float) -> None:
        """Jump to the beat's brightness, hold briefly, then fade most of the way down."""
        peak = {"brightness_pct": level, "transition": 0}
        if self._kelvin_due(group, now):
            peak["color_temp_kelvin"] = self.kelvin()
        await self.ha.light("turn_on", peak, targets)
        await asyncio.sleep(PULSE_HOLD_S)
        if self.active:
            await self.ha.light("turn_on", {"brightness_pct": max(1, round(level * 0.35)),
                                            "transition": 0.25}, targets)

    async def breathe(self) -> None:
        """No beats or peaks for a while (quiet or unanalysed track): follow the loudness slowly."""
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if not self.active or now - self.last_frame > 2:
                continue
            if now - max(self.last_beat_seen, self.last_peak_seen) < 2:
                continue
            due = [g for g in self.groups if now - g.last_cmd >= 0.5]
            if not due:
                continue
            self.hue = (self.hue + 6) % 360
            level = self.brightness()
            for g in due:
                g.last_cmd = now
                if g.mode == "color":
                    data = {"hs_color": [round(self.hue), 100], "brightness_pct": level, "transition": 0.5}
                else:
                    data = {"brightness_pct": level, "transition": 0.5}
                    if self._kelvin_due(g, now):
                        data["color_temp_kelvin"] = self.kelvin()
                await self.ha.light("turn_on", data, g.targets())

    # -- start / stop with lamp snapshot and restore
    async def start(self) -> None:
        if self.active:
            return
        self.snapshot = {e: self.ha.states.get(e, {}) for e in self.entities}
        self.active = True
        self.sent = self.skipped = 0
        LOG.info("Music lights ON (lamp was %s)", sorted({s.get('state') for s in self.snapshot.values()}))

    async def stop(self) -> None:
        if not self.active:
            return
        self.active = False
        LOG.info("Music lights OFF (sent %d commands, skipped %d)", self.sent, self.skipped)
        await asyncio.sleep(0.6)  # let queued commands finish before restoring
        was_on = [e for e, s in self.snapshot.items() if s.get("state") == "on"]
        was_off = [e for e, s in self.snapshot.items() if s.get("state") == "off"]
        # Decide per light: one that was on in a group of lights that were off must not be
        # turned on, and the other way round.
        for entity in was_on:
            a = self.snapshot[entity].get("attributes", {})
            data: dict = {"brightness": a.get("brightness", 255), "transition": 1}
            if a.get("color_mode") == "color_temp" and a.get("color_temp_kelvin"):
                data["color_temp_kelvin"] = a["color_temp_kelvin"]
            elif a.get("hs_color"):
                data["hs_color"] = a["hs_color"]
            await self._light_one(entity, "turn_on", data)
        if was_off:
            # Bulbs remember the last colour and level they showed: reset them to plain white, then off
            await self.ha.light("turn_on", {"color_temp_kelvin": 3000, "brightness_pct": 100, "transition": 0}, was_off)
            await asyncio.sleep(1.0)
            await self.ha.light("turn_off", {"transition": 1}, was_off)

    async def _light_one(self, entity: str, service: str, data: dict) -> None:
        if DRY_RUN:
            LOG.info("DRY %s %s %s", entity, service, data)
            return
        await self.ha._send({"type": "call_service", "domain": "light", "service": service,
                             "target": {"entity_id": entity}, "service_data": data})


# --------------------------------------------------------------------------- Sendspin client
def load_identity() -> Identity:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = STATE_DIR / "identity.json"
    if f.exists():
        d = json.loads(f.read_text())
        return Identity(private_bytes=bytes.fromhex(d["private"]), public_bytes=bytes.fromhex(d["public"]))
    key = x25519.X25519PrivateKey.generate()
    raw = serialization.Encoding.Raw
    priv = key.private_bytes(raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = key.public_key().public_bytes(raw, serialization.PublicFormat.Raw)
    f.write_text(json.dumps({"private": priv.hex(), "public": pub.hex()}))
    f.chmod(0o600)
    return Identity(private_bytes=priv, public_bytes=pub)


class AutoPair:
    """Answer this client's own pairing request through Music Assistant's player setup flow.

    Music Assistant asks an operator to type the code the device shows. The device is this
    program, so it knows the code and, with a token that may configure players, can type it
    itself: start the setup flow for our own player and submit the code.
    """

    def __init__(self, ma: MusicAssistant, peer_id: str) -> None:
        self.ma = ma
        self.peer_id = peer_id
        self.flow_id: str | None = None
        self._lock = asyncio.Lock()

    async def on_code(self, code: str | None, grouped: str | None) -> None:
        if code is None and grouped is None:  # the exchange ended, nothing to show any more
            return
        shown = grouped or code
        if not AUTO_PAIR:
            LOG.warning('PAIRING CODE %s: approve the "%s" player in Music Assistant', shown, CLIENT_NAME)
            return
        async with self._lock:
            try:
                await self._submit(shown)
            except aiohttp.ClientResponseError as err:
                self.flow_id = None
                hint = " (the token probably may not configure players)" if err.status in (401, 403) else ""
                LOG.warning('Automatic pairing failed: Music Assistant answered %s%s. Approve "%s" by hand, code %s',
                            err.status, hint, CLIENT_NAME, shown)
            except Exception as err:  # keep the client alive, a person can still approve it
                self.flow_id = None
                LOG.warning('Automatic pairing failed: %s. Approve "%s" by hand, code %s', err, CLIENT_NAME, shown)

    async def begin(self, store) -> None:
        """Start the setup flow when this client is not paired yet.

        Music Assistant only asks a device for its code once someone opens the setup flow, which
        is normally a person clicking the new player. The flow may also not exist for a few
        seconds after the connection, so retry a little.
        """
        if not AUTO_PAIR:
            return
        for _ in range(6):
            await asyncio.sleep(3)
            async with self._lock:
                if await store.list_records():
                    return  # already paired
                if self.flow_id is not None:
                    return
                try:
                    async with aiohttp.ClientSession() as session:
                        step = await self.ma.api(session, "config/players/setup", player_id=self.peer_id)
                except Exception as err:
                    LOG.info("Pairing flow not ready yet (%s)", err)
                    continue
                if step.get("type") != "form":
                    LOG.info("Nothing to pair (%s)", step.get("reason") or step.get("type"))
                    return
                self.flow_id = step["flow_id"]
                LOG.info("Started the pairing flow in Music Assistant, waiting for the code")
                return

    async def _submit(self, shown: str) -> None:
        async with aiohttp.ClientSession() as session:
            if self.flow_id is None:
                step = await self.ma.api(session, "config/players/setup", player_id=self.peer_id)
                if step.get("type") != "form":
                    LOG.info("Nothing to pair (%s)", step.get("reason") or step.get("type"))
                    return
                self.flow_id = step["flow_id"]
            step = await self.ma.api(session, "config/flows/submit", flow_id=self.flow_id,
                                     values={"pairing_pin": shown})
            if step.get("type") == "form" and step.get("errors"):
                LOG.warning("Music Assistant did not accept the code yet (%s), will retry with the next code",
                            step["errors"])
            else:
                LOG.info("Submitted the pairing code to Music Assistant")
                if step.get("type") != "progress":
                    self.flow_id = None


async def make_client(ma: MusicAssistant) -> tuple[SendspinClient, AutoPair, FileClientPairingStore]:
    store = await FileClientPairingStore.open(STATE_DIR / "pairing.json")
    identity = load_identity()
    autopair = AutoPair(ma, identity.peer_id)

    async def show_code(code, *, grouped=None) -> None:
        await autopair.on_code(code, grouped)

    client = SendspinClient(
        identity, CLIENT_NAME, [Roles.PLAYER, Roles.VISUALIZER],
        pairing_store=store,
        pairing_support=PairingSupport(pairing_code_display=show_code, offer_static_pairing_code=False),
        device_info=DeviceInfo(product_name="sendspin-lights", manufacturer="local"),
        player_support=ClientHelloPlayerSupport(
            supported_formats=[SupportedAudioFormat(codec=AudioCodec.PCM, channels=2, sample_rate=48000, bit_depth=16)],
            buffer_capacity=4_000_000),
        visualizer_support=ClientHelloVisualizerSupport(buffer_capacity=262144),
        visualizer_state=VisualizerStatePayload(types=TYPES, rate_max=10),
    )
    client.add_audio_chunk_listener(lambda *a, **k: None)  # silent sink, audio is discarded
    client.open_pairing_window()
    return client, autopair, store


# --------------------------------------------------------------------------- orchestration
async def group_follower(ma: MusicAssistant, ha: HomeAssistant, effect: Effect) -> None:
    """Join the player that is playing (only while enabled), leave when nothing plays or disabled."""
    probe_id: str | None = None
    async with aiohttp.ClientSession() as session:
        while True:
            await asyncio.sleep(3)
            try:
                players = await ma.players(session)
                probe = players.get(CLIENT_NAME)
                if not probe or not probe.get("available"):
                    continue
                probe_id = probe["player_id"]
                leader = next((players[n] for n in FOLLOW_PLAYERS if n in players and players[n]["state"] == "playing"), None)
                joined = probe.get("synced_to")
                if ha.is_enabled() and leader and joined != leader["player_id"]:
                    LOG.info("Joining %s", leader["display_name"])
                    await ma.api(session, "players/cmd/set_members", target_player=leader["player_id"],
                                 player_ids_to_add=[probe_id])
                elif joined and (not ha.is_enabled() or not leader):
                    LOG.info("Leaving group")
                    await ma.api(session, "players/cmd/ungroup", player_id=probe_id)
            except Exception as err:  # keep going, MA may be restarting
                LOG.warning("MA poll failed: %s", err)


async def controller(ha: HomeAssistant, effect: Effect) -> None:
    while True:
        await asyncio.sleep(0.5)
        streaming = time.monotonic() - effect.last_frame < 4
        if ha.is_enabled() and streaming:
            await effect.start()
        elif effect.active:
            await effect.stop()


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ha = HomeAssistant(secret("HA_TOKEN"))
    ma = MusicAssistant(secret("MA_TOKEN"))
    client, autopair, store = await make_client(ma)
    effect = Effect(ha, client)
    client.add_visualizer_listener(effect.on_frames)

    tasks = [asyncio.create_task(ha.run()), asyncio.create_task(effect.breathe()),
             asyncio.create_task(controller(ha, effect)), asyncio.create_task(group_follower(ma, ha, effect))]
    await asyncio.wait_for(ha.connected.wait(), 30)
    await asyncio.sleep(2)  # let the initial state list arrive
    if ENABLE_ENTITY and ENABLE_ENTITY not in ha.states:
        LOG.warning("ENABLE_ENTITY %s does not exist in Home Assistant, the bridge will stay idle", ENABLE_ENTITY)
    for lamp in effect.entities:
        if lamp not in ha.states:
            LOG.warning("Lamp entity %s does not exist in Home Assistant", lamp)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def keep_connected() -> None:
        while True:
            try:
                if not client.connected:
                    LOG.info("Connecting to Sendspin at %s", SENDSPIN_URL)
                    await client.connect(SENDSPIN_URL)
                    await client.send_player_state(available=True, volume=0, muted=True)
                    LOG.info("Connected to Music Assistant")
                    asyncio.create_task(autopair.begin(store))
            except Exception as err:
                LOG.warning("Sendspin connect failed: %s", err)
            await asyncio.sleep(10)

    tasks.append(asyncio.create_task(keep_connected()))
    await stop.wait()
    LOG.info("Shutting down")
    await effect.stop()
    for t in tasks:
        t.cancel()
    await client.disconnect()
    await ha.close()


if __name__ == "__main__":
    asyncio.run(main())
