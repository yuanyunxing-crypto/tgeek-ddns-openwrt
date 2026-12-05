#!/usr/bin/env python3
"""TGEEK DDNS event client for OpenWrt; no periodic polling."""

import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import syslog
import time
import urllib.error
import urllib.request
import uuid

CONFIG_FILE = Path("/etc/tgeek-nas-ddns.json")
DEFAULTS = {
    "receiver_url": "http://192.168.2.6:8765/trigger",
    "token_file": "/etc/tgeek-nas-ddns.token",
    "ipv4_interfaces": ["wan", "wan2"],
    "ipv6_interface": "wan6",
    "debounce_seconds": 5,
    "retry_delays": [5, 10, 20, 40, 60],
    "curl_timeout": 8,
    "probe_urls": {
        "A": ["https://api.ipify.org", "https://ipv4.icanhazip.com"],
        "AAAA": ["https://api6.ipify.org", "https://ipv6.icanhazip.com"]
    },
    "state_file": "/var/run/tgeek-nas-ddns-state.json",
    "lock_file": "/var/lock/tgeek-nas-ddns.lock"
}


class EventError(Exception):
    pass


def log(message):
    syslog.syslog(syslog.LOG_INFO, "tgeek-nas-ddns: " + str(message))


def load_config():
    if not CONFIG_FILE.is_file():
        raise EventError("配置文件不存在: " + str(CONFIG_FILE))
    with CONFIG_FILE.open(encoding="utf-8") as stream:
        supplied = json.load(stream)
    config = dict(DEFAULTS)
    config.update(supplied)
    if not config.get("receiver_url", "").startswith(("http://", "https://")):
        raise EventError("receiver_url 无效")
    interfaces = config.get("ipv4_interfaces")
    if not isinstance(interfaces, list) or not interfaces:
        raise EventError("ipv4_interfaces 必须是非空数组")
    for name in interfaces + [config.get("ipv6_interface", "")]:
        if name and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            raise EventError("逻辑接口名称无效")
    return config


def interface_status(name):
    result = subprocess.run(
        ["ubus", "call", "network.interface." + name, "status"],
        check=True, capture_output=True, text=True, timeout=6
    )
    data = json.loads(result.stdout)
    if not data.get("up"):
        return None
    device = data.get("l3_device") or data.get("device")
    if not device:
        return None
    return data, device


def valid_public(value, version):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if address.version != version or not address.is_global or address.is_multicast:
        return None
    if version == 6 and address not in ipaddress.ip_network("2000::/3"):
        return None
    return str(address)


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
            address = valid_public(result.stdout.strip(), version)
            if address:
                return address
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def active_default_device():
    result = subprocess.run(
        ["ip", "-4", "route", "get", "1.1.1.1"],
        check=True, capture_output=True, text=True, timeout=5
    )
    match = re.search(r"\bdev\s+(\S+)", result.stdout)
    return match.group(1) if match else None


def collect_snapshot(config):
    ipv4 = {}
    devices = {}
    for name in config["ipv4_interfaces"]:
        try:
            status = interface_status(name)
            if not status:
                continue
            _, device = status
            devices[name] = device
            value = probe_public_ip("A", device, config)
            if value:
                ipv4[name] = value
        except (EventError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            continue

    active_ipv4 = None
    try:
        default_device = active_default_device()
        matches = [name for name, device in devices.items() if device == default_device]
        if len(matches) == 1 and matches[0] in ipv4:
            name = matches[0]
            active_ipv4 = {"interface": name, "address": ipv4[name]}
    except (OSError, subprocess.SubprocessError):
        pass

    ipv6 = None
    ipv6_interface = config.get("ipv6_interface")
    if ipv6_interface:
        try:
            status = interface_status(ipv6_interface)
            if status:
                _, device = status
                value = probe_public_ip("AAAA", device, config)
                if value:
                    ipv6 = {"interface": ipv6_interface, "address": value}
        except (EventError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass

    snapshot = {
        "ipv4": ipv4,
        "active_ipv4": active_ipv4,
        "ipv6": ipv6
    }
    if not ipv4 and not ipv6:
        raise EventError("所有配置线路均未取得可验证的公网地址")
    return snapshot


def send_event(config, token, event):
    body = json.dumps(event, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        config["receiver_url"],
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-DDNS-Token": token,
            "User-Agent": "TGEEK-OpenWrt-DDNS-Event/1.1"
        },
        method="POST"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        if response.status != 202:
            raise EventError("接收端返回 HTTP " + str(response.status))
        return response.read(1024).decode("utf-8", "replace")


def save_state(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def run(source, action, manual=False):
    config = load_config()
    if not manual:
        watched = set(config["ipv4_interfaces"])
        if config.get("ipv6_interface"):
            watched.add(config["ipv6_interface"])
        if source not in watched:
            return 0

    token_path = Path(config["token_file"])
    token = token_path.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise EventError("Token 长度不足，要求至少 32 个字符")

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
                snapshot = collect_snapshot(config)
                state_path = Path(config["state_file"])
                previous = {}
                if state_path.is_file():
                    try:
                        previous = json.loads(state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        previous = {}
                if not manual and previous == snapshot:
                    log(source + " 地址及默认出口均未变化，跳过通知")
                    return 0

                event = {
                    "version": 1,
                    "source": source,
                    "action": "manual" if manual else action,
                    "timestamp": int(time.time()),
                    "nonce": uuid.uuid4().hex,
                    **snapshot
                }
                reply = send_event(config, token, event)
                save_state(state_path, snapshot)
                log(
                    source + " 通知已接收 | IPv4线路=" +
                    json.dumps(snapshot["ipv4"], ensure_ascii=False, sort_keys=True) +
                    " | 默认出口=" + json.dumps(snapshot["active_ipv4"], ensure_ascii=False) +
                    " | IPv6=" + json.dumps(snapshot["ipv6"], ensure_ascii=False) +
                    " | " + reply
                )
                return 0
            except (EventError, OSError, ValueError, KeyError,
                    subprocess.SubprocessError, urllib.error.URLError) as exc:
                last_error = str(exc) if isinstance(exc, EventError) else type(exc).__name__
                log(source + " 等待网络或接收端就绪: " + last_error)

        log(source + " 通知失败，未更新本地成功状态: " + last_error)
        return 2


def main():
    syslog.openlog("tgeek-nas-ddns")
    args = sys.argv[1:]
    if args and args[0] == "--sync":
        return run("boot/manual", "manual", manual=True)
    if len(args) != 3:
        return 0
    source, action, flags = args
    if action == "ifupdate":
        changed = any(flags == "1" for flags in [])
        if not changed:
            # Flags are passed as a comma-separated list from the hotplug hook.
            changed = any(item in ("addresses", "routes", "data") for item in flags.split(","))
        if not changed:
            return 0
    elif action not in ("ifup", "ifdown"):
        return 0
    return run(source, action)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EventError, OSError, ValueError, KeyError) as exc:
        log(str(exc))
        sys.exit(2)
