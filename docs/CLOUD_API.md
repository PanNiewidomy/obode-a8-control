# Cloud API reference

Everything in this file was reconstructed from the official mobile app and its
device panel, and verified against an obode A8+.

All JSON responses follow the same envelope:

```json
{ "errorCode": "0", "msg": "success", "reason": "success", "data": ... }
```

`errorCode` `"0"` means success. The library reads `data` and raises on error
codes or HTTP errors.

---

## 1. Robozone REST API

Base URL: `https://euprod.mzrobo.com`
Authentication: `Authorization: Bearer <accessToken>` (except login/refresh).

| Method | Path | Body / query | Purpose |
|---|---|---|---|
| POST | `/auth/login/email-password` | query `clientId`; JSON `{"email","password"}` | Returns `accessToken`, `refreshToken`, `expiresIn`, `tokenType`, `userId`, `clientId` |
| GET | `/auth/refresh-token` | query `refreshToken` | Returns a fresh token object (same shape as login) |
| GET | `/app/devices` | query `version=1` | Devices on the account: `deviceId`, `nickname`, `ownerId`, `connected`, `sn`, `state`, `product`, `panel` |
| GET | `/acl/user` | — | MQTT credentials: `clientId`, `serverAddress`, `port`, `authType`, `certificatePem`, `publicKey`, `privateKey` |
| POST | `/message-center/api/v1/app2pro/messages/classifications/statistics` | JSON `{"startUtcTimeStamp":0,"size":20,"page":1,"messageClassification":"ALERT"}` | Message center (classifications `ALERT`, `SYSTEM`); optional `Accept-Language` header |
| — | `/v3/app2pro/x9/reserve/task/...` | — | Cloud schedule list/toggle. Only listing and enabling were observed; the A8+ cloud does not expose task creation, so scheduling is not implemented in this repo |
| — | `/ota2/app/version/latest`, `/remote-config`, `/products` | — | Seen in app traffic; not needed by this library |

### `/app/devices` device object (relevant fields)

```json
{
  "deviceId": "…",
  "nickname": "…",
  "ownerId": "…",
  "owner": true,
  "connected": true,
  "sn": "…",
  "state": {
    "id": "…", "state": "…", "cleaningType": "…",
    "batteryLevel": 100, "battery": "…",
    "fanLevel": "3", "waterLevel": "1",
    "cleanMissionState": "…", "cleanProgress": "…",
    "autoType": "default", "deviceFault": {}
  },
  "product": {
    "productId": "…", "productName": "…", "productModel": "A8+",
    "brand": "…", "categoryCode": "robot", "platform": "robozone",
    "stationType": "no_station", "support5G": false
  }
}
```

`obode.Obode.state()` combines this REST state with the live MQTT status and the
last frame received on `device/<deviceId>/up`.

---

## 2. Midea device / map API

Base URL: `https://api-euca.midea.com`
Headers (every request):

```
Content-Type:  application/json
x-token:       <xToken for your device's official panel>
x-timestamp:   <unix time in milliseconds>
x-mz-mfr:      meizhi
```

The library also sends `Authorization: Bearer <accessToken>`; the panel itself
only uses `x-token`.

Most endpoints are `POST` with a JSON body that includes the device identity:

```json
{ "deviceId": "<deviceId>", "userId": "<ownerId>", ...endpoint-specific fields }
```

### Endpoints

| Method | Path | Extra body fields | Purpose |
|---|---|---|---|
| POST | `/v2/app2pro/m7/map/whole/get` | `index: 0` | Current map (see map format below) |
| POST | `/v2/app2pro/m7/map/list` | — | All stored maps. Each entry includes the map raster and the `virtual`, `forbidden`, `mopForbidden`, `partition`, `room` data |
| POST | `/v2/app2pro/m7/track/whole/get` | `index: 0` | Cleaning track points |
| POST | `/v2/app2pro/m7/virtual/get` | — | Virtual walls |
| POST | `/v2/app2pro/m7/forbidden/get` | — | Forbidden zones |
| POST | `/v2/app2pro/m7/mop/forbidden/get` | — | Mop-forbidden zones |
| POST | `/v2/app2pro/m7/partition/get` | — | Room partition string |
| POST | `/v2/app2pro/m7/partition/room/get` | — | Room names as a JSON object `{"<roomId>": "<name>"}` |
| POST | `/v2/app2pro/m7/partition/room/update` | `roomNo`, `roomName` | Rename a room |
| POST | `/v2/app2pro/m7/floor/update` | `floorNo`, `floorName` | Rename a floor/map |
| POST | `/v2/app2pro/m7/map/reset` | — | Reset the current map |
| POST | `/v2/app2pro/m7/parts/info` | — | Consumables counters and warnings |
| POST | `/v2/app2pro/m7/parts/reset` | `type` | Reset a consumable counter |
| POST | `/v2/app2pro/m7/clean/record/year/get` | `record_from:"1"`, `record_to:"3"`, `end_month:"YYYY-MM-01"` | Cleaning history for a month |
| POST | `/v2/app2pro/m7/clean/record/{recordId}` | — | Single cleaning record details |
| GET | `/v2/app2pro/m7/voice/list` | — | Voice packs available for the device |
| POST | `/v2/ota/status/get` | `applianceID`, `appVersion`, `userId` | OTA status for app, firmware and module |

### Data formats

#### Map payload

`data` is a whitespace-separated string:

```
info_map <tokens...> <x0> <y0> <x1> <y1> <base64(zlib(raster))>
```

- `x0, y0, x1, y1` are map bounds; `w = x1 - x0`, `h = y1 - y0`.
- Decoded raster length is usually `(w + 1) * (h + 1)` — the raster is stored with
  stride `w + 1` and `h + 1` rows; the last column and row are padding. If the
  length is not `(w+1)*(h+1)`, the library derives the width from
  `len % (h + 1) == 0`.
- The raster is row-major, one byte per cell, top-left origin.
- Cell values observed on the A8+:

  | Value | Meaning (observed / inferred) |
  |---|---|
  | `0` | empty / not part of the map |
  | `1` | free floor area |
  | `2`–`9` | region / segmentation layers (rooms, sub-areas, secondary zones) |
  | `99` | walls and obstacles (thick outlines) |

  The library vectorizes each value separately. Exact semantics of values `2`–`9`
  are only partially known — treat them as separate layers.

- Example on the tested A8+: `w = 254`, `h = 268` cells.

#### Track points

`data` is `base64(zlib("<n>,<n>,<n>,..."))`. Numbers come in triples
(`x, y, extra`); the library keeps `(x, y)` from each triple. The last point is
the current robot position; `0x35/8` returns the dock position (see PROTOCOL.md).

#### Virtual walls

`data` is a string of integers, four per wall: `x1 y1 x2 y2`.

#### Forbidden / mop-forbidden zones

`data` is a string of integers, eight per zone: four corners `(x, y)` in order.
The library converts each group of eight into a bounding box
`{left, top, right, bottom}`.

#### Room partition

`data` is a whitespace-separated string starting with `map_zone`, where token
index 7 is the room count and is followed by five integers per room:

```
map_zone ... <count>  id x1 y1 x2 y2  id x1 y1 x2 y2  ...
```

Room names come from `partition/room/get`.

> Coordinates accepted by command frames (`spot`, `rects`, walls, zones, room
> bounds) are in the same grid units as these map coordinates.
