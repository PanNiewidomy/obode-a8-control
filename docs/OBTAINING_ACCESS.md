# Obtaining access — step by step

This guide shows how to get everything the library needs to talk to your robot:

1. an account session (access + refresh token),
2. your `deviceId`, `userId` and `productId`,
3. an MQTT client certificate and key,
4. the map API `xToken`.

All of it comes from regular HTTPS endpoints of the vendor cloud — no packet
interception is needed for day-to-day setup.

> Only use this with a robot and account that belong to you. Never commit
> `config.json` or anything inside `secrets/` — both contain credentials or
> credential material.

---

## 0. Before you start

- Your robot must be added to the official mobile app and be online.
- The account should have **e-mail + password** login enabled. Accounts created
  only through Google or a phone number have no e-mail/password pair, so the
  `/auth/login/email-password` flow does not apply to them.
- The examples below use `curl`; the CLI does all of this for you
  (`python cli.py login`, `devices`, `acl`).

Base URLs:

| Service | Base URL |
|---|---|
| Robozone REST | `https://euprod.mzrobo.com` |
| Midea map/device API | `https://api-euca.midea.com` |

---

## 1. Log in and get tokens

```bash
curl -s -X POST "https://euprod.mzrobo.com/auth/login/email-password?clientId=4f81da14dafda0ba86442dff4d03467a" \
  -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"your-password"}'
```

A successful response looks like:

```json
{
  "errorCode": "0",
  "msg": "success",
  "data": {
    "accessToken": "<jwt>",
    "refreshToken": "<refresh token>",
    "expiresIn": 3600000,
    "tokenType": "Bearer",
    "userId": "<account id returned by auth>",
    "clientId": "4f81da14dafda0ba86442dff4d03467a"
  }
}
```

- `accessToken` is a JWT valid for about 1 hour.
- `refreshToken` is long-lived (~30 days) and is the valuable credential.
- `expiresIn` is sometimes epoch milliseconds and sometimes a number of seconds;
  the library normalises both (`obode.Obode._norm_expiry`).

Refresh without a password (this is what the library does automatically a
couple of minutes before expiry):

```bash
curl -s "https://euprod.mzrobo.com/auth/refresh-token?refreshToken=<refreshToken>"
```

The library stores the token objects in `secrets/tokens.json` as a list and
always uses the last entry. `python cli.py login --email you@example.com`
performs the login, prompts for the password and writes the file for you.

> **About `clientId`:** `4f81da14dafda0ba86442dff4d03467a` is the public OAuth
> client id of the official mobile app (it is the same for all users and is not
> a secret). It is also returned in every token response — you can read it back
> from the `clientId` field in `secrets/tokens.json`.

---

## 2. Find your device

```bash
curl -s "https://euprod.mzrobo.com/app/devices?version=1" \
  -H "Authorization: Bearer <accessToken>"
```

Each device entry contains (abridged):

```json
{
  "deviceId": "<24 hex chars>",
  "nickname": "…",
  "ownerId": "<24 hex chars>",
  "owner": true,
  "connected": true,
  "sn": "…",
  "state": { "batteryLevel": 100, "state": "…", "fanLevel": "…", "waterLevel": "…" },
  "product": {
    "productId": "<16 hex chars>",
    "productModel": "A8+"
  }
}
```

`python cli.py devices` prints a compact summary with the fields you need.

Fill the config fields from this response:

| Config field | Value |
|---|---|
| `deviceId` | `deviceId` |
| `userId` | `ownerId` of the device (this is **not** necessarily the `userId` returned by the auth response) |
| `productId` | `product.productId` |

---

## 3. MQTT certificate and key

The MQTT broker uses mutual TLS. The client certificate and key are issued per
user by the cloud:

```bash
curl -s "https://euprod.mzrobo.com/acl/user" \
  -H "Authorization: Bearer <accessToken>"
```

Response `data` contains:

| Field | Meaning |
|---|---|
| `clientId` | equals the device `ownerId` |
| `serverAddress` | broker host, e.g. `connect-de-prod.mzrobo.com` |
| `port` | broker port, e.g. `8883` |
| `authType` | `1` = client certificate |
| `certificatePem` | PEM client certificate |
| `publicKey` | PEM public key |
| `privateKey` | PEM private key |

Save the PEM blocks to:

```
secrets/client_cert.pem   ← certificatePem
secrets/client_key.pem    ← privateKey   (chmod 600)
```

`python cli.py acl` does this automatically and prints `clientId`,
`serverAddress` and `port`. Put the broker host/port into the `mqtt` section of
`config.json` — if the returned values differ from the defaults, the returned
ones are authoritative.

How the client authenticates to the broker (implemented in `obode.py`):

```
transport : MQTT 3.1.1 over TLS, client certificate + key from above
username  : userId (ownerId)
password  : "<decimal(deviceId)>-<unix timestamp in milliseconds>"
```

`decimal(deviceId)` means: parse the 24-hex-character `deviceId` as a hex
integer, then print it in base 10. The timestamp is regenerated on connect.

---

## 4. Map `xToken`

The map API (`api-euca.midea.com`) does not use the Bearer token. It expects a
device-panel-specific header:

```
x-token:     <UUID>
x-timestamp: <unix milliseconds>
x-mz-mfr:    meizhi
```

`xToken` is a static UUID associated with the official app's device control
panel for your robot model. It is **not** included in this repository and it is
not issued by the login flow — you need your own value to use the map endpoints.

Obtain the value from your own copy of the official app's device panel for your
robot, then put it into `config.json` as `xToken`. Do not redistribute the panel
archive or its contents.

> `xToken` is tied to a panel build. If the vendor updates the panel and the map
> API starts rejecting requests, obtain the value from the current panel version.

---

## 5. Final `config.json`

Copy `config.example.json` to `config.json` and fill in the placeholders:

| Field | Where it comes from |
|---|---|
| `api_base` | `https://euprod.mzrobo.com` (Europe/global Robozone endpoint) |
| `map_api` | `https://api-euca.midea.com` |
| `oauthClientId` | public client id of the official app (see step 1) |
| `userId` | device `ownerId` from `/app/devices` (= `clientId` from `/acl/user`) |
| `deviceId` | `deviceId` from `/app/devices` |
| `productId` | `product.productId` from `/app/devices` |
| `xToken` | UUID from your device's official panel (step 4) |
| `mqtt.host`, `mqtt.port` | `serverAddress` / `port` from `/acl/user` |
| `clientId` | any local MQTT client id prefix (a random suffix is appended) |

Resulting directory:

```
config.json                 (git-ignored — contains device IDs, userId and xToken; treat as sensitive)
secrets/
  tokens.json               (written by `cli.py login` / auto-refresh, chmod 600)
  client_cert.pem           (written by `cli.py acl`)
  client_key.pem            (written by `cli.py acl`, chmod 600)
```

> `config.json` is not public metadata: `userId` and `deviceId` are used to build
> the MQTT password, and `xToken` grants access to the map API. Keep it out of
> git and out of screenshots.

---

## 6. Verify

```bash
python cli.py token      # is a token available and when does it expire?
python cli.py status     # REST state; mqttConnected should be true
python cli.py query      # publishes a status-query frame over MQTT
python cli.py map        # needs xToken — prints map size, robot and dock position
python cli.py rooms-list # needs xToken — room ids, names and bounds for selective cleaning
```

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Not logged in` | run `python cli.py login --email …` first |
| `Session expired` / refresh fails | refresh token expired or was revoked — log in again |
| `Device not found on this account` | wrong `deviceId` or the device belongs to another account |
| `Missing MQTT client certificate` | run `python cli.py acl` |
| `No MQTT connection` | wrong `mqtt.host`/`port`, wrong `userId` (must be `ownerId`), or the robot/account is offline |
| `xToken is not configured` / map calls fail with auth errors | refresh `xToken` from the current panel version |
| Commands return a frame but nothing happens | the robot must be online; check `python cli.py status` — `online` should be true |
