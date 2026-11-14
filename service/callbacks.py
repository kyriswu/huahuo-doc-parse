"""Full-result callbacks with bounded retries and DNS-pinned network connections."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class Destination:
    host: str
    port: int
    secure: bool
    path: str
    addresses: tuple[str, ...]


async def destination(url, settings):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not 1 <= port <= 65535 or any(c in url for c in "\r\n\x00") or len(url) > 4096:
            raise ValueError
        values = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), 5)
    except (ValueError, UnicodeError, OSError, TimeoutError):
        raise ValueError("Invalid or unresolved callback_url") from None
    addresses = tuple(dict.fromkeys(v[4][0] for v in values))
    allowed = {v.strip().lower().rstrip(".") for v in settings.callback_allowed_hosts.split(",") if v.strip()}
    if not addresses or len(addresses) > 8:
        raise ValueError("Callback destination has no addresses")
    for value in addresses:
        addr = ipaddress.ip_address(value)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if addr.is_link_local or addr.is_multicast or addr.is_unspecified or str(addr) == "100.100.100.200":
            raise ValueError("Callback metadata/link-local destinations are blocked")
        if not addr.is_global and host not in allowed:
            raise ValueError("Private callbacks require DOCLING_CALLBACK_ALLOWED_HOSTS")
    return Destination(host, port, parsed.scheme == "https", (parsed.path or "/") + ("?" + parsed.query if parsed.query else ""), addresses)


async def post_pinned(target, body, event_id, timeout, job_id):
    # Host header and TLS SNI use the validated hostname. Socket connection uses
    # only the previously resolved address, preventing a second DNS lookup.
    hostname = f"[{target.host}]" if ":" in target.host else target.host
    host_header = hostname + (f":{target.port}" if target.port != (443 if target.secure else 80) else "")
    headers = {"Content-Type": "application/json", "Host": host_header, "Idempotency-Key": event_id,
               "X-Xberg-Event-Id": event_id, "X-Docling-Event-Id": event_id,
               "X-Xberg-Job-Id": job_id, "Connection": "close"}
    async with asyncio.timeout(timeout):
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            for address in target.addresses:
                ip = f"[{address}]" if ":" in address else address
                url = f"{'https' if target.secure else 'http'}://{ip}:{target.port}{target.path}"
                try:
                    # HTTP Core's SNI override also supplies the certificate's
                    # hostname check, while the connection origin is numeric.
                    async with client.stream("POST", url, content=body, headers=headers,
                                             extensions={"sni_hostname": target.host}) as response:
                        return response.status_code
                except httpx.HTTPError:
                    continue
    raise OSError("Callback connection failed")
