"""This machine's addresses on the local network (for watch party invites)."""

from __future__ import annotations

import ipaddress
import socket


def _private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.version == 4 and (ip.is_private or address.startswith("100.")) and not ip.is_loopback and not ip.is_link_local


def lan_addresses() -> list[str]:
    """IPv4 addresses other devices can reach, the default route's first.

    Tailscale (100.x) counts too: with it, invites also work outside the home.
    """
    found: list[str] = []
    try:
        # No packet is sent: connecting a UDP socket only picks the outgoing interface.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            found.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    unique = []
    for address in found:
        if _private(address) and address not in unique:
            unique.append(address)
    return unique
