#!/usr/bin/env python3
"""检查 RDK 热点是否开启；未开启则用指定 SSID/密码自动开启。

默认：SSID=AeroCopilot，密码=123456789，网段 10.42.0.1/24，接口 wlan0。

用法：
    python3 ensure_hotspot.py              # 检查，必要时自动开启
    python3 ensure_hotspot.py --check       # 只检查不修改；未开启时退出码 2
    python3 ensure_hotspot.py --ssid MyAP --password 12345678
    python3 ensure_hotspot.py --check --json

退出码：0=已开启/已成功开启；1=开启失败；2=仅检查且未开启。

实现说明：
- AP 由 NetworkManager 管理（nmcli），DHCP 用板载 busybox udhcpd（不依赖 dnsmasq）。
- 幂等：已符合要求时不重复建连接、不重复起 DHCP。
- 只依赖标准库 + 系统命令（nmcli/ip/ss/busybox）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

DEFAULT_SSID = "AeroCopilot"
DEFAULT_PASSWORD = "123456789"
DEFAULT_IFACE = "wlan0"
DEFAULT_CIDR = "10.42.0.1/24"
DEFAULT_CONF_DIR = "/root/aero-copilot"

NM_STATE_ACTIVATED = 100


def run(cmd, timeout=25):
    try:
        return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", "command not found: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout: %s" % " ".join(cmd))


def sh(cmd):
    return run(["/bin/sh", "-c", cmd])


def nm_fields(iface):
    r = run(["nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION",
             "device", "show", iface])
    fields = {}
    if r.returncode != 0:
        return fields
    for line in r.stdout.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
    name = fields.get("GENERAL.CONNECTION", "")
    if name and name != "--":
        c = run(["nmcli", "-t", "-f", "802-11-wireless.mode,802-11-wireless.ssid",
                 "connection", "show", name])
        for line in c.stdout.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                fields[key.strip()] = value.strip()
    return fields


def nm_state_code(fields):
    raw = fields.get("GENERAL.STATE", "").split(" ")[0]
    digits = "".join(ch for ch in raw if ch.isdigit())
    return int(digits) if digits else -1


def iface_ipv4(iface):
    r = run(["ip", "-4", "-o", "addr", "show", iface])
    for line in r.stdout.splitlines():
        parts = line.split()
        if "inet" in parts:
            return parts[parts.index("inet") + 1]
    return None


def dhcp_pid(conf_path):
    r = run(["pgrep", "-f", "udhcpd %s" % conf_path])
    pids = [p for p in r.stdout.split() if p.isdigit()]
    return int(pids[0]) if pids else None


def port67_listening():
    r = run(["ss", "-lnu"])
    for line in r.stdout.splitlines():
        if ":" in line and line.split()[3].endswith(":67"):
            return True
    return False


def dhcp_conf_text(start="10.42.0.10", end="10.42.0.50", gateway="10.42.0.1",
                   iface=DEFAULT_IFACE, conf_dir=DEFAULT_CONF_DIR):
    return "\n".join([
        "# AeroCopilot 热点 DHCP（busybox udhcpd）",
        "start           %s" % start,
        "end             %s" % end,
        "interface       %s" % iface,
        "opt     dns     %s" % gateway,
        "opt     subnet  255.255.255.0",
        "opt     router  %s" % gateway,
        "lease_file      %s/udhcpd.leases" % conf_dir,
        "pidfile         %s/udhcpd.pid" % conf_dir,
        "",
    ])


def ensure_dhcp(iface, conf_dir, check_only=False):
    """确保 DHCP 在跑；返回 (ok, message)。"""
    conf_path = os.path.join(conf_dir, "udhcpd.conf")
    wanted = dhcp_conf_text(iface=iface, conf_dir=conf_dir)

    pid = dhcp_pid(conf_path)
    if pid and port67_listening():
        return True, "DHCP 运行中（pid %d）" % pid

    if check_only:
        return False, "DHCP 未运行"

    if not shutil.which("busybox"):
        return False, "缺少 busybox，无法启动 DHCP"
    try:
        os.makedirs(conf_dir, exist_ok=True)
        if not os.path.exists(conf_path) or open(conf_path, encoding="utf-8").read() != wanted:
            with open(conf_path, "w", encoding="utf-8") as handle:
                handle.write(wanted)
        lease = os.path.join(conf_dir, "udhcpd.leases")
        open(lease, "a").close()
    except OSError as exc:
        return False, "写 DHCP 配置失败：%s" % exc

    r = run(["busybox", "udhcpd", conf_path])
    deadline = time.time() + 5
    while time.time() < deadline:
        if port67_listening():
            return True, "DHCP 已启动"
        time.sleep(0.2)
    return False, "DHCP 启动失败：%s" % (r.stderr or r.stdout).strip()


def ensure_ap(iface, ssid, password, cidr):
    """确保 NM 里有正确的 AP 连接并激活；返回 (ok, message)。"""
    names = run(["nmcli", "-t", "-f", "NAME", "connection", "show"]).stdout.split("\n")
    if ssid not in names:
        r = run(["nmcli", "connection", "add", "type", "wifi", "ifname", iface,
                 "con-name", ssid, "ssid", ssid, "autoconnect", "yes"])
        if r.returncode != 0:
            return False, "创建连接失败：%s" % (r.stderr or r.stdout).strip()

    r = run(["nmcli", "connection", "modify", ssid,
             "802-11-wireless.mode", "ap",
             "802-11-wireless.band", "bg",
             "802-11-wireless.channel", "6",
             "ipv4.method", "manual",
             "ipv4.addresses", cidr,
             "ipv6.method", "ignore",
             "wifi-sec.key-mgmt", "wpa-psk",
             "wifi-sec.psk", password,
             "connection.autoconnect", "yes",
             "connection.autoconnect-priority", "100"])
    if r.returncode != 0:
        return False, "配置连接失败：%s" % (r.stderr or r.stdout).strip()

    r = run(["nmcli", "connection", "up", ssid], timeout=40)
    if r.returncode != 0:
        return False, "激活热点失败：%s" % (r.stderr or r.stdout).strip()
    return True, "热点已激活"


def main(argv=None):
    parser = argparse.ArgumentParser(description="检查并按需开启 RDK WiFi 热点")
    parser.add_argument("--ssid", default=DEFAULT_SSID)
    parser.add_argument("--password", default=DEFAULT_PASSWORD)
    parser.add_argument("--iface", default=DEFAULT_IFACE)
    parser.add_argument("--cidr", default=DEFAULT_CIDR)
    parser.add_argument("--conf-dir", default=DEFAULT_CONF_DIR)
    parser.add_argument("--check", action="store_true", help="只检查，不修改")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)

    report = {
        "iface": args.iface,
        "ssid_expected": args.ssid,
        "check_only": args.check,
        "state": None,
        "mode": None,
        "ssid": None,
        "ipv4": None,
        "dhcp": False,
        "hotspot_on": False,
        "actions": [],
        "message": "",
    }

    if not shutil.which("nmcli"):
        report["message"] = "未找到 nmcli（NetworkManager 未安装或未运行）"
        return emit(report, args.json, 1)

    if not os.path.exists("/sys/class/net/%s" % args.iface):
        report["message"] = "接口不存在：%s" % args.iface
        return emit(report, args.json, 1)

    fields = nm_fields(args.iface)
    report["state"] = nm_state_code(fields)
    report["mode"] = fields.get("802-11-wireless.mode")
    report["ssid"] = fields.get("802-11-wireless.ssid")
    report["ipv4"] = iface_ipv4(args.iface)

    ap_ok = (report["state"] == NM_STATE_ACTIVATED
             and report["mode"] == "ap"
             and report["ssid"] == args.ssid
             and report["ipv4"] is not None
             and report["ipv4"].startswith(args.cidr.split("/")[0].rsplit(".", 1)[0]))

    if ap_ok:
        report["hotspot_on"] = True
        report["actions"].append("热点已开启，无需操作")
    elif args.check:
        report["message"] = "热点未开启（或配置不符）：mode=%s ssid=%s" % (
            report["mode"], report["ssid"])
        return emit(report, args.json, 2)
    else:
        ok, msg = ensure_ap(args.iface, args.ssid, args.password, args.cidr)
        report["actions"].append(msg)
        if not ok:
            report["message"] = msg
            return emit(report, args.json, 1)

        deadline = time.time() + 10
        while time.time() < deadline:
            fields = nm_fields(args.iface)
            report["state"] = nm_state_code(fields)
            report["mode"] = fields.get("802-11-wireless.mode")
            report["ssid"] = fields.get("802-11-wireless.ssid")
            report["ipv4"] = iface_ipv4(args.iface)
            if (report["state"] == NM_STATE_ACTIVATED and report["mode"] == "ap"
                    and report["ssid"] == args.ssid and report["ipv4"]):
                break
            time.sleep(0.5)
        report["hotspot_on"] = (report["state"] == NM_STATE_ACTIVATED
                                and report["mode"] == "ap"
                                and report["ssid"] == args.ssid)

    dhcp_ok, dhcp_msg = ensure_dhcp(args.iface, args.conf_dir, check_only=args.check)
    report["dhcp"] = dhcp_ok
    report["actions"].append(dhcp_msg)

    if report["hotspot_on"] and dhcp_ok:
        report["message"] = "热点已开启：%s（%s），DHCP %s" % (
            args.ssid, report["ipv4"] or args.cidr, "正常" if dhcp_ok else "异常")
        return emit(report, args.json, 0)

    report["message"] = "热点未完全就绪：hotspot=%s dhcp=%s" % (
        report["hotspot_on"], dhcp_ok)
    return emit(report, args.json, 1 if not report["hotspot_on"] else 0)


def emit(report, as_json, code):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("[检查] 接口=%s state=%s mode=%s ssid=%s ipv4=%s" % (
            report["iface"], report["state"], report["mode"],
            report["ssid"], report["ipv4"]))
        for action in report["actions"]:
            print("[动作] %s" % action)
        print("[结果] %s" % report["message"])
    return code


if __name__ == "__main__":
    sys.exit(main())