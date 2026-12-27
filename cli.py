#!/usr/bin/env python3
"""Command-line interface for the obode A8+ robot vacuum (unofficial).

Run `python cli.py -h` for the list of commands.

Credentials are read from `config.json` and `secrets/` next to this script
(or the directory passed with `--dir`). Nothing is sent anywhere except the
vendor cloud endpoints configured in `config.json`.
"""
import argparse
import base64
import getpass
import json
import os
import sys

from obode import DIRECTIONS, FAN, MODES, WATER, Obode

DEFAULT_DIR = os.path.dirname(os.path.abspath(__file__))

# Grayscale palette used when exporting the raster map as a PGM image.
PALETTE = {
    0: 0, 1: 230, 2: 190, 3: 170, 4: 150, 5: 140,
    6: 130, 7: 120, 8: 110, 9: 100, 99: 255,
}


def jprint(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def on_off(value):
    return str(value).lower() in ("on", "1", "true", "yes")


def parse_ints(text, count, names):
    parts = [p.strip() for p in str(text).split(",")]
    if len(parts) != count:
        raise SystemExit(f"Expected {count} comma-separated numbers ({','.join(names)}), got: {text!r}")
    return dict(zip(names, (int(p) for p in parts)))


def parse_hhmm(text):
    h, m = str(text).split(":")
    return int(h), int(m)


def write_pgm(path, width, height, cells):
    header = f"P5\n{width} {height}\n255\n".encode()
    body = bytes(PALETTE.get(v, 60 if v else 0) for v in cells)
    with open(path, "wb") as f:
        f.write(header + body)


def build_parser():
    p = argparse.ArgumentParser(
        prog="cli.py",
        description="Control an obode A8+ robot vacuum through the Robozone/Midea cloud (unofficial).",
    )
    p.add_argument("-d", "--dir", default=DEFAULT_DIR,
                   help="Directory containing config.json and secrets/ (default: script directory)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, help_text, **kwargs):
        return sub.add_parser(name, help=help_text, **kwargs)

    # --- account / setup ---
    c = add("login", "Log in with e-mail and password; stores access/refresh tokens in secrets/tokens.json")
    c.add_argument("--email")

    add("token", "Show token validity without revealing the token itself")
    add("acl", "Download the MQTT client certificate and key from /acl/user into secrets/")
    add("devices", "List devices on the account (deviceId, productId, model, ...)")

    # --- basic control ---
    add("status", "Show robot state (battery, status, online, MQTT connection)")
    add("query", "Ask the robot to report its state over MQTT")

    c = add("start", "Start (or resume) cleaning")
    c.add_argument("--fan", choices=sorted(FAN), default="low")
    c.add_argument("--water", choices=sorted(WATER), default="low")
    c.add_argument("--mode", choices=sorted(MODES), default="auto")

    add("pause", "Pause cleaning")
    add("stop", "Stop cleaning")
    add("charge", "Return to the dock and charge")
    add("continue", "Resume a paused job")

    c = add("levels", "Change suction and water level")
    c.add_argument("--fan", choices=sorted(FAN), default="low")
    c.add_argument("--water", choices=sorted(WATER), default="low")

    # --- selective cleaning ---
    c = add("manual", "Move the robot manually (remote control)")
    c.add_argument("--direction", choices=sorted(DIRECTIONS), default="forward")

    c = add("spot", "Clean around a point (map coordinates)")
    c.add_argument("--x", type=int, required=True)
    c.add_argument("--y", type=int, required=True)

    c = add("rooms", "Clean selected rooms by id")
    c.add_argument("--rooms", required=True, help="Comma-separated id or id:times, e.g. 1:1,2:2")

    c = add("rects", "Clean rectangular zones (map coordinates)")
    c.add_argument("--rect", action="append", required=True, help="left,top,right,bottom (repeatable, max ~16)")
    c.add_argument("--repeat", type=int, default=1)

    # --- map editing ---
    c = add("walls", "Replace virtual walls with the given segments (no --wall clears all)")
    c.add_argument("--wall", action="append", default=[], help="x1,y1,x2,y2 (repeatable)")

    for name, label in (("forbidden", "forbidden"), ("mop-forbidden", "mop-forbidden")):
        c = add(name, f"Replace {label} zones (no --zone clears all)")
        c.add_argument("--zone", action="append", default=[], help="left,top,right,bottom (repeatable)")

    c = add("room-merge", "Merge rooms by id")
    c.add_argument("--ids", required=True, help="Comma-separated room ids")

    c = add("room-split", "Split a room with a line")
    c.add_argument("--line", required=True, help="x1,y1,x2,y2")
    c.add_argument("--room-id", type=int)

    c = add("rename-room", "Rename a room")
    c.add_argument("--id", type=int, required=True)
    c.add_argument("--name", required=True)

    c = add("rename-floor", "Rename a floor/map")
    c.add_argument("--floor", type=int, required=True)
    c.add_argument("--name", required=True)

    c = add("map-manage", "Multimap operations: use, delete, save, overwrite")
    c.add_argument("mode", choices=["use", "delete", "save", "overwrite"])
    c.add_argument("--id", type=int, default=0)

    c = add("advanced-map", "Enable/disable advanced map mode")
    c.add_argument("state", choices=["on", "off"])

    c = add("map-save", "Send the map-save command (value 1..N)")
    c.add_argument("value", type=int, default=1, nargs="?")

    add("map-reset", "Reset the current map")

    c = add("floor-switch", "Switch the active floor")
    c.add_argument("floor", type=int)

    # --- settings ---
    for name, label in (
        ("carpet", "Carpet boost mode"),
        ("vibrate", "Mop vibration"),
        ("child-lock", "Child lock"),
        ("laser", "Laser/obstacle avoidance feature flag"),
        ("elevator", "Elevator mode"),
        ("electrolyzed", "Electrolyzed water"),
        ("auto-ota", "Automatic OTA updates"),
    ):
        c = add(name, f"{label}: on/off")
        c.add_argument("state", choices=["on", "off"])

    c = add("mop-mode", "Mopping mode")
    c.add_argument("mode", choices=["efficient", "careful"])

    c = add("dnd", "Do-not-disturb: no flags reads state, --on/--off sets it")
    c.add_argument("--on", action="store_true")
    c.add_argument("--off", action="store_true")
    c.add_argument("--start", default="22:00", help="HH:MM (default 22:00)")
    c.add_argument("--end", default="08:00", help="HH:MM (default 08:00)")

    c = add("voice-volume", "Set voice prompt volume (0-100)")
    c.add_argument("value", type=int)

    c = add("voice-style", "Select voice pack id")
    c.add_argument("id", type=int)

    add("voice-current", "Read the selected voice id from the robot")
    add("voices", "List available voice packs")

    c = add("dust", "Empty dust bin / station dust mode")
    c.add_argument("--mode", choices=["manual", "auto_count", "time"], default="manual")
    c.add_argument("--value", type=int, default=0)

    # --- read-only data ---
    c = add("maps", "List stored maps (multimap)")
    c = add("map", "Show the current map summary; export PGM image or vector loops")
    c.add_argument("--id", help="Use a stored map id instead of the live map")
    c.add_argument("--vector", action="store_true", help="Output vectorized contours (JSON)")
    c.add_argument("--out", help="Write raster PGM (or vector JSON) to this file")

    c = add("mapdata", "Show walls, forbidden zones and rooms")
    c.add_argument("--id", help="Use a stored map id instead of the live map")

    add("rooms-list", "List rooms of the current map with names and bounds")
    add("parts", "Show consumables usage and remaining life")
    c = add("parts-reset", "Reset a consumable counter")
    c.add_argument("--type", type=int, required=True)

    c = add("history", "Show cleaning records for a month (YYYY-MM-01)")
    c.add_argument("--month")

    c = add("record", "Show a single cleaning record")
    c.add_argument("--id", required=True)

    add("ota", "Show OTA/firmware information")
    add("flags", "Show feature flags reported by the robot")
    add("floor-state", "Show multi-floor state")

    c = add("messages", "List messages from the message center")
    c.add_argument("--classification", default="ALERT")
    c.add_argument("--size", type=int, default=20)

    # --- generic ---
    c = add("send", "Send an arbitrary action (see obode.py send() / docs/PROTOCOL.md)")
    c.add_argument("action")
    c.add_argument("--opts", default="{}", help="JSON object with options")
    return p


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    bot = Obode(args.dir)
    cmd = args.cmd

    if cmd == "login":
        email = args.email or input("E-mail: ").strip()
        password = getpass.getpass("Password: ")
        res = bot.login(email, password)
        jprint(res)
        print("Tokens saved to secrets/tokens.json. Next: run `devices` and set deviceId / "
              "userId (= ownerId) / productId in config.json, then `acl` and `map`.",
              file=sys.stderr)
        return

    if cmd == "token":
        jprint(bot.token_status())
        return

    if cmd == "acl":
        jprint(bot.fetch_mqtt_certs())
        return

    if cmd == "devices":
        items = []
        for d in bot.devices():
            st = d.get("state") or {}
            prod = d.get("product") or {}
            items.append({
                "deviceId": d.get("deviceId"),
                "userId": d.get("ownerId"),
                "nickname": d.get("nickname"),
                "model": prod.get("productModel"),
                "productId": prod.get("productId"),
                "sn": d.get("sn"),
                "online": d.get("connected"),
                "battery": st.get("batteryLevel"),
            })
        jprint(items)
        return

    if cmd == "status":
        jprint(bot.state())
        return
    if cmd == "query":
        jprint(bot.send("query"))
        return
    if cmd == "start":
        jprint(bot.send("start", {"fan": args.fan, "water": args.water, "mode": args.mode}))
        return
    if cmd in ("pause", "stop", "charge", "continue"):
        jprint(bot.send(cmd))
        return
    if cmd == "levels":
        jprint(bot.send("levels", {"fan": args.fan, "water": args.water}))
        return
    if cmd == "manual":
        jprint(bot.send("manual", {"direction": args.direction}))
        return
    if cmd == "spot":
        jprint(bot.send("spot", {"x": args.x, "y": args.y}))
        return
    if cmd == "rooms":
        rooms = []
        for item in args.rooms.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                rid, times = item.split(":", 1)
                rooms.append({"id": int(rid), "times": int(times)})
            else:
                rooms.append({"id": int(item), "times": 1})
        jprint(bot.send("rooms", {"rooms": rooms}))
        return
    if cmd == "rects":
        rects = [parse_ints(r, 4, ("left", "top", "right", "bottom")) for r in args.rect]
        jprint(bot.send("rects", {"rects": rects, "repeat": args.repeat}))
        return
    if cmd == "walls":
        walls = [parse_ints(w, 4, ("x1", "y1", "x2", "y2")) for w in args.wall]
        jprint(bot.send("walls", {"walls": walls}))
        return
    if cmd in ("forbidden", "mop-forbidden"):
        action = "forbidden" if cmd == "forbidden" else "mop_forbidden"
        zones = [parse_ints(z, 4, ("left", "top", "right", "bottom")) for z in args.zone]
        jprint(bot.send(action, {"zones": zones}))
        return
    if cmd == "room-merge":
        ids = [int(x) for x in args.ids.split(",") if x.strip()]
        jprint(bot.send("room_merge", {"ids": ids}))
        return
    if cmd == "room-split":
        line = parse_ints(args.line, 4, ("x1", "y1", "x2", "y2"))
        opts = {"line": line}
        if args.room_id is not None:
            opts["roomId"] = args.room_id
        jprint(bot.send("room_split", opts))
        return
    if cmd == "rename-room":
        jprint(bot.rename_room(args.id, args.name))
        return
    if cmd == "rename-floor":
        jprint(bot.rename_floor(args.floor, args.name))
        return
    if cmd == "map-manage":
        jprint(bot.send("map_manage", {"mode": args.mode, "id": args.id}))
        return
    if cmd == "advanced-map":
        jprint(bot.send("advanced_map", {"on": on_off(args.state)}))
        return
    if cmd == "map-save":
        jprint(bot.send("map_save", {"value": args.value}))
        return
    if cmd == "map-reset":
        jprint(bot.map_reset())
        return
    if cmd == "floor-switch":
        jprint(bot.send("floor_switch", {"floor": args.floor}))
        return

    if cmd in ("carpet", "vibrate", "child-lock", "laser", "elevator", "electrolyzed", "auto-ota"):
        action = {"child-lock": "child_lock", "auto-ota": "auto_ota"}.get(cmd, cmd.replace("-", "_"))
        jprint(bot.send(action, {"on": on_off(args.state)}))
        return
    if cmd == "mop-mode":
        jprint(bot.send("mop_mode", {"mode": args.mode}))
        return
    if cmd == "dnd":
        if not args.on and not args.off:
            jprint(bot.dnd_state())
            return
        sh, sm = parse_hhmm(args.start)
        eh, em = parse_hhmm(args.end)
        jprint(bot.send("dnd", {"on": bool(args.on), "startHour": sh, "startMin": sm,
                                "endHour": eh, "endMin": em}))
        return
    if cmd == "voice-volume":
        jprint(bot.send("voice_volume", {"value": args.value}))
        return
    if cmd == "voice-style":
        jprint(bot.send("voice_style", {"id": args.id}))
        return
    if cmd == "voice-current":
        jprint({"voiceId": bot.voice_selected()})
        return
    if cmd == "voices":
        jprint(bot.voices())
        return
    if cmd == "dust":
        jprint(bot.send("dust", {"mode": args.mode, "value": args.value}))
        return

    if cmd == "maps":
        jprint(bot.maps())
        return
    if cmd == "map":
        data = bot.map_for(args.id) if args.id else bot.map()
        if args.vector:
            vec = bot.map_vector_for(args.id) if args.id else bot.map_vector()
            if args.out:
                with open(args.out, "w", encoding="utf-8") as f:
                    json.dump(vec, f)
            else:
                jprint(vec)
            return
        summary = {k: data.get(k) for k in ("width", "height", "origin", "robot", "dock", "mapId",
                                            "floorName", "isUsing") if k in data}
        summary["trackPoints"] = len(data.get("track") or [])
        if args.out:
            cells = base64.b64decode(data.get("cells") or "")
            if len(cells) < data["width"] * data["height"]:
                raise SystemExit("Map raster is empty or incomplete")
            write_pgm(args.out, data["width"], data["height"], cells[:data["width"] * data["height"]])
            summary["saved"] = args.out
        jprint(summary)
        return
    if cmd == "mapdata":
        if args.id:
            jprint(bot.mapdata_for(args.id))
        else:
            jprint({
                "walls": bot.virtual_walls(),
                "forbidden": bot.forbidden_zones(False),
                "mop_forbidden": bot.forbidden_zones(True),
                "rooms": bot.rooms(),
            })
        return
    if cmd == "rooms-list":
        jprint(bot.rooms())
        return
    if cmd == "parts":
        jprint(bot.parts())
        return
    if cmd == "parts-reset":
        jprint(bot.parts_reset(args.type))
        return
    if cmd == "history":
        jprint(bot.history(args.month))
        return
    if cmd == "record":
        jprint(bot.record_detail(args.id))
        return
    if cmd == "ota":
        jprint(bot.ota_info())
        return
    if cmd == "flags":
        jprint(bot.available_flags())
        return
    if cmd == "floor-state":
        jprint(bot.floor_state())
        return
    if cmd == "messages":
        jprint(bot.messages(args.classification, args.size))
        return
    if cmd == "send":
        jprint(bot.send(args.action, json.loads(args.opts)))
        return

    raise SystemExit(f"Unknown command: {cmd}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
