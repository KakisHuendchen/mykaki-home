"""Mykâki Home. Read-only, on-demand Xiaomi Home tools for one owner."""
import json
import math
import os
import sys
from datetime import datetime
from threading import Lock

from mi_home_cli.cli.context import default_profile_name
from mi_home_cli.core.cloud import CloudApi
from mi_home_cli.core.registry import Registry
from mi_home_cli.core.session import Session
from mi_home_cli.core.spec import SpecStore, unit_symbol
from mi_home_cli.errors import CloudError, NetworkError, NotAuthenticated, SpecNotFound
from mi_home_cli.store import Profile, read_config

# Never return raw cloud responses, device IDs, credentials or arbitrary text properties.
ALLOWED = set("""
on brightness color-temperature mode status fault fan-level speed-level
target-temperature temperature relative-humidity humidity target-humidity
illumination illuminance motion-state motion-detected no-one-determine-time
no-motion-duration presence-state occupancy-state contact-state door-state
window-state open contact battery-level battery-state charging-state
pm2.5-density pm10-density co2-density tvoc-density air-quality aqi
power electric-power power-consumption electric-current voltage current-position
water-leakage smoke-concentration gas-concentration
""".split())
LOCK = Lock()
TIMEOUT = 7


def stamp(ts=None):
    dt = datetime.now() if ts is None else datetime.fromtimestamp(ts)
    return dt.astimezone().isoformat(timespec="seconds")


def profile():
    return Profile(os.environ.get("MI_PROFILE") or default_profile_name())


def find(registry, query="", room="", home=""):
    default = read_config().get("home") or {}
    return registry.filter(home_id=default.get("id"), home=home, room=room, search=query)


def summary(device, online=True):
    row = {"name": device.name, "room": device.room_name, "home": device.home_name,
           "model": device.model}
    if device.alias:
        row["alias"] = device.alias
    if online:
        row["online"] = device.online
    return row


def cached(query=""):
    # Manual diagnostics only. MCP and cloud errors never fall back to this.
    registry = Registry.read(profile())
    if not registry:
        return {"error": "没有本地清单"}
    return {"source": "cache_names_only", "synced_at": stamp(registry.synced_at),
            "devices": [summary(d, False) for d in find(registry, query)]}


def read_state(api, device, spec):
    props = [p for p in spec.properties if p.readable and p.name in ALLOWED]
    if not props:
        return {"error": "未找到支持查询的属性。只上报事件的传感器可能没有当前值。"}
    rows = api.get_props([{"did": device.did, "siid": p.siid, "piid": p.piid}
                          for p in props])
    by_id = {(r.get("siid"), r.get("piid")): r for r in rows
             if r.get("did", device.did) == device.did}
    values = []
    missing = []
    for p in props:
        row = by_id.get((p.siid, p.piid), {})
        value = row.get("value")
        if (row.get("code") != 0 or not isinstance(value, (int, float))
                or not math.isfinite(value)):
            missing.append(p.full_name)
            continue
        out = {"property": p.full_name, "service_id": p.siid, "value": value}
        if p.unit and p.unit != "none":
            out["unit"] = unit_symbol(p.unit)
        for item in p.value_list:
            if item.value == value:
                out["label"] = item.description
                break
        values.append(out)
    result = {"values": values, "unavailable": missing}
    if not values:
        result["error"] = "米家未返回有效读数，无法判断当前状态。"
    return result


def live(name, query="", room="", home=""):
    prof = profile()
    with Session(prof, timeout=TIMEOUT) as session:
        api = CloudApi(session)
        reg = Registry(api.fetch_all(), prof.read_aliases())
        devices = find(reg, query, room, home)
        if name == "mijia_devices":
            return {"devices": [summary(d) for d in devices], "count": len(devices)}
        exact = [d for d in devices if query in (d.name, d.alias)]
        matches = exact or devices
        if len(matches) != 1:
            return {"error": "请指定设备和房间" if matches else "没有匹配的设备",
                    "candidates": [summary(d) for d in matches]}
        device = matches[0]
        result = {"device": summary(device)}
        if not device.online:
            return dict(result, error="米家标记为离线，当前状态未知。")
        with SpecStore(prof, timeout=TIMEOUT) as store:
            result.update(read_state(api, device, store.get(device.urn)))
        return result


def query_home(name, args):
    if name not in ("mijia_devices", "mijia_state") or not isinstance(args, dict):
        return {"error": "仅支持米家清单和状态查询"}
    if any(k not in ("query", "room", "home") or not isinstance(v, str)
           or len(v) > 100 for k, v in args.items()):
        return {"error": "查询参数无效"}
    args = {k: v.strip() for k, v in args.items()}
    if name == "mijia_state" and not args.get("query"):
        return {"error": "请指定设备名称"}
    try:
        with LOCK:
            result = live(name, **args)
        return dict(result, source="xiaomi_cloud", queried_at=stamp())
    except NotAuthenticated:
        return {"error": "请在 Mac 上重新登录米家", "reason": "auth"}
    except NetworkError:
        return {"error": "无法连接米家或设备规格服务，状态未知", "reason": "network"}
    except CloudError as e:
        if e.code == 401 or "获取 token 失败" in str(e):
            return {"error": "米家授权未能续期，请检查登录", "reason": "auth"}
        return {"error": "米家云端查询未成功", "reason": "cloud"}
    except SpecNotFound:
        return {"error": "米家未提供此设备的规格", "reason": "spec"}
    except PermissionError:
        return {"error": "当前进程无法读写米家本地配置", "reason": "permission"}
    except Exception:
        # Exception text may contain a credential, a URL or a private path.
        return {"error": "米家查询失败，请检查本机 mi-home-cli 版本和配置", "reason": "local"}


def tool(name, description):
    fields = {"query": "设备名、别名或型号关键词", "room": "房间名", "home": "家庭名"}
    return {"name": name, "description": description,
            "annotations": {"readOnlyHint": True, "destructiveHint": False,
                            "openWorldHint": True},
            "inputSchema": {"type": "object", "additionalProperties": False,
                            "properties": {k: {"type": "string", "maxLength": 100,
                                               "description": v} for k, v in fields.items()},
                            "required": ["query"] if name == "mijia_state" else []}}


TOOLS = [
    tool("mijia_devices", "按需查米家云端设备和在线标记，可按名称和房间筛选。在线不代表已开机。"),
    tool("mijia_state", "按需查一台米家设备的云端读数。查询时间不代表采样时间。不可由缺失值推断开关或有人。"),
]


def dispatch(req):
    if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    if "id" not in req:
        return None
    reply = {"jsonrpc": "2.0", "id": req["id"]}
    method, params = req["method"], req.get("params", {})
    if not isinstance(params, dict):
        return dict(reply, error={"code": -32602, "message": "Invalid params"})
    if method == "initialize":
        v = params.get("protocolVersion")
        versions = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
        result = {"protocolVersion": v if v in versions else versions[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "mykaki-home", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        if params.get("name") not in [t["name"] for t in TOOLS]:
            return dict(reply, error={"code": -32602, "message": "Unknown tool"})
        data = query_home(params["name"], params.get("arguments", {}))
        result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                  "isError": "error" in data}
    else:
        return dict(reply, error={"code": -32601, "message": "Method not found"})
    return dict(reply, result=result)


def serve():
    for line in sys.stdin:
        try:
            response = dispatch(json.loads(line))
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    if not sys.argv[1:]:
        serve()
    else:
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument("mode", choices=("cache", "list", "state"))
        parser.add_argument("query", nargs="?", default="")
        parser.add_argument("--room", default="")
        parser.add_argument("--home", default="")
        args = vars(parser.parse_args())
        mode = args.pop("mode")
        if mode == "cache":
            data = cached(args["query"])
        else:
            data = query_home("mijia_state" if mode == "state" else "mijia_devices", args)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        if "error" in data:
            sys.exit(10 if data.get("reason") == "auth" else 1)
