import asyncio

import bridge


class FakeHA:
    def __init__(self):
        self.calls = []  # (service, data, entities)
        self.sent = []  # raw per-entity calls made through _send
        self.states = {}

    async def light(self, service, data, entities=None):
        # always (service, data, entities); None means the default lamp list
        self.calls.append((service, data, entities))

    async def _send(self, payload):
        self.sent.append(payload)


def make_effect():
    ha = FakeHA()
    effect = bridge.Effect(ha, client=None)
    effect.active = True
    return effect, ha


def test_urls_are_derived_from_the_configured_hosts():
    assert bridge.SENDSPIN_URL == "ws://ma.test:8927/sendspin"
    assert bridge.HA_WS == "ws://ha.test:8123/api/websocket"
    assert bridge.LAMP == ["light.a", "light.b"]


def test_brightness_default_until_there_is_history():
    effect, _ = make_effect()
    assert effect.brightness() == 70


def test_brightness_follows_loudness_within_the_recent_range():
    effect, _ = make_effect()
    effect.loud_hist.extend(range(30000, 50000, 100))  # 200 values, 30000..49900
    effect.loud = 30000
    assert effect.brightness() == bridge.MIN_BRIGHTNESS
    effect.loud = 49900
    assert effect.brightness() == bridge.MAX_BRIGHTNESS
    effect.loud = 40000
    assert bridge.MIN_BRIGHTNESS < effect.brightness() < bridge.MAX_BRIGHTNESS


def test_brightness_default_when_loudness_is_flat():
    effect, _ = make_effect()
    effect.loud_hist.extend([40000] * 100)
    effect.loud = 40000
    assert effect.brightness() == 70


def test_commands_are_rate_limited():
    async def run():
        effect, ha = make_effect()
        for _ in range(5):
            effect._fire("beat")  # all within the minimum interval
        await asyncio.sleep(0.05)
        return effect, ha

    effect, ha = asyncio.run(run())
    assert len(ha.calls) == 1
    assert effect.skipped == 4
    service, data, entities = ha.calls[0]
    assert service == "turn_on" and data["hs_color"][1] == 100 and entities == ["light.a", "light.b"]


def test_peaks_are_ignored_while_beats_are_flowing():
    async def run():
        effect, ha = make_effect()
        effect._fire("beat")
        for g in effect.groups:
            g.last_cmd = 0  # pretend the rate limit has passed
        effect._fire("peak")
        await asyncio.sleep(0.05)
        return ha

    assert len(asyncio.run(run()).calls) == 1


def test_peaks_drive_the_lights_when_there_are_no_beats():
    async def run():
        effect, ha = make_effect()
        effect._fire("peak")
        await asyncio.sleep(0.05)
        return ha

    assert len(asyncio.run(run()).calls) == 1


def test_nothing_is_sent_while_inactive():
    async def run():
        effect, ha = make_effect()
        effect.active = False
        effect._fire("beat")
        await asyncio.sleep(0.05)
        return ha

    assert asyncio.run(run()).calls == []


def test_secret_reads_a_key_value_file_or_a_bare_token(tmp_path, monkeypatch):
    kv = tmp_path / "kv"
    kv.write_text("SOME_TOKEN=abc123\n")
    bare = tmp_path / "bare"
    bare.write_text("xyz789\n")
    monkeypatch.delenv("T1", raising=False)
    monkeypatch.setenv("T1_FILE", str(kv))
    assert bridge.secret("T1") == "abc123"
    monkeypatch.setenv("T1_FILE", str(bare))
    assert bridge.secret("T1") == "xyz789"
    monkeypatch.setenv("T1", "direct")
    assert bridge.secret("T1") == "direct"


# ---------------------------------------------------------------- automatic pairing
import aiohttp  # noqa: E402


class FakeMA:
    """Stands in for MusicAssistant.api with scripted answers per command."""

    def __init__(self, answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []

    async def api(self, session, command, **args):
        self.calls.append((command, args))
        answer = self.answers[command].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def pair(ma, *codes):
    async def run():
        ap = bridge.AutoPair(ma, "peer-1")
        for code, grouped in codes:
            await ap.on_code(code, grouped)
        return ap

    return asyncio.run(run())


def test_autopair_starts_the_flow_and_submits_the_displayed_code():
    ma = FakeMA({
        "config/players/setup": [{"type": "form", "flow_id": "f1", "step_id": "enter_pin"}],
        "config/flows/submit": [{"type": "progress", "step_id": "confirming"}],
    })
    ap = pair(ma, ("123456", "123-456"))
    assert ma.calls == [
        ("config/players/setup", {"player_id": "peer-1"}),
        ("config/flows/submit", {"flow_id": "f1", "values": {"pairing_pin": "123-456"}}),
    ]
    assert ap.flow_id == "f1"  # still confirming


def test_autopair_does_nothing_when_there_is_nothing_to_pair():
    ma = FakeMA({"config/players/setup": [{"type": "abort", "reason": "already_paired"}]})
    pair(ma, ("123456", "123-456"))
    assert [c for c, _ in ma.calls] == ["config/players/setup"]


def test_autopair_retries_with_the_next_code_on_the_same_flow():
    form_error = {"type": "form", "flow_id": "f1", "errors": {"base": "pin mismatch"}}
    ma = FakeMA({
        "config/players/setup": [{"type": "form", "flow_id": "f1", "step_id": "enter_pin"}],
        "config/flows/submit": [form_error, {"type": "progress"}],
    })
    pair(ma, ("111111", "111-111"), ("222222", "222-222"))
    submits = [a for c, a in ma.calls if c == "config/flows/submit"]
    assert [s["values"]["pairing_pin"] for s in submits] == ["111-111", "222-222"]
    assert [c for c, _ in ma.calls].count("config/players/setup") == 1


def test_autopair_survives_a_refused_token():
    refused = aiohttp.ClientResponseError(request_info=None, history=(), status=403)
    ma = FakeMA({"config/players/setup": [refused]})
    ap = pair(ma, ("123456", "123-456"))
    assert ap.flow_id is None  # no exception escaped, a person can still approve it


def test_autopair_ignores_the_end_of_the_exchange_and_the_off_switch(monkeypatch):
    ma = FakeMA({})
    pair(ma, (None, None))
    monkeypatch.setattr(bridge, "AUTO_PAIR", False)
    pair(ma, ("123456", "123-456"))
    assert ma.calls == []


class FakeStore:
    def __init__(self, records):
        self.records = records

    async def list_records(self):
        return self.records


def begin(ma, store, monkeypatch):
    async def fast_sleep(_):
        return None

    monkeypatch.setattr(bridge.asyncio, "sleep", fast_sleep)

    async def run():
        ap = bridge.AutoPair(ma, "peer-1")
        await ap.begin(store)
        return ap

    return asyncio.run(run())


def test_begin_starts_the_flow_when_not_paired(monkeypatch):
    ma = FakeMA({"config/players/setup": [{"type": "form", "flow_id": "f9", "step_id": "enter_pin"}]})
    ap = begin(ma, FakeStore([]), monkeypatch)
    assert ap.flow_id == "f9"
    assert [c for c, _ in ma.calls] == ["config/players/setup"]


def test_begin_leaves_an_already_paired_client_alone(monkeypatch):
    ma = FakeMA({})
    ap = begin(ma, FakeStore(["record"]), monkeypatch)
    assert ap.flow_id is None and ma.calls == []


def test_begin_retries_until_music_assistant_knows_the_player(monkeypatch):
    ma = FakeMA({"config/players/setup": [
        RuntimeError("player not found"),
        {"type": "form", "flow_id": "f2", "step_id": "enter_pin"},
    ]})
    ap = begin(ma, FakeStore([]), monkeypatch)
    assert ap.flow_id == "f2"
    assert len(ma.calls) == 2


# ---------------------------------------------------------------- white-only lights
def test_beat_pulses_the_white_lights_and_fades_them(monkeypatch):
    monkeypatch.setattr(bridge, "WHITE", ["light.stand"])
    monkeypatch.setattr(bridge, "PULSE_HOLD_S", 0.01)

    async def run():
        effect, ha = make_effect()
        effect._fire("beat")
        await asyncio.sleep(0.1)
        return ha

    calls = asyncio.run(run()).calls
    lamp = [c for c in calls if c[2] == ["light.a", "light.b"]]
    white = [c for c in calls if c[2] == ["light.stand"]]
    assert len(lamp) == 1 and "hs_color" in lamp[0][1]
    assert len(white) == 2
    peak, fade = white[0][1], white[1][1]
    assert "hs_color" not in peak and peak["transition"] == 0
    assert bridge.WHITE_KELVIN_MIN <= peak["color_temp_kelvin"] <= bridge.WHITE_KELVIN_MAX
    assert fade["brightness_pct"] < peak["brightness_pct"] and fade["transition"] > 0


def test_nothing_is_pulsed_without_white_lights():
    async def run():
        effect, ha = make_effect()
        effect._fire("beat")
        await asyncio.sleep(0.05)
        return ha

    assert all(c[2] == ["light.a", "light.b"] for c in asyncio.run(run()).calls)


def test_white_sweep_stays_in_range_and_is_continuous():
    effect, _ = make_effect()
    values = []
    for hue in range(0, 721, 5):
        effect.hue = hue % 360
        values.append(effect.kelvin())
    assert min(values) >= bridge.WHITE_KELVIN_MIN and max(values) <= bridge.WHITE_KELVIN_MAX
    # no snap back: neighbouring steps never jump by more than a few percent of the range
    assert max(abs(a - b) for a, b in zip(values, values[1:])) < (bridge.WHITE_KELVIN_MAX - bridge.WHITE_KELVIN_MIN) * 0.1


def test_restore_decides_per_light_not_for_the_whole_group(monkeypatch):
    """The stand was on and the lamp bulbs were off: only the stand may be turned on afterwards."""
    monkeypatch.setattr(bridge, "DRY_RUN", False)

    async def fast(_):
        return None

    monkeypatch.setattr(bridge.asyncio, "sleep", fast)

    async def run():
        effect, ha = make_effect()
        effect.snapshot = {
            "light.stand": {"state": "on", "attributes": {"brightness": 200, "color_mode": "color_temp",
                                                           "color_temp_kelvin": 2702}},
            "light.bulb": {"state": "off", "attributes": {}},
            "light.gone": {},
        }
        await effect.stop()
        return ha

    ha = asyncio.run(run())
    restored = [(p["target"]["entity_id"], p["service_data"]) for p in ha.sent]
    assert restored == [("light.stand", {"brightness": 200, "transition": 1, "color_temp_kelvin": 2702})]
    # the light that was off is reset to white and turned off again, the unknown one is left alone
    assert [c[0] for c in ha.calls] == ["turn_on", "turn_off"]
    assert all(c[2] == ["light.bulb"] for c in ha.calls)


# ---------------------------------------------------------------- rotating and white-mode groups
def fire_beats(effect, count, gap=0.0):
    async def run():
        for _ in range(count):
            effect._fire("beat")
            if gap:
                await asyncio.sleep(gap)
        await asyncio.sleep(0.05)

    asyncio.run(run())


def three_bulbs(monkeypatch, pattern="rotate", mode="color"):
    monkeypatch.setattr(bridge, "LAMP", ["light.b1", "light.b2", "light.b3"])
    monkeypatch.setattr(bridge, "LAMP_PATTERN", pattern)
    monkeypatch.setattr(bridge, "LAMP_MODE", mode)
    return make_effect()


def test_rotating_group_sends_each_beat_to_the_next_bulb_only(monkeypatch):
    effect, ha = three_bulbs(monkeypatch)
    for g in effect.groups:
        g.min_interval = 0  # only the order matters here
    fire_beats(effect, 4)
    assert [c[2] for c in ha.calls] == [["light.b1"], ["light.b2"], ["light.b3"], ["light.b1"]]


def test_rotating_group_is_allowed_proportionally_more_commands(monkeypatch):
    effect, _ = three_bulbs(monkeypatch)
    (group,) = effect.groups
    assert abs(group.min_interval - bridge.MIN_INTERVAL_S / 3) < 1e-9
    effect2, _ = three_bulbs(monkeypatch, pattern="all")
    assert effect2.groups[0].min_interval == bridge.MIN_INTERVAL_S


def test_rotating_group_uses_every_beat_at_a_tempo_the_plain_group_would_drop(monkeypatch):
    # beats 0.15 s apart (400 BPM, far beyond music, just to prove the rate budget)
    effect, ha = three_bulbs(monkeypatch)
    fire_beats(effect, 5, gap=0.15)
    assert len(ha.calls) == 5
    effect_all, ha_all = three_bulbs(monkeypatch, pattern="all")
    fire_beats(effect_all, 5, gap=0.15)
    assert len(ha_all.calls) < 5


def test_each_bulb_of_a_rotating_group_gets_its_own_hue(monkeypatch):
    effect, ha = three_bulbs(monkeypatch)
    for g in effect.groups:
        g.min_interval = 0
    fire_beats(effect, 3)
    hues = [c[1]["hs_color"][0] for c in ha.calls]
    assert len(set(hues)) == 3


def test_colour_bulbs_can_be_run_in_white_mode(monkeypatch):
    effect, ha = three_bulbs(monkeypatch, pattern="all", mode="white")
    fire_beats(effect, 1)
    assert all("hs_color" not in c[1] for c in ha.calls)
    assert ha.calls[0][1]["brightness_pct"] > 0 and ha.calls[0][2] == ["light.b1", "light.b2", "light.b3"]


def test_colour_temperature_is_changed_rarely(monkeypatch):
    monkeypatch.setattr(bridge, "WHITE", ["light.stand"])
    monkeypatch.setattr(bridge, "LAMP", [])
    monkeypatch.setattr(bridge, "PULSE_HOLD_S", 0.0)
    monkeypatch.setattr(bridge, "WHITE_KELVIN_EVERY_S", 4.0)
    effect, ha = make_effect()
    effect.groups[0].min_interval = 0
    fire_beats(effect, 6)
    peaks = [c[1] for c in ha.calls if c[1]["transition"] == 0]
    assert len(peaks) == 6
    assert sum("color_temp_kelvin" in p for p in peaks) == 1  # only the first one


def test_modes_and_patterns_are_validated():
    import subprocess, sys, os
    env = dict(os.environ, LAMP_PATTERN="sideways")
    r = subprocess.run([sys.executable, "-c", "import bridge"], env=env, cwd=os.path.dirname(bridge.__file__),
                       capture_output=True, text=True)
    assert r.returncode != 0 and "LAMP_PATTERN" in (r.stderr + r.stdout)
