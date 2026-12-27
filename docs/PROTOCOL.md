# MQTT & frame protocol

This is the binary protocol used between the vendor cloud and the robot, as
reconstructed from the official mobile app and its device panel, and verified
on an obode A8+.

---

## 1. MQTT transport

| Property | Value |
|---|---|
| Broker | `connect-de-prod.mzrobo.com:8883` (use `serverAddress`/`port` from `/acl/user`) |
| Protocol | MQTT 3.1.1 over TLS with mutual authentication |
| TLS | client certificate + key from `/acl/user` (`secrets/client_cert.pem`, `secrets/client_key.pem`) |
| Username | `userId` = device `ownerId` |
| Password | `<int(deviceId, 16)>-<unix timestamp in ms>` (decimal form of the hex deviceId) |
| Client id | any unique string (the library uses `<clientId>-<random 6 hex>`) |
| Subscribe | `device/<deviceId>/up` (QoS 0) |
| Publish | `device/<deviceId>/down` (QoS 0) |

Both directions wrap the raw frame in a JSON envelope:

```json
{
  "data": "<hex-encoded frame>",
  "nonce": "<uuid4>",
  "version": 1,
  "productId": "<productId>"
}
```

`productId` is the device's `product.productId` from `/app/devices` (a 16-hex
character product identifier, the same for every unit of a model).

---

## 2. Frame format

```
offset  size  value
 0       1    0xAA              start byte
 1       1    0x0A + len(body)  length byte
 2       1    0xB8              device type (obode A8+)
 3..8    6    00 00 00 00 00 00
 9       1    msgType           2 = control, 3 = query/request
10..     N    body              body[0] = command id, then parameters
last    1    checksum          (-(sum of bytes 1..9 + sum(body))) & 0xFF
```

Notes:

- The six zero bytes at offsets 3–8 are always zero on this device.
- Checksum is the two's complement of the byte sum of the frame excluding
  `0xAA` and the checksum itself: `checksum = (~s + 1) & 0xFF`.
- `build_body(cmd, params, length)` in `obode.py` builds the body:
  - byte 0 is the command id,
  - parameters are addressed with 1-based **keys**: key `11` → `body[1]`,
    key `12` → `body[2]`, …, key `N` → `body[N - 10]`,
  - values are masked to one byte (`& 0xFF`); 16-bit coordinates are sent
    little-endian in two consecutive keys.
- The body is zero-padded to `max(length, max(key - 9))` bytes.

### Example — status query

```python
build_frame(3, build_body(0x32, {11: 1}, 2))
# -> aa 0c b8 00 00 00 00 00 00 03 32 01 06
```

---

## 3. Value tables

| Table | Values |
|---|---|
| `FAN` | `off`=0, `soft`=1, `normal`=2, `high`=3, `low`=4 |
| `WATER` | `off`=0, `low`=1, `normal`=2, `high`=3 |
| `STOP` | `charge`=1, `stop`=3, `pause`=27, `continue`=28 |
| `DIRECTIONS` | `forward`=1, `back`=2, `left`=3, `right`=4 |
| `MODES` | `none`=0, `random`=1, `arc`=2, `edge`=3, `emphases`=4, `screw`=5, `bed`=6, `wide_screw`=7, `auto`=8, `area`=9, `zone_index`=10, `zone_rect`=11, `path`=12 |

Firmware quirk: fan level `off` (0) is ignored by the A8+ — suction cannot be
disabled with this command.

---

## 4. Command table

All control commands use `msgType = 2` and command id `0x22`. Keys below are the
parameter keys described above (key 11 = first parameter byte).

| Action | Key 11 | Other keys | Notes |
|---|---|---|---|
| `start` | 2 | 12=0, 13=2, 15=`mode`, 16=`fan`, 18=`water` | Body length 11 |
| `charge` | 1 | — | Return to dock and charge |
| `stop` | 3 | — | |
| `pause` | 27 | — | |
| `continue` | 28 | — | Resume a paused job |
| `levels` | 4 | 12=`fan`, 14=`water`, 15=1 | Body length 5 |
| `manual` | 2 | 13=1, 14=`direction` | Single remote-control move, body length 11 |
| `voice_volume` | 10 | 12=volume (0–100) | |
| `voice_style` | 11 | 12=voice id | See `voices()` / `voice/list` |
| `carpet` | 12 | 12=0/1 | Carpet boost mode |
| `spot` | 14 | 12..13=`x` (u16 LE), 14..15=`y` (u16 LE) | Clean around a map point |
| `rects` | 15 | 12=count; 9 keys per rect starting at key 13: index, `left`(u16 LE), `top`(u16 LE), `right`(u16 LE), `bottom`(u16 LE); repeat count right after the last rect | Max ~16 rectangles |
| `walls` | 16 | 12=count; 9 keys per wall from key 13: index, `x1`,`y1`,`x2`,`y2` (u16 LE each) | Replaces the whole wall list; count 0 clears |
| `forbidden` | 17 | 12=count; 9 keys per zone from key 13: index, `left`,`top`,`right`,`bottom` (u16 LE each) | Replaces the whole list |
| `advanced_map` | 18 | 12=0/1 | Advanced map mode |
| `map_save` | 19 | 12=value | Map save command |
| `map_manage` | 20 | 12=mode (`1`=use, `2`=delete, `3`=save, `4`=overwrite), 13=map id | Multimap operations |
| `rooms` | 2 | 13=2, 15=10, 16=`fan`, 18=`water`; from key 20: pairs (`id`, `times`) | Up to 10 rooms; selective room cleaning |
| `room_merge` | 22 | 12=count, ids starting at key 13 | Merge rooms |
| `room_split` | 23 | 12..13=`x1`, 14..15=`y1`, 16..17=`x2`, 18..19=`y2` (u16 LE), 20=room id (optional) | Split a room with a line |
| `mop_mode` | 24 | 12=0 efficient / 1 careful | |
| `vibrate` | 25 | 12=0/1 | Mop vibration |
| `mop_forbidden` | 29 | Same layout as `forbidden` | Mop-forbidden zones |
| `floor_switch` | 32 | 12=floor | Multi-floor switch |
| `electrolyzed` | 34 | 12=0/1 | Electrolyzed water |
| `dust` | 37 | 12=mode (`1`=manual, `2`=auto_count, `3`=time), 13=value | Dust emptying / station settings |
| `auto_ota` | 38 | 12=0/1 | Automatic OTA |
| `child_lock` | 50 | 12=0/1 | |
| `elevator` | 69 | 12=0/1 | Elevator mode |
| `laser` | 70 | 12=0/1 | Laser/obstacle-avoidance feature flag |
| `dnd` | 6 | 12=on, 13=startHour, 14=startMin, 15=endHour, 16=endMin | Do-not-disturb schedule |

`obode.Obode.send(action, opts)` implements every action above and returns
`{"frame": "<hex>"}`.

---

## 5. Query frames and responses

Query frames use `msgType = 3`. `obode._query_frame(cmd, sub)` sends
`build_body(cmd, {11: sub}, 2)` (or length 1 when `sub` is `None`) and waits for
a matching response on `device/<deviceId>/up`.

Response frames may carry the command/subcommand bytes either at offsets 10/11
or 11/12 — the matcher in `obode._frame_matches` checks both.

| Query | Frame body | Parsed from response |
|---|---|---|
| `query` (status) | `0x32`, key 11=1 | Rust state; the library's `state()` uses REST for battery/status |
| DND state | `0x32`, key 11=5 | `f[12]` enabled, `f[13]` startHour, `f[14]` startMin, `f[15]` endHour, `f[16]` endMin |
| Feature flags | `0x32`, key 11=6 | `f[12]`: bit0 showRoomMode, bit3 roomMerge, bit5 mopForbidden, bit6 splitRoomOneKey, bit7 multfloorSupport; `f[13]`: bit5 mapSaveSupport, bit7 childLockSupport |
| Floor state | `0x32`, key 11=8 | `f[12]` multfloor, `f[13]` relatedFloor, `f[14]` floorCount, `f[15]` maxFloor, `f[16]` floorset1 |
| Charger position | `0x35`, key 11=8 | Reply contains `35 08` followed by `x` (u16 big-endian) and `y` (u16 big-endian) |
| Selected voice | `0x36` (no sub) | `f[11]` voice id |

Additional keys were observed in the official app's device panel but are **not
implemented** in this library (untested): find robot (`0x35`, key 11=7),
robot resume (`0x32`, key
11=9), version compatibility (`0x32`, key 11=7), create whole map (key 33),
floor sync (key 40), map merge (key 21), factory reset (key 7), map save modes
(`0x35`, key 16 / key 19).

---

## 6. Map data formats

The map API returns `base64(zlib(...))` data; exact shapes are described in
[CLOUD_API.md](CLOUD_API.md#data-formats). Summary:

- **Raster map** — `info_map ... x0 y0 x1 y1 <base64(zlib)>`; one byte per cell,
  row-major, stride `w+1`, `h+1` rows. Values: `0` empty, `1` floor, `2`–`9`
  region/segmentation layers, `99` walls/obstacles.
- **Track** — base64+zlib string of comma-separated integer triples `(x, y, …)`.
- **Virtual walls** — integers in groups of 4: `x1 y1 x2 y2`.
- **Zones** (forbidden / mop-forbidden) — integers in groups of 8 (four corners).
- **Partition** — `map_zone ... <count>` followed by 5 integers per room:
  `id x1 y1 x2 y2`.

### Vectorization

`Obode._vectorize()` turns the raster into crisp polygons:

1. For each cell value (`1, 5, 2, 3, 4, 6, 7, 8, 9, 99`) build a binary mask.
2. Extract contours with marching squares (with saddle disambiguation by cell
   centre).
3. Simplify each loop with Ramer–Douglas–Peucker (`eps = 0.18` for walls `99`,
   `0.32` for other layers).
4. Drop tiny loops by area (`< 0.8` for walls, `< 0.6` otherwise).
5. Smooth large loops with one iteration of Chaikin corner cutting.
6. Return `{"width", "height", "layers": [{"value", "loops": [[[x, y], ...]]}]}`.

Coordinates are in map-grid cells (floating point after smoothing).

---

## 7. Known limitations

- The robot plans the trajectory inside a selected area; only the selection and
  order of rooms/rectangles can be controlled remotely.
- No auto mop-lift command exists in this protocol revision.
- The cloud schedule API is read-only for the A8+; there is no create-task
  command in this library.
- The cloud is the only transport: the robot must be online.
