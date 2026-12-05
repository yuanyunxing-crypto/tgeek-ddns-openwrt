#!/usr/bin/env python3
"""OpenWrt netifd event -> Synology DDNS receiver. No periodic polling."""

import fcntl
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import syslog
import time
import urllib.error
import urllib.request
import uuid

CONFIG_FILE = Path("/etc/tgeek-nas-ddns.json")
DEFAULT_CONFIG = {
    "receiver_url": "http://192.168.2.6:8765/trigger",
    "token_file": "/etc/tgeek-nas-ddns.token",
    "watch_interfaces": ["wan", "wan2", "wan6", "wan_6"],
    "debounce_seconds": 5,
    "retry_delays": [5, 10, 20, 40, 60],
    "curl_timeout": 8,
    "probe_urls": {
        "A": ["https://api.ipify.org", "https://ipv4.icanhazip.com"],
        "AAAA": ["https://api6.ipify.org", "https://ipv6.icanhazip.com"],
    },
    "state_dir": "/var/run/tgeek-nas-ddns",
    "lock_file": "/var/lock/tgeek-nas-ddns.lock",
}


class EventError(Exception):
    pass


def log(message):
    syslog.syslog(syslog.LOG_INFO, "tgeek-nas-ddns: " + str(message))


def load_config():
    if not CONFIG_FILE.is_file():
        raise EventError("配置文件不存在: " + str(CONFIG_FILE))
    with CONFIG_FILE.open(encoding="utf-8") as stream:
        config = dict(DEFAULT_CONFIG)
        config.update(json.load(stream))
    if not config.get("receiver_url", "").startswith(("http://", "https://")):
        raise EventError("receiver_url 无效")
    if not config.get("watch_interfaces"):
        raise EventError("watch_interfaces 不能为空")
    return config


def interface_status(iface):
    result = subprocess.run(
        ["ubus", "call", "network.interface." + iface, "status"],
        check=True, capture_output=True, text=True, timeout=6
    )
    data = json.loads(result.stdout)
    if not data.get("up"):
        raise EventError(iface + " 接口尚未 up")
    device = data.get("l3_device") or data.get("device")
    if not device:
        raise EventError(iface + " 没有可用 l3_device")
    return data, device


def candidate_families(iface, data):
    found = set()
    for entry in data.get("ipv4-address", []):
        try:
            address = ipaddress.ip_address(entry.get("address", ""))
            if address.version == 4 and not address.is_unspecified and not address.is_link_local:
                found.add("A")
        except ValueError:
            pass
    for entry in data.get("ipv6-address", []):
        try:
            address = ipaddress.ip_address(entry.get("address", ""))
            if address.version == 6 and address in ipaddress.ip_network("2000::/3"):
                found.add("AAAA")
        except ValueError:
            pass
    if iface.lower().endswith(("6", "_6")):
        found.add("AAAA")
    return found


def probe_public_ip(kind, device, config):
    family_flag = "-4" if kind == "A" else "-6"
    version = 4 if kind == "A" else 6
    timeout = int(config.get("curl_timeout", 8))
    for url in config.get("probe_urls", {}).get(kind, []):
        command = [
            "curl", "--silent", "--show-error", "--fail",
            "--noproxy", "*", "--connect-timeout", "3",
            "--max-time", str(timeout), "--interface", device,
            family_flag, url
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout + 2
            )
            if result.returncode:
                continue
            address = ipaddress.ip_address(result.stdout.strip())
            if address.version == version and address.is_global and not address.is_multicast:
                return str(address)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return None


def send_event(config, token, event):
    body = json.dumps(event, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        config["receiver_url"],
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-DDNS-Token": token,
            "User-Agent": "TGEEK-OpenWrt-DDNS-Event/1.0",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=8) as response:
        if response.status != 202:
            raise EventError("接收端返回 HTTP " + str(response.status))
        return response.read(1024).decode("utf-8", "replace")


def save_state(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def run(iface, action, address_flag, manual=False):
    config = load_config()
    if not manual:
        if action == "ifupdate" and address_flag != "1":
            return 0
        if action not in ("ifup", "ifupdate"):
            return 0
        if iface not in config["watch_interfaces"]:
            return 0

    token_path = Path(config["token_file"])
    token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise EventError("Token 长度不足，要求至少 32 个字符")

    state_dir = Path(config["state_dir"])
    state_path = state_dir / (iface + ".json")
    lock_path = Path(config["lock_file"])
    lock_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)

    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        time.sleep(max(0, int(config.get("debounce_seconds", 5))))
        delays = [0] + [int(x) for x in config.get("retry_delays", [5, 10, 20, 40, 60])]
        last_error = "线路未通过健康检查"

        for delay in delays:
            if delay:
                time.sleep(delay)
            try:
                data, device = interface_status(iface)
                families = candidate_families(iface, data)
                if not families:
                    raise EventError(iface + " 没有可检测的 IPv4/IPv6 地址")
                public = {}
                for kind in ("A", "AAAA"):
                    if kind in families:
                        value = probe_public_ip(kind, device, config)
                        if value:
                            public[kind] = value
                if not public:
                    raise EventError(iface + " 尚未通过公网连通性检查")
                previous = {}
                if state_path.is_file():
                    try:
                        previous = json.loads(state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        previous = {}
                if not manual and previous == public:
                    log(iface + " 地址未变化，跳过通知")
                    return 0

                event = {
                    "version": 1,
                    "source": iface,
                    "action": "manual" if manual else action,
                    "families": sorted(public.keys()),
                    "addresses": public,
                    "timestamp": int(time.time()),
                    "nonce": uuid.uuid4().hex,
                }
                reply = send_event(config, token, event)
                save_state(state_path, public)
                log(iface + " 网络正常，已通知群晖；地址族=" +
                    ",".join(event["families"]) + "；" + reply)
                return 0
            except (EventError, OSError, ValueError, KeyError,
                    subprocess.SubprocessError, urllib.error.URLError) as exc:
                last_error = str(exc) if isinstance(exc, EventError) else type(exc).__name__
                log(iface + " 等待网络就绪: " + last_error)

        log(iface + " 未通知群晖，健康检查失败: " + last_error)
        return 2


def main():
    syslog.openlog("tgeek-nas-ddns")
    args = sys.argv[1:]
    manual = bool(args and args[0] == "--manual")
    if manual:
        iface = args[1] if len(args) > 1 else "wan"
        return run(iface, "manual", "1", manual=True)
    if len(args) != 3:
        return 0
    return run(args[0], args[1], args[2])


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EventError, OSError, ValueError, KeyError) as exc:
        log(str(exc))
        sys.exit(2)
