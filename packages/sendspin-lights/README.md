# sendspin-lights

Music-reactive lights for Home Assistant lights, driven by Music Assistant.

Music Assistant analyses the audio it plays and streams loudness, beat and peak events to
Sendspin "visualizer" clients about 3 seconds before the sound plays. This service is such a
client. It schedules one colour change per beat so it lands on the beat, minus the time Home
Assistant needs to reach the bulbs, and sets the brightness from how loud the track is at that
moment.

Image: `ghcr.io/jeppevinkel/sendspin-lights`

## How it works

1. Registers with Music Assistant as a silent Sendspin player and visualizer.
2. While the optional Home Assistant switch (`ENABLE_ENTITY`) is on and one of `FOLLOW_PLAYERS`
   is playing, it joins that player's group in Music Assistant. A player that is not a Sendspin
   device (for example one on Chromecast or AirPlay) plays over Sendspin, bridged, for as long
   as the bridge is in the group. Music Assistant picks the protocol again on the next play.
3. Per beat it calls `light.turn_on` on the lamp entities with the next hue and a brightness from
   the loudness. Without beats (a quiet or not yet analysed track) it falls back to peaks, then
   to slowly following the loudness.
4. When the music stops, or the switch is turned off, it leaves the group and restores the
   lights. Lights that were off first get the colour they remember reset to white, so the next
   plain "on" is not left on a party colour.

## White-only lights (floor lamps and the like)

Put a light that only has colour temperature (no colour) in `WHITE_ENTITIES`, not in
`LAMP_ENTITIES`. Home Assistant cannot show a hue on such a light. If you send it a colour anyway it
quietly converts the hue to some colour temperature, and the result is unrelated to the hue
(measured on a TRADFRI white-spectrum bulb: red 4000 K, yellow 3597 K, green 4000 K, blue 2538 K), so
it would jump between warm and cool at random.

White lights get their own effect on every beat: the brightness jumps to the beat's level, is
held for `PULSE_HOLD_S`, then fades most of the way down. The colour temperature sweeps slowly
between `WHITE_KELVIN_MIN` and `WHITE_KELVIN_MAX` as the colours of the other lights go round.
Without beats they follow the loudness like the coloured lights.

Each light is restored on its own when the music stops: lights that were on get their old level and
colour temperature back, lights that were off are reset and turned off.

## Requirements

- Music Assistant with the Sendspin provider (tested with 2.10.15) and an API token. To pair
  itself, the token needs to be allowed to configure players.
- Home Assistant and a long-lived access token.
- The `aiosendspin` version in `requirements.txt` must match the one bundled with your Music
  Assistant server, or the client may not connect.

## Run it

```
cp .env.example .env              # fill in the two tokens, URLs, lights and player names
cp compose.example.yaml compose.yaml
docker compose up -d
docker compose logs -f
```

### Pairing

On first start the client has to be paired with Music Assistant. With `AUTO_PAIR=1` (the default)
it does this itself: it starts the player setup flow for its own player through the Music
Assistant API and types in the code it shows, exactly as you would. This needs a token that may
configure players (an administrator's token does). If the token is not allowed to, or you set
`AUTO_PAIR=0`, the log shows `PAIRING CODE ...` and you approve the new player in Music Assistant
(Settings, Players) and enter the code by hand.

Keep the `/state` volume: the pairing lives there, and without it the client pairs again as a new
device. Then play something on a followed player.

## Limits

Measured with a Thread/Matter lamp of three colour bulbs, commands sent from Home Assistant:

| commands/s | bulb report median | p95 | lost |
|---|---|---|---|
| 1 | 107 ms | 143 ms | 0% |
| 2 | 104 ms | 164 ms | 0% |
| 3 | 105 ms | 158 ms | 0% |
| 4 | 421 ms | 477 ms | 1% |
| 8 | n/a | n/a | 92% |

A Zigbee (Zigbee2MQTT) white bulb took everything up to 6 commands per second with a steady
125 ms report time and no losses, so it has more headroom than the Thread lamp. The bulbs of one
Thread lamp change about 65 ms apart. After a burst at 8 per second the mesh needed
about two minutes to drain. `MIN_INTERVAL_S` keeps the bridge below this, so fast tempos get a
colour change on some beats, not all. Zigbee or Wi-Fi lights will have their own limits.

Only music played through a Sendspin player (or a player Music Assistant bridges to Sendspin)
can be followed. Audio that does not pass through Music Assistant cannot.

## Tuning

- Lights land late or early: change `OFFSET_MS` (positive = lights later). `LATENCY_MS` already
  compensates for the Home Assistant to bulb time.
- Too busy or too calm: `MIN_INTERVAL_S`, `HUE_STEP`, `MIN_BRIGHTNESS`, `MAX_BRIGHTNESS`.
- `DRY_RUN=1` logs the commands instead of sending them. `FORCE_ON=1` ignores the switch.

## Development

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

The tests also run inside every `docker build`, so a failing test stops the image from being built.
