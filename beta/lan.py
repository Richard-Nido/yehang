"""Candidate addresses belonging to active local network interfaces."""

from ipaddress import IPv4Address, IPv4Network
import socket

import psutil

FAKE_IP = IPv4Network("198.18.0.0/15")


def addresses():
    candidates = []
    try:
        stats = psutil.net_if_stats()
        for name, addrs in psutil.net_if_addrs().items():
            interface = stats.get(name)
            lower = name.casefold()
            if (
                not interface
                or not interface.isup
                or any(
                    word in lower
                    for word in (
                        "loopback",
                        "virtual",
                        "vmware",
                        "vbox",
                        "vethernet",
                        "docker",
                        "tailscale",
                        "flclash",
                        "clash",
                        "mihomo",
                        "sing-box",
                        "singbox",
                        "tun",
                        "tap",
                        "vpn",
                        "bridge",
                        "awdl",
                        "llw",
                    )
                )
            ):
                continue
            if "pointopoint" in (interface.flags or ""):
                continue
            wifi = (
                any(
                    word in lower
                    for word in ("wi-fi", "wifi", "wlan", "无线", "airport")
                )
                or lower == "en0"
            )
            for addr in addrs:
                if addr.family != socket.AF_INET:
                    continue
                ip = IPv4Address(addr.address)
                if (
                    ip.is_loopback
                    or ip.is_multicast
                    or ip.is_unspecified
                    or ip.is_reserved
                    or ip in FAKE_IP
                ):
                    continue
                candidates.append((ip.is_link_local, not wifi, name, str(ip)))
    except (OSError, psutil.Error):
        pass
    return [dict(interface=name, ip=ip) for _, _, name, ip in sorted(candidates)]
