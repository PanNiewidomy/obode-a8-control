# obode A8+ cloud control (unofficial)

Reverse-engineered Python library and CLI to control an **obode A8+** robot vacuum
without the official mobile app. Everything goes through the vendor's cloud
(Robozone / Midea), the same way the official app does — no root, no firmware
modification, no local-network tricks.

> **Disclaimer:** This project is not affiliated with, endorsed by, or supported by
> obode, Robozone or Midea. Use it at your own risk and only with devices you own.
> The vendor may change or break the cloud API at any time.

## Features

- Robot status, battery level and online state (REST) plus live MQTT frames
- Start / pause / stop / return to dock / resume, suction and water levels
- Selective cleaning: rooms, rectangular zones, spot and manual (remote-control) moves
- Map editing: virtual walls, forbidden zones, mop-forbidden zones, room merge/split, rename
- Map download: raster + vectorized contours, robot and dock position, cleaning track
- Multiple maps, floor switching, map save/use/delete/overwrite, map reset
- Consumables (brushes, filter, sensor, mop), cleaning history, messages, OTA info
- Settings: voice packs and volume, DND, child lock, carpet mode, mop vibration,
  mop mode, dust emptying, electrolyzed water, elevator mode, laser and auto-OTA flags
- Automatic access-token refresh (refresh token is stored locally)

## How it works

```
                    HTTPS (JWT Bearer)                MQTT over TLS (client cert)
 CLI / library ──────────────────────► euprod.mzrobo.com ◄──────────┐
      │                                                             │
      │ HTTPS (x-token header)           topics:                    │
      └──────────────────────────► api-euca.midea.com               │
                                        device/<deviceId>/up    ◄───┴──► robot
                                        device/<deviceId>/down
```

| Channel | Endpoint | What it is for |
|---|---|---|
| REST | `https://euprod.mzrobo.com` | Login (JWT + refresh token), device list, MQTT client certificate (`/acl/user`), messages |
| Map API | `https://api-euca.midea.com` | Maps, rooms, walls, zones, track, history, consumables, voice packs, OTA |
| MQTT | `connect-de-prod.mzrobo.com:8883` | Mutual TLS. Commands are binary frames inside a JSON envelope |

Commands are binary frames (`AA … B8 …`) wrapped in a JSON envelope
`{"data":"<hex>","nonce":"<uuid>","version":1,"productId":"…"}` and published to
`device/<deviceId>/down`. State frames arrive on `device/<deviceId>/up`.
The frame format and full command table are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Quick start

Requirements: Python 3.9+, `paho-mqtt` 2.x, a robot bound to your vendor account
and internet access.

```bash
git clone https://github.com/panniewidomy/obode-a8-control.git
cd obode-a8-control
pip install -r requirements.txt
cp config.example.json config.json
```

1. **Log in** — tokens are saved to `secrets/tokens.json` and refreshed automatically:

   ```bash
   python cli.py login --email you@example.com
   ```

   (The password is prompted securely and is not stored.)

2. **Read your device data** and put `deviceId`, `userId` (the device's `ownerId`)
   and `productId` into `config.json`:

   ```bash
   python cli.py devices
   ```

3. **Download the MQTT client certificate** into `secrets/`:

   ```bash
   python cli.py acl
   ```

   This prints the broker host and port returned by the cloud — make sure the
   `mqtt` section of `config.json` matches (regional servers may differ).

4. **Provide the map `xToken`** — a UUID header used by the official app's
   device panel for your robot. It is not distributed with this repository;
   see [docs/OBTAINING_ACCESS.md](docs/OBTAINING_ACCESS.md#4-map-xtoken).

5. **Try it:**

   ```bash
   python cli.py status
   python cli.py start --fan high --water normal
   python cli.py pause
   python cli.py charge
   ```

## CLI overview

| Area | Commands |
|---|---|
| Setup | `login`, `acl`, `devices`, `token` |
| Control | `status`, `query`, `start`, `pause`, `stop`, `charge`, `continue`, `levels`, `manual`, `spot`, `rooms`, `rects` |
| Map editing | `walls`, `forbidden`, `mop-forbidden`, `room-merge`, `room-split`, `rename-room`, `rename-floor`, `map-manage`, `advanced-map`, `map-save`, `map-reset`, `floor-switch` |
| Settings | `carpet`, `vibrate`, `mop-mode`, `dnd`, `voice-volume`, `voice-style`, `voices`, `voice-current`, `child-lock`, `laser`, `elevator`, `electrolyzed`, `auto-ota`, `dust` |
| Data | `maps`, `map`, `mapdata`, `rooms-list`, `parts`, `parts-reset`, `history`, `record`, `ota`, `messages`, `flags`, `floor-state` |
| Generic | `send <action> --opts '<json>'` |

Every command supports `-h` (`python cli.py rooms -h`). Coordinates used by
`spot`, `rects`, `walls`, zones and room bounds are in the map grid units returned
by the map API.

Examples:

```bash
python cli.py rooms --rooms 1:1,2:2            # clean rooms 1 and 2 (room 2 twice)
python cli.py rects --rect 393,358,529,504     # clean a rectangular zone
python cli.py manual --direction forward       # one manual movement step
python cli.py spot --x 420 --y 380             # clean around a point
python cli.py map --out map.pgm                # export the raster map as PGM
python cli.py map --vector > map.json          # vectorized contours
python cli.py walls --wall 400,400,500,400     # replace virtual walls (no --wall = clear all)
python cli.py dnd --on --start 22:00 --end 08:00
```

## Library usage

```python
from obode import Obode

bot = Obode(".")                  # directory with config.json and secrets/
print(bot.state()["battery"])     # REST state + MQTT status
bot.send("start", {"fan": "high", "water": "normal", "mode": "auto"})

for room in bot.rooms():
    print(room["id"], room["name"], room["left"], room["top"], room["right"], room["bottom"])

vec = bot.map_vector()            # {"width", "height", "layers": [{"value", "loops"}]}
```

`bot.send(action, opts)` accepts every action listed in
[docs/PROTOCOL.md](docs/PROTOCOL.md#4-command-table); `obode.py` is the reference
implementation.

## Repository layout

```
obode.py                   core library (REST, MQTT, frames, maps, vectorization)
cli.py                     argparse command-line interface
config.example.json        template config — copy to config.json
requirements.txt           paho-mqtt
secrets/                   runtime credentials (git-ignored, only .gitkeep is tracked)
docs/OBTAINING_ACCESS.md   step-by-step: account login, tokens, certificate, x-token
docs/CLOUD_API.md          REST and map API endpoint reference
docs/PROTOCOL.md           MQTT topics, frame format, command table, map format
```

## Security notes

- `config.json` (device IDs, `userId`, `xToken`), `secrets/tokens.json`,
  `secrets/client_cert.pem` and `secrets/client_key.pem` are credentials or
  credential material that allow access to and control of the robot. They are
  listed in `.gitignore` — never commit them.
- `secrets/client_key.pem` and `secrets/tokens.json` are written with `0600`
  permissions.
- Analysis artifacts (`.har`, `.pcap*`, `.apk`, `.zip`, panel dumps, logs, map
  exports) are git-ignored too — they can contain tokens or your home layout.
- The library only talks to the hosts configured in `config.json`
  (`euprod.mzrobo.com`, `api-euca.midea.com`, `connect-de-prod.mzrobo.com`).

## Limitations

- **Cloud only:** the robot must be online and reachable by the vendor cloud.
- Tested on the obode A8+ (device type `0xB8`). Other Robozone models may share
  much of the protocol, but they are untested.
- The robot plans its own path inside a zone — you choose rooms/zones and their
  order (several rectangles/rooms), not arbitrary trajectories.
- Firmware quirks observed on the A8+: fan level `off` is ignored by the robot;
  there is no auto mop-lift command in this protocol revision; the cloud schedule
  API is read-only for this model.
- `xToken` is tied to the official app's panel build. If the vendor publishes a
  new panel version, the value may need to be refreshed.

## How this was reverse engineered

The REST endpoints, MQTT topics and the binary frame format were reconstructed
from the official mobile app and its device control panel, then confirmed by
testing frames on an obode A8+. The map data (`base64 + zlib` raster, track,
rooms, walls, zones) was decoded from map API responses. The raster is
vectorized in `obode.py` with marching squares, Ramer–Douglas–Peucker
simplification and Chaikin smoothing.

Day-to-day use does not require any packet interception — only the HTTPS
endpoints described in [docs/OBTAINING_ACCESS.md](docs/OBTAINING_ACCESS.md).

## Status and testing

- Login/refresh, device listing, `/acl/user` certificate download, state,
  status queries, map download/export, maps list, rooms, walls/zones, history,
  consumables, voice list, DND/flags/floor state and OTA info were exercised
  against an A8+ during development.
- Not every command is covered by automated tests and firmware versions differ.
  Commands that modify stored data deserve extra caution — in particular
  `map-reset`, `map-manage delete/overwrite/save`, `map-save`, `advanced-map`
  and `auto-ota`. Use them at your own risk.

## License

MIT — see [LICENSE](LICENSE).
