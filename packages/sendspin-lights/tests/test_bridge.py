import asyncio

import bridge


class FakeHA:
    def __init__(self):
        self.calls = []

    async def light(self, service, data):
        self.calls.append((service, data))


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
    service, data = ha.calls[0]
    assert service == "turn_on" and data["hs_color"][1] == 100


def test_peaks_are_ignored_while_beats_are_flowing():
    async def run():
        effect, ha = make_effect()
        effect._fire("beat")
        effect.last_cmd = 0  # pretend the rate limit has passed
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
