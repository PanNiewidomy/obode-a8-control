"""Unofficial Python client for the obode A8+ robot vacuum (Robozone / Midea cloud).

Talks to the vendor cloud exactly like the official mobile app does:
  * REST API (euprod.mzrobo.com) - login, device list, MQTT client certificate
  * Map API (api-euca.midea.com)  - maps, rooms, walls, history, consumables
  * MQTT broker over mTLS         - binary control frames (see docs/PROTOCOL.md)

Not affiliated with the manufacturer. Use only with devices you own.
See docs/OBTAINING_ACCESS.md for how to obtain credentials and configure it.
"""
import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

import paho.mqtt.client as mqtt

FAN = {"off": 0, "low": 4, "soft": 1, "normal": 2, "high": 3}
WATER = {"off": 0, "low": 1, "normal": 2, "high": 3}
STOP = {"charge": 1, "stop": 3, "pause": 27, "continue": 28}
MODES = {
    "none": 0, "random": 1, "arc": 2, "edge": 3, "emphases": 4, "screw": 5,
    "bed": 6, "wide_screw": 7, "auto": 8, "area": 9, "zone_index": 10,
    "zone_rect": 11, "path": 12,
}
DIRECTIONS = {"forward": 1, "back": 2, "left": 3, "right": 4}


class Obode:
    def __init__(self, base_dir, start_mqtt=True):
        self.base_dir = base_dir
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as f:
            self.cfg = json.load(f)
        self.secrets = os.path.join(base_dir, "secrets")
        os.makedirs(self.secrets, exist_ok=True)
        tokens_path = os.path.join(self.secrets, "tokens.json")
        self.tokens = []
        if os.path.exists(tokens_path):
            with open(tokens_path, encoding="utf-8") as f:
                self.tokens = json.load(f)
        self.lock = threading.Lock()
        self.mqtt_connected = False
        self.last_seen = None
        self.last_frame = None
        self.last_error = None
        self._client = None
        self._waiters = {}
        self._charger = None
        self._charger_ts = 0
        self._vec_cache = {"hash": None, "ts": 0, "data": None}
        if start_mqtt:
            self._start_mqtt()

    # ---------------- REST / tokens ----------------
    def _save_tokens(self):
        path = os.path.join(self.secrets, "tokens.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.tokens, f, indent=2)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _token(self):
        if not self.tokens:
            raise RuntimeError("Not logged in — run `python cli.py login` first")
        return self.tokens[-1]

    def _refresh(self):
        rt = self._token().get("refreshToken")
        if not rt:
            raise RuntimeError("No refresh token stored — run `python cli.py login`")
        url = f"{self.cfg['api_base']}/auth/refresh-token?refreshToken={urllib.parse.quote(rt)}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode())
        data = j.get("data") or {}
        if not data.get("accessToken"):
            raise RuntimeError("Could not refresh the token — log in again with `python cli.py login`")
        self._store_tokens(data)
        return data["accessToken"]

    @staticmethod
    def _norm_expiry(value):
        try:
            v = int(value)
        except Exception:
            return 0
        return v * 1000 if 0 < v < 10 ** 12 else v

    def _store_tokens(self, data):
        data["expiresIn"] = self._norm_expiry(data.get("expiresIn"))
        self.tokens.append(data)
        self.tokens = self.tokens[-5:]
        self._save_tokens()
        return data

    def access_token(self):
        t = self._token()
        exp = t.get("expiresIn") or 0
        if exp - int(time.time() * 1000) < 120_000:
            try:
                return self._refresh()
            except Exception as e:
                raise RuntimeError("Session expired — log in again with `python cli.py login`") from e
        return t["accessToken"]

    def login(self, email, password):
        url = (f"{self.cfg['api_base']}/auth/login/email-password"
               f"?clientId={urllib.parse.quote(self.cfg['oauthClientId'])}")
        body = json.dumps({"email": email, "password": password}).encode()
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode())
        data = j.get("data") or {}
        if str(j.get("errorCode")) not in ("0", "None") or not data.get("accessToken"):
            raise RuntimeError(j.get("msg") or j.get("reason") or "Login failed")
        self._store_tokens(data)
        return {"userId": data.get("userId"), "expiresIn": data.get("expiresIn")}

    def token_status(self):
        if not self.tokens:
            return {"loggedIn": False}
        t = self.tokens[-1]
        exp = t.get("expiresIn") or 0
        return {
            "loggedIn": True,
            "userId": t.get("userId"),
            "expiresAt": exp,
            "expiresInSec": max(0, int((exp - time.time() * 1000) / 1000)),
            "hasRefresh": bool(t.get("refreshToken")),
        }

    def devices(self):
        """List devices on the logged-in account."""
        j = self._api("/app/devices?version=1")
        return j.get("data") or []

    def acl_user(self):
        """MQTT credentials: server address, port and client certificate/key (PEM)."""
        j = self._api("/acl/user")
        data = j.get("data") or {}
        if not data.get("certificatePem") or not data.get("privateKey"):
            raise RuntimeError("No MQTT credentials in /acl/user response")
        return data

    def fetch_mqtt_certs(self):
        """Download the MQTT client certificate and key into secrets/."""
        data = self.acl_user()
        with open(os.path.join(self.secrets, "client_cert.pem"), "w", encoding="utf-8") as f:
            f.write(data["certificatePem"])
        with open(os.path.join(self.secrets, "client_key.pem"), "w", encoding="utf-8") as f:
            f.write(data["privateKey"])
        os.chmod(os.path.join(self.secrets, "client_key.pem"), 0o600)
        return {
            "clientId": data.get("clientId"),
            "serverAddress": data.get("serverAddress"),
            "port": data.get("port"),
            "authType": data.get("authType"),
        }

    def _api(self, path, method="GET", payload=None, base=None, headers=None):
        base = base or self.cfg["api_base"]
        h = {"Authorization": "Bearer " + self.access_token(), "Content-Type": "application/json"}
        if headers:
            h.update(headers)
        data = json.dumps(payload).encode() if payload is not None else None

        def call():
            req = urllib.request.Request(base + path, data=data, headers=h, method=method)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())

        try:
            return call()
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:300]
            if e.code == 401:
                h["Authorization"] = "Bearer " + self._refresh()
                return call()
            raise RuntimeError(f"HTTP {e.code}: {body}")

    def device(self):
        j = self._api("/app/devices?version=1")
        for d in j.get("data", []):
            if d.get("deviceId") == self.cfg["deviceId"]:
                return d
        raise RuntimeError("Device not found on this account (check deviceId in config.json)")

    def state(self):
        d = self.device()
        st = d.get("state") or {}
        prod = d.get("product") or {}
        with self.lock:
            mqtt_ok = self.mqtt_connected
            last_seen = self.last_seen
            last_frame = self.last_frame
        return {
            "name": d.get("nickname"),
            "model": prod.get("productModel"),
            "sn": d.get("sn"),
            "online": d.get("connected"),
            "battery": st.get("batteryLevel"),
            "status": st.get("state"),
            "fanLevel": st.get("fanLevel"),
            "waterLevel": st.get("waterLevel"),
            "autoType": st.get("autoType"),
            "fault": st.get("deviceFault") or {},
            "mqttConnected": mqtt_ok,
            "mqttLastSeen": last_seen,
            "lastFrame": last_frame,
        }

    # ---------------- map ----------------
    def _map_headers(self):
        x_token = str(self.cfg.get("xToken") or "").strip()
        if not x_token or x_token.upper().startswith("REPLACE"):
            raise RuntimeError("xToken is not configured — see docs/OBTAINING_ACCESS.md")
        return {
            "x-timestamp": str(int(time.time() * 1000)),
            "x-token": x_token,
            "x-mz-mfr": "meizhi",
        }

    def _map_payload(self):
        payload = {"deviceId": self.cfg["deviceId"], "index": 0, "userId": self.cfg["userId"]}
        j = self._api("/v2/app2pro/m7/map/whole/get", "POST", payload,
                      base=self.cfg["map_api"], headers=self._map_headers())
        data = j.get("data") or ""
        parts = data.split()
        raw = base64.b64decode(parts[-1])
        return parts, zlib.decompress(raw)

    def map(self):
        parts, dec = self._map_payload()
        w = h = 0
        x0 = y0 = 0
        if len(parts) >= 6 and parts[0] == "info_map":
            try:
                x0, y0, x1, y1 = (int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]))
                w, h = x1 - x0, y1 - y0
            except Exception:
                pass
        # Raster is (w+1) bytes wide and (h+1) rows tall — the last column/row is padding.
        width, height = w, h
        if w and h:
            if len(dec) == (w + 1) * (h + 1):
                width, height = w + 1, h + 1
            elif len(dec) % (h + 1) == 0:
                width, height = len(dec) // (h + 1), h + 1
        cells = dec if width and height and len(dec) >= width * height else b""
        track = self.track_points()
        try:
            dock = self.charger_position()
        except Exception:
            dock = None
        robot = {"x": track[-1][0], "y": track[-1][1]} if track else None
        return {
            "width": width,
            "height": height,
            "decoded": len(dec),
            "cells": base64.b64encode(cells).decode(),
            "origin": {"x": x0, "y": y0},
            "track": track,
            "robot": robot,
            "dock": dock,
        }

    def map_raw(self):
        parts, dec = self._map_payload()
        return dec

    # ---------- map vectorization ----------
    @staticmethod
    def _marching_squares(mask, W, H):
        """Contours (point loops) of a binary W x H mask, in cell coordinates."""
        P = [[0] * (W + 2) for _ in range(H + 2)]
        for y in range(H):
            row = mask[y]
            py = P[y + 1]
            for x in range(W):
                if row[x]:
                    py[x + 1] = 1
        segs = []
        for y in range(H + 1):
            p0, p1 = P[y], P[y + 1]
            for x in range(W + 1):
                tl, tr = p0[x], p0[x + 1]
                bl, br = p1[x], p1[x + 1]
                idx = tl | (tr << 1) | (br << 2) | (bl << 3)
                if idx == 0 or idx == 15:
                    continue
                ox, oy = x - 1, y - 1
                top = (ox + 0.5, oy)
                right = (ox + 1.0, oy + 0.5)
                bottom = (ox + 0.5, oy + 1.0)
                left = (ox, oy + 0.5)
                center = (tl + tr + br + bl) / 4.0
                if idx == 1:
                    segs.append((left, top))
                elif idx == 2:
                    segs.append((top, right))
                elif idx == 3:
                    segs.append((left, right))
                elif idx == 4:
                    segs.append((right, bottom))
                elif idx == 5:
                    if center > 0.5:
                        segs.extend([(top, right), (bottom, left)])
                    else:
                        segs.extend([(left, top), (right, bottom)])
                elif idx == 6:
                    segs.append((top, bottom))
                elif idx == 7:
                    segs.append((left, bottom))
                elif idx == 8:
                    segs.append((left, bottom))
                elif idx == 9:
                    segs.append((top, bottom))
                elif idx == 10:
                    if center > 0.5:
                        segs.extend([(left, top), (right, bottom)])
                    else:
                        segs.extend([(top, right), (bottom, left)])
                elif idx == 11:
                    segs.append((right, bottom))
                elif idx == 12:
                    segs.append((left, right))
                elif idx == 13:
                    segs.append((top, right))
                elif idx == 14:
                    segs.append((left, top))
        if not segs:
            return []
        adj = {}
        for i, (a, b) in enumerate(segs):
            adj.setdefault(a, []).append((i, b))
            adj.setdefault(b, []).append((i, a))
        used = set()
        loops = []
        for i, (a, b) in enumerate(segs):
            if i in used:
                continue
            used.add(i)
            loop = [a, b]
            cur = b
            while cur != loop[0]:
                nxt = None
                for j, p in adj.get(cur, ()):
                    if j not in used:
                        nxt = (j, p)
                        break
                if nxt is None:
                    break
                used.add(nxt[0])
                loop.append(nxt[1])
                cur = nxt[1]
            if len(loop) >= 3:
                loops.append(loop)
        return loops

    @staticmethod
    def _chaikin(points, iterations=1):
        pts = list(points)
        for _ in range(iterations):
            out = []
            n = len(pts)
            for i in range(n):
                p, q = pts[i], pts[(i + 1) % n]
                out.append((0.75 * p[0] + 0.25 * q[0], 0.75 * p[1] + 0.25 * q[1]))
                out.append((0.25 * p[0] + 0.75 * q[0], 0.25 * p[1] + 0.75 * q[1]))
            pts = out
        return pts

    @staticmethod
    def _rdp(points, eps):
        if len(points) < 3:
            return points
        pts = points + [points[0]]
        keep = [False] * len(pts)
        keep[0] = keep[-1] = True
        stack = [(0, len(pts) - 1)]
        while stack:
            start, end = stack.pop()
            ax, ay = pts[start]
            bx, by = pts[end]
            dx, dy = bx - ax, by - ay
            norm = (dx * dx + dy * dy) ** 0.5
            best = -1.0
            best_i = -1
            for i in range(start + 1, end):
                px, py = pts[i]
                if norm == 0:
                    dist = ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
                else:
                    dist = abs(dy * px - dx * py + bx * ay - by * ax) / norm
                if dist > best:
                    best = dist
                    best_i = i
            if best > eps and best_i != -1:
                keep[best_i] = True
                stack.append((start, best_i))
                stack.append((best_i, end))
        out = [pts[i] for i in range(len(pts)) if keep[i]]
        if len(out) > 1 and out[0] == out[-1]:
            out = out[:-1]
        return out

    @staticmethod
    def _decode_map(data):
        parts = (data or "").split()
        if len(parts) < 7:
            raise RuntimeError("Pusta mapa")
        dec = zlib.decompress(base64.b64decode(parts[-1]))
        return parts, dec

    @staticmethod
    def _dims(parts, dec):
        w = h = x0 = y0 = 0
        if len(parts) >= 6 and parts[0] == "info_map":
            try:
                x0, y0 = int(parts[2]), int(parts[3])
                w, h = int(parts[4]) - x0, int(parts[5]) - y0
            except Exception:
                pass
        width, height = w, h
        if w and h:
            if len(dec) == (w + 1) * (h + 1):
                width, height = w + 1, h + 1
            elif len(dec) % (h + 1) == 0:
                width, height = len(dec) // (h + 1), h + 1
        return width, height, x0, y0

    @staticmethod
    def _parse_walls(data):
        nums = [int(n) for n in re.findall(r"-?\d+", data or "")]
        walls = []
        for i in range(0, len(nums) - 3, 4):
            walls.append({"x1": nums[i], "y1": nums[i + 1],
                          "x2": nums[i + 2], "y2": nums[i + 3]})
        return walls

    @staticmethod
    def _parse_partition(data, room_json):
        toks = (data or "").split()
        if len(toks) < 8 or toks[0] != "map_zone":
            return []
        try:
            count = int(toks[7])
            nums = [int(x) for x in toks[8:8 + 5 * count]]
        except Exception:
            return []
        try:
            names = json.loads(room_json) if room_json else {}
        except Exception:
            names = {}
        rooms = []
        for i in range(count):
            rid, x1, y1, x2, y2 = nums[5 * i:5 * i + 5]
            rooms.append({"id": rid,
                          "left": min(x1, x2), "top": min(y1, y2),
                          "right": max(x1, x2), "bottom": max(y1, y2),
                          "name": names.get(str(rid), "")})
        return rooms

    def maps(self):
        j = self._map_api("/v2/app2pro/m7/map/list", {})
        if str(j.get("errorCode")) != "0":
            raise RuntimeError(j.get("msg") or "Could not fetch map list")
        keys = ("mapId", "floorName", "isUsingMap", "mapStatus", "timestamp",
                "mapCreateTime", "cleanTime", "mapBackedUp", "houseId")
        return [{k: e.get(k) for k in keys} for e in (j.get("data") or [])]

    def _map_entry(self, map_id):
        j = self._map_api("/v2/app2pro/m7/map/list", {})
        for e in j.get("data") or []:
            if str(e.get("mapId")) == str(map_id):
                return e
        raise RuntimeError(f"Map {map_id} not found")

    def map_for(self, map_id):
        e = self._map_entry(map_id)
        parts, dec = self._decode_map(e.get("map"))
        width, height, x0, y0 = self._dims(parts, dec)
        cells = dec if width and height and len(dec) >= width * height else b""
        return {
            "width": width, "height": height, "decoded": len(dec),
            "cells": base64.b64encode(cells).decode(),
            "origin": {"x": x0, "y": y0},
            "track": [], "robot": None, "dock": None,
            "mapId": e.get("mapId"), "floorName": e.get("floorName"),
            "isUsing": e.get("isUsingMap"),
        }

    def map_vector_for(self, map_id):
        e = self._map_entry(map_id)
        parts, dec = self._decode_map(e.get("map"))
        return self._vectorize(parts, dec)

    def mapdata_for(self, map_id):
        e = self._map_entry(map_id)
        return {
            "walls": self._parse_walls(e.get("virtual") or ""),
            "forbidden": self._parse_quads(e.get("forbidden") or ""),
            "mop_forbidden": self._parse_quads(e.get("mopForbidden") or ""),
            "rooms": self._parse_partition(e.get("partition") or "", e.get("room") or ""),
        }

    def _map_get(self, path):
        return self._api(path, "GET", None, base=self.cfg["map_api"], headers=self._map_headers())

    def voices(self):
        j = self._map_get("/v2/app2pro/m7/voice/list")
        return j.get("data") or []

    def voice_selected(self):
        f = self._query_frame(0x36)
        return f[11] if f and len(f) > 11 else None

    def floor_state(self):
        f = self._query_frame(0x32, 8)
        if not f or len(f) < 17:
            return {}
        return {"multfloor": f[12], "relatedFloor": f[13], "floorCount": f[14],
                "maxFloor": f[15], "floorset1": f[16]}

    def dnd_state(self):
        f = self._query_frame(0x32, 5)
        if not f or len(f) < 17:
            return {}
        return {"enabled": bool(f[12]), "startHour": f[13], "startMin": f[14],
                "endHour": f[15], "endMin": f[16]}

    def available_flags(self):
        f = self._query_frame(0x32, 6)
        if not f or len(f) < 14:
            return {}
        a, b = f[12], f[13]
        return {
            "showRoomMode": bool(a & 1), "roomMerge": bool(a & 8),
            "mopForbidden": bool(a & 32), "splitRoomOneKey": bool(a & 64),
            "multfloorSupport": bool(a & 128),
            "mapSaveSupport": bool(b & 32), "childLockSupport": bool(b & 128),
        }

    def ota_info(self):
        payload = {"applianceID": self.cfg["deviceId"], "appVersion": "2.3.0",
                   "userId": self.cfg["userId"]}
        j = self._api("/v2/ota/status/get", "POST", payload,
                      base=self.cfg["map_api"], headers=self._map_headers())
        return j.get("data") or {}

    def messages(self, classification="ALERT", size=20):
        j = self._api(
            "/message-center/api/v1/app2pro/messages/classifications/statistics",
            "POST",
            {"startUtcTimeStamp": 0, "size": size, "page": 1,
             "messageClassification": classification},
            headers={"Accept-Language": "pl-PL"})
        return j.get("data") or {}

    def parts_reset(self, part_type):
        return self._map_api("/v2/app2pro/m7/parts/reset", {"type": part_type})

    def rename_room(self, room_no, name):
        return self._map_api("/v2/app2pro/m7/partition/room/update",
                             {"roomNo": room_no, "roomName": name})

    def rename_floor(self, floor_no, name):
        return self._map_api("/v2/app2pro/m7/floor/update",
                             {"floorNo": floor_no, "floorName": name})

    def map_reset(self):
        return self._map_api("/v2/app2pro/m7/map/reset", {})

    def map_vector(self):
        parts, dec = self._map_payload()
        return self._vectorize(parts, dec)

    def _vectorize(self, parts, dec):
        width, height, _x0, _y0 = self._dims(parts, dec)
        if not width or not height:
            raise RuntimeError("Map dimensions unknown")
        digest = hashlib.sha1(dec).hexdigest()
        now = time.time()
        cache = self._vec_cache
        if cache["hash"] == digest and now - cache["ts"] < 120 and cache["data"]:
            return cache["data"]
        layers = []
        values = [1, 5, 2, 3, 4, 6, 7, 8, 9, 99]
        cells = dec
        stride = width
        for value in values:
            mask = [[1 if cells[y * stride + x] == value else 0 for x in range(width)]
                    for y in range(height)]
            loops = self._marching_squares(mask, width, height)
            simplified = []
            for loop in loops:
                eps = 0.18 if value == 99 else 0.32
                pts = self._rdp(loop, eps)
                if len(pts) < 3:
                    continue
                area = 0.0
                for i in range(len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % len(pts)]
                    area += x1 * y2 - x2 * y1
                min_area = 0.8 if value == 99 else 0.6
                if abs(area) < min_area:
                    continue
                if value != 99 and len(pts) >= 6 and abs(area) > 25:
                    pts = self._chaikin(pts, 1)
                simplified.append([[round(x, 2), round(y, 2)] for x, y in pts])
            if simplified:
                layers.append({"value": value, "loops": simplified})
        data = {"width": width, "height": height, "layers": layers}
        self._vec_cache = {"hash": digest, "ts": now, "data": data}
        return data

    # ---------------- MQTT ----------------
    def _mqtt_password(self):
        return f"{int(self.cfg['deviceId'], 16)}-{int(time.time() * 1000)}"

    def _start_mqtt(self):
        cert = os.path.join(self.secrets, "client_cert.pem")
        key = os.path.join(self.secrets, "client_key.pem")
        if not (os.path.exists(cert) and os.path.exists(key)):
            self.last_error = "Missing MQTT client certificate — run `python cli.py acl` first"
            return
        user_id = str(self.cfg.get("userId") or "")
        device_id = str(self.cfg.get("deviceId") or "")
        if (not user_id or user_id.upper().startswith("REPLACE")
                or not device_id or device_id.upper().startswith("REPLACE")):
            self.last_error = "userId/deviceId not configured — see docs/OBTAINING_ACCESS.md"
            return
        try:
            password = self._mqtt_password()
        except ValueError:
            self.last_error = "deviceId in config.json is not a valid hex string"
            return
        c = mqtt.Client(
            client_id=f"{self.cfg.get('clientId', 'obode-cli')}-{uuid.uuid4().hex[:6]}",
            protocol=mqtt.MQTTv311,
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        )
        c.reconnect_delay_set(2, 30)
        c.tls_set(certfile=cert, keyfile=key)
        c.username_pw_set(user_id, password)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self._client = c
        try:
            c.connect_async(self.cfg["mqtt"]["host"], int(self.cfg["mqtt"]["port"]), 30)
            c.loop_start()
        except Exception as e:
            self.last_error = str(e)

    def wait_mqtt(self, timeout=10.0):
        """Block until the MQTT connection is established (returns bool)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.mqtt_connected:
                return True
            time.sleep(0.05)
        return self.mqtt_connected

    def _on_connect(self, client, userdata, flags, rc, props):
        self.mqtt_connected = str(rc) == "Success"
        if self.mqtt_connected:
            client.subscribe(f"device/{self.cfg['deviceId']}/up", qos=0)

    def _on_disconnect(self, client, userdata, flags, rc, props=None):
        self.mqtt_connected = False

    def _on_message(self, client, userdata, msg):
        try:
            j = json.loads(msg.payload.decode())
        except Exception:
            return
        data = j.get("data")
        with self.lock:
            self.last_seen = int(time.time())
            self.last_frame = data
            waiters = list(self._waiters.items())
        if not data:
            return
        try:
            frame = bytes.fromhex(data)
        except ValueError:
            return
        for key, (ev, box) in waiters:
            if self._frame_matches(key, frame):
                box.append(frame)
                ev.set()

    # ---------------- positions ----------------
    @staticmethod
    def _frame_matches(key, frame):
        cmd, sub = key
        if sub is None:
            return len(frame) > 11 and (frame[10] == cmd or frame[11] == cmd)
        return (len(frame) > 12 and (
            (frame[10] == cmd and frame[11] == sub) or
            (frame[11] == cmd and frame[12] == sub)))

    def _query_frame(self, cmd, sub=None, timeout=4):
        ev = threading.Event()
        box = []
        key = (cmd, sub)
        with self.lock:
            self._waiters[key] = (ev, box)
        try:
            body = self.build_body(cmd, {11: sub} if sub is not None else {},
                                   2 if sub is not None else 1)
            self._publish_frame(self.build_frame(3, body))
            ev.wait(timeout)
        finally:
            with self.lock:
                self._waiters.pop(key, None)
        return box[0] if box else None

    def _publish_frame(self, frame):
        if not self._client:
            raise RuntimeError(self.last_error or "MQTT is not configured — run `python cli.py acl`")
        if not self.mqtt_connected:
            self.wait_mqtt(10)
        if not self.mqtt_connected:
            raise RuntimeError("No MQTT connection (check network, certificate and device credentials)")
        payload = json.dumps({
            "data": frame.hex(),
            "nonce": str(uuid.uuid4()),
            "version": 1,
            "productId": self.cfg["productId"],
        }, separators=(",", ":"))
        info = self._client.publish(f"device/{self.cfg['deviceId']}/down", payload, qos=0)
        if info.rc != 0:
            raise RuntimeError(f"Publish failed (rc={info.rc})")

    def charger_position(self, ttl=600):
        now = time.time()
        if self._charger and now - self._charger_ts < ttl:
            return self._charger
        frame = self.build_frame(3, self.build_body(0x35, {11: 8}, 2))
        ev = threading.Event()
        box = []
        key = (0x35, 0x08)
        with self.lock:
            self._waiters[key] = (ev, box)
        try:
            self._publish_frame(frame)
            ev.wait(4)
        finally:
            with self.lock:
                self._waiters.pop(key, None)
        if not box:
            return None
        f = box[0]
        i = f.find(b"\x35\x08")
        if i != -1 and len(f) >= i + 6:
            x = (f[i + 2] << 8) | f[i + 3]
            y = (f[i + 4] << 8) | f[i + 5]
            self._charger = {"x": x, "y": y}
            self._charger_ts = now
            return self._charger
        return None

    def track_points(self):
        try:
            j = self._api("/v2/app2pro/m7/track/whole/get", "POST",
                          {"deviceId": self.cfg["deviceId"], "index": 0,
                           "userId": self.cfg["userId"]},
                          base=self.cfg["map_api"],
                          headers=self._map_headers())
            data = j.get("data") or ""
            if not data:
                return []
            raw = zlib.decompress(base64.b64decode(data.split()[-1]))
            txt = raw.decode(errors="ignore").strip().strip(",")
            nums = [int(v) for v in txt.split(",") if v.strip()]
            return [[nums[i], nums[i + 1]] for i in range(0, len(nums) - 2, 3)]
        except Exception:
            return []

    # ---------------- map data / consumables / history ----------------
    def _map_api(self, path, body):
        payload = {"deviceId": self.cfg["deviceId"], "userId": self.cfg["userId"]}
        payload.update(body or {})
        return self._api(path, "POST", payload, base=self.cfg["map_api"],
                         headers=self._map_headers())

    def virtual_walls(self):
        try:
            j = self._map_api("/v2/app2pro/m7/virtual/get", {})
            data = j.get("data") or ""
            nums = [int(n) for n in re.findall(r"-?\d+", data)]
            walls = []
            for i in range(0, len(nums) - 3, 4):
                walls.append({"x1": nums[i], "y1": nums[i + 1],
                              "x2": nums[i + 2], "y2": nums[i + 3]})
            return walls
        except Exception:
            return []

    @staticmethod
    def _parse_quads(data):
        nums = [int(n) for n in re.findall(r"-?\d+", data or "")]
        zones = []
        for i in range(0, len(nums) - 7, 8):
            p = nums[i:i + 8]
            xs = [p[0], p[2], p[4], p[6]]
            ys = [p[1], p[3], p[5], p[7]]
            zones.append({"left": min(xs), "top": min(ys),
                          "right": max(xs), "bottom": max(ys)})
        return zones

    def forbidden_zones(self, mop=False):
        path = "/v2/app2pro/m7/mop/forbidden/get" if mop else "/v2/app2pro/m7/forbidden/get"
        try:
            j = self._map_api(path, {})
            return self._parse_quads(j.get("data") or "")
        except Exception:
            return []

    def rooms(self):
        try:
            j = self._map_api("/v2/app2pro/m7/partition/get", {})
            toks = (j.get("data") or "").split()
            if len(toks) < 8 or toks[0] != "map_zone":
                return []
            count = int(toks[7])
            nums = [int(x) for x in toks[8:8 + 5 * count]]
            rooms = []
            for i in range(count):
                rid, x1, y1, x2, y2 = nums[5 * i:5 * i + 5]
                rooms.append({"id": rid,
                              "left": min(x1, x2), "top": min(y1, y2),
                              "right": max(x1, x2), "bottom": max(y1, y2)})
            try:
                names = self._map_api("/v2/app2pro/m7/partition/room/get", {}).get("data") or {}
            except Exception:
                names = {}
            for r in rooms:
                r["name"] = names.get(str(r["id"]), "")
            return rooms
        except Exception:
            return []

    def parts(self):
        j = self._map_api("/v2/app2pro/m7/parts/info", {})
        if str(j.get("errorCode")) != "0":
            raise RuntimeError(j.get("msg") or "Could not fetch consumables data")
        return j.get("data") or {}

    def history(self, month=None):
        end_month = month or time.strftime("%Y-%m-01")
        j = self._map_api("/v2/app2pro/m7/clean/record/year/get", {
            "record_from": "1", "record_to": "3", "end_month": end_month})
        if str(j.get("errorCode")) != "0":
            raise RuntimeError(j.get("msg") or "Could not fetch cleaning history")
        return j.get("data") or {}

    def record_detail(self, record_id):
        j = self._map_api(f"/v2/app2pro/m7/clean/record/{record_id}", {})
        if str(j.get("errorCode")) != "0":
            raise RuntimeError(j.get("msg") or "Record not found")
        return j.get("data") or {}

    # ---------------- command frames ----------------
    # Frame layout and parameter keys are documented in docs/PROTOCOL.md.
    @staticmethod
    def build_body(cmd, params, length):
        n = max([length] + [k - 9 for k in params])
        body = [0] * n
        body[0] = cmd
        for k, v in params.items():
            body[k - 10] = v & 0xFF
        return body

    @staticmethod
    def build_frame(msg_type, body):
        buf = [0xAA, 0x0A + len(body), 0xB8, 0, 0, 0, 0, 0, 0, msg_type] + list(body)
        s = buf[1] + buf[2] + buf[3] + buf[4] + buf[5] + buf[7] + buf[8] + buf[9] + sum(body)
        buf.append((~s + 1) & 0xFF)
        return bytes(buf)

    def send(self, action, opts=None):
        opts = opts or {}
        fan = FAN.get(str(opts.get("fan", "low")), 4)
        water = WATER.get(str(opts.get("water", "low")), 1)
        mode = MODES.get(str(opts.get("mode", "auto")), 8)

        if action == "query":
            frame = self.build_frame(3, self.build_body(0x32, {11: 1}, 2))
        elif action == "start":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 2, 12: 0, 13: 2, 15: mode, 16: fan, 18: water}, 11))
        elif action in STOP:
            frame = self.build_frame(2, self.build_body(0x22, {11: STOP[action]}, 3))
        elif action == "levels":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 4, 12: fan, 14: water, 15: 1}, 5))
        elif action == "manual":
            direction = DIRECTIONS.get(str(opts.get("direction", "forward")), 1)
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 2, 13: 1, 14: direction}, 11))
        elif action == "spot":
            x = int(opts.get("x", 0))
            y = int(opts.get("y", 0))
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 14, 12: x & 0xFF, 13: (x >> 8) & 0xFF,
                14: y & 0xFF, 15: (y >> 8) & 0xFF}, 6))
        elif action == "rects":
            rects = opts.get("rects") or []
            if not rects:
                raise ValueError("No rectangles to clean")
            params = {11: 15, 12: len(rects)}
            for s, r in enumerate(rects):
                left, top = int(r["left"]), int(r["top"])
                right, bottom = int(r["right"]), int(r["bottom"])
                base = 13 + 9 * s
                params[base] = s + 1
                params[base + 1] = left & 0xFF
                params[base + 2] = (left >> 8) & 0xFF
                params[base + 3] = top & 0xFF
                params[base + 4] = (top >> 8) & 0xFF
                params[base + 5] = right & 0xFF
                params[base + 6] = (right >> 8) & 0xFF
                params[base + 7] = bottom & 0xFF
                params[base + 8] = (bottom >> 8) & 0xFF
            params[13 + 9 * len(rects)] = int(opts.get("repeat", 1))
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action == "walls":
            walls = opts.get("walls") or []
            params = {11: 16, 12: len(walls)}
            for i, w in enumerate(walls):
                base = 13 + 9 * i
                x1, y1 = int(w["x1"]), int(w["y1"])
                x2, y2 = int(w["x2"]), int(w["y2"])
                params[base] = i + 1
                params[base + 1] = x1 & 0xFF
                params[base + 2] = (x1 >> 8) & 0xFF
                params[base + 3] = y1 & 0xFF
                params[base + 4] = (y1 >> 8) & 0xFF
                params[base + 5] = x2 & 0xFF
                params[base + 6] = (x2 >> 8) & 0xFF
                params[base + 7] = y2 & 0xFF
                params[base + 8] = (y2 >> 8) & 0xFF
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action in ("forbidden", "mop_forbidden"):
            zones = opts.get("zones") or []
            key = 17 if action == "forbidden" else 29
            params = {11: key, 12: len(zones)}
            for i, z in enumerate(zones):
                base = 13 + 9 * i
                left, top = int(z["left"]), int(z["top"])
                right, bottom = int(z["right"]), int(z["bottom"])
                params[base] = i + 1
                params[base + 1] = left & 0xFF
                params[base + 2] = (left >> 8) & 0xFF
                params[base + 3] = top & 0xFF
                params[base + 4] = (top >> 8) & 0xFF
                params[base + 5] = right & 0xFF
                params[base + 6] = (right >> 8) & 0xFF
                params[base + 7] = bottom & 0xFF
                params[base + 8] = (bottom >> 8) & 0xFF
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action == "room_merge":
            ids = opts.get("ids") or []
            if not ids:
                raise ValueError("Select at least two rooms")
            params = {11: 22, 12: len(ids)}
            for i, rid in enumerate(ids):
                params[13 + i] = int(rid)
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action == "room_split":
            line = opts.get("line") or {}
            params = {11: 23}
            x1, y1 = int(line["x1"]), int(line["y1"])
            x2, y2 = int(line["x2"]), int(line["y2"])
            params[12] = x1 & 0xFF
            params[13] = (x1 >> 8) & 0xFF
            params[14] = y1 & 0xFF
            params[15] = (y1 >> 8) & 0xFF
            params[16] = x2 & 0xFF
            params[17] = (x2 >> 8) & 0xFF
            params[18] = y2 & 0xFF
            params[19] = (y2 >> 8) & 0xFF
            if opts.get("roomId") is not None:
                params[20] = int(opts["roomId"])
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action == "dust":
            mode = str(opts.get("mode", "manual"))
            params = {11: 37}
            if mode == "manual":
                params[12] = 1
            elif mode == "auto_count":
                params[12] = 2
                params[13] = int(opts.get("value", 0)) & 0xFF
            elif mode == "time":
                params[12] = 3
                params[13] = int(opts.get("value", 0)) & 0xFF
            else:
                raise ValueError("Unknown dust mode")
            frame = self.build_frame(2, self.build_body(0x22, params, 3))
        elif action == "map_manage":
            modes = {"use": 1, "delete": 2, "save": 3, "overwrite": 4}
            mode = str(opts.get("mode", "use"))
            if mode not in modes:
                raise ValueError("Unknown map operation")
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 20, 12: modes[mode], 13: int(opts.get("id", 0))}, 3))
        elif action == "advanced_map":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 18, 12: 1 if opts.get("on") else 0}, 3))
        elif action == "map_save":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 19, 12: int(opts.get("value", 1))}, 3))
        elif action == "floor_switch":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 32, 12: int(opts.get("floor", 1))}, 3))
        elif action == "voice_volume":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 10, 12: int(opts.get("value", 50))}, 3))
        elif action == "voice_style":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 11, 12: int(opts.get("id", 0))}, 3))
        elif action == "dnd":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 6,
                12: 1 if opts.get("on") else 0,
                13: int(opts.get("startHour", 22)),
                14: int(opts.get("startMin", 0)),
                15: int(opts.get("endHour", 8)),
                16: int(opts.get("endMin", 0)),
            }, 3))
        elif action in ("child_lock", "laser", "elevator", "electrolyzed"):
            keys = {"child_lock": 50, "laser": 70, "elevator": 69, "electrolyzed": 34}
            frame = self.build_frame(2, self.build_body(0x22, {
                11: keys[action], 12: 1 if opts.get("on") else 0}, 3))
        elif action == "auto_ota":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 38, 12: 1 if opts.get("on") else 0}, 3))
        elif action == "carpet":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 12, 12: 1 if opts.get("on") else 0}, 3))
        elif action == "vibrate":
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 25, 12: 1 if opts.get("on") else 0}, 3))
        elif action == "mop_mode":
            careful = str(opts.get("mode", "efficient")) == "careful"
            frame = self.build_frame(2, self.build_body(0x22, {
                11: 24, 12: 1 if careful else 0}, 3))
        elif action == "rooms":
            rooms = opts.get("rooms") or []
            if not rooms:
                raise ValueError("No rooms selected")
            params = {11: 2, 13: 2, 15: 10, 16: fan, 18: water}
            for i, r in enumerate(rooms[:10]):
                params[20 + 2 * i] = int(r["id"])
                params[21 + 2 * i] = int(r.get("times", 1))
            frame = self.build_frame(2, self.build_body(0x22, params, 11))
        else:
            raise ValueError(f"Unknown action: {action}")

        self._publish_frame(frame)
        time.sleep(0.3)
        return {"frame": frame.hex()}
