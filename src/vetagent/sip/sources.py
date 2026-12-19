"""Which network addresses may send the agent calls: the PBX only (no pjsua2 import, so it's testable)."""

from __future__ import annotations

import ipaddress
import logging
import socket

log = logging.getLogger(__name__)


def host_of(address: str) -> str:
    """'192.168.1.10:5060' -> '192.168.1.10'; '[fe80::1]:5060' -> 'fe80::1'; 'pbx.local' -> 'pbx.local'."""
    a = address.strip()
    if a.startswith("sip:") or a.startswith("sips:"):
        a = a.split(":", 1)[1]
    a = a.split(";", 1)[0]
    if a.startswith("["):
        return a[1:].split("]", 1)[0]
    if a.count(":") == 1:
        return a.split(":", 1)[0]
    return a


class SourceFilter:
    """Calls (and mid-call identity updates) are accepted only from these addresses. Anything else on the
    network could otherwise ring the agent directly and claim any caller ID."""

    def __init__(self, sources: list[str]):
        self.allowed: set[str] = set()
        for src in sources:
            host = host_of(src)
            try:
                self.allowed.add(str(ipaddress.ip_address(host)))
                continue
            except ValueError:
                pass
            try:  # a hostname: allow every address it resolves to now
                for info in socket.getaddrinfo(host, None):
                    self.allowed.add(str(ipaddress.ip_address(info[4][0])))
            except (socket.gaierror, ValueError):
                log.error("can't resolve allowed SIP source %r; calls from it will be refused", src)

    def allows(self, source_address: str) -> bool:
        try:
            return str(ipaddress.ip_address(host_of(source_address))) in self.allowed
        except ValueError:
            return False
