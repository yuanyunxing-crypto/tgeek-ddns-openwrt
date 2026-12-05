#!/bin/sh
set -eu

[ "$(id -u)" = "0" ] || { echo "请以 root 执行"; exit 1; }
cd "$(dirname "$0")"

install_deps() {
    if command -v apk >/dev/null 2>&1; then
        apk update
        apk add python3-light python3-urllib python3-codecs python3-idna curl ca-bundle
    elif command -v opkg >/dev/null 2>&1; then
        opkg update
        opkg install python3-light python3-urllib curl ca-bundle
    else
        echo "未找到 apk 或 opkg，无法自动安装依赖" >&2
        exit 1
    fi
}

command -v python3 >/dev/null 2>&1 || install_deps
command -v curl >/dev/null 2>&1 || install_deps
python3 -c 'import fcntl, ipaddress, json, urllib.request, syslog, uuid'

put() {
    src="$1"
    dst="$2"
    mode="$3"
    mkdir -p "$(dirname "$dst")"
    tmp="$(mktemp "$(dirname "$dst")/.tgeek-ddns.XXXXXX")"
    cp "$src" "$tmp"
    chmod "$mode" "$tmp"
    mv -f "$tmp" "$dst"
}

if [ -e /etc/hotplug.d/iface/95-nas-ddns ]; then
    backup_dir="/root/tgeek-ddns-backup"
    mkdir -p "$backup_dir"
    stamp="$(date +%Y%m%d-%H%M%S)"
    cp -p /etc/hotplug.d/iface/95-nas-ddns "$backup_dir/95-nas-ddns.$stamp.bak"
    echo "已备份原 95-nas-ddns 到 $backup_dir"
fi

put tgeek-nas-ddns-event.py /usr/sbin/tgeek-nas-ddns-event.py 755
put 95-nas-ddns /etc/hotplug.d/iface/95-nas-ddns 755
put init.d-tgeek-nas-ddns /etc/init.d/tgeek-nas-ddns 755

if [ ! -s /etc/tgeek-nas-ddns.json ]; then
    put tgeek-nas-ddns.json.example /etc/tgeek-nas-ddns.json 600
else
    echo "保留现有 /etc/tgeek-nas-ddns.json"
fi

if [ ! -e /etc/tgeek-nas-ddns.token ]; then
    : > /etc/tgeek-nas-ddns.token
    chmod 600 /etc/tgeek-nas-ddns.token
    echo "已创建空 Token 文件，请填入与群晖相同的随机 Token"
fi

/etc/init.d/tgeek-nas-ddns enable
echo "安装完成。尚未执行公网更新；请先配置 Token 和接收地址，再运行："
echo "python3 /usr/sbin/tgeek-nas-ddns-event.py --sync"
