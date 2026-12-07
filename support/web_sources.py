"""Fetch explicitly permitted HTTPS policy pages without redirect or DNS scope bypasses."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit

from .document_blocks import MAX_HTML_BYTES, ExtractionError

FETCH_SECONDS = 12
MAX_REDIRECTS = 3
IPv6_TRANSLATION = (ipaddress.ip_network('64:ff9b::/96'), ipaddress.ip_network('64:ff9b:1::/48'))


def allowed_url(url: str, hosts: set[str]):
    """Accept a simple HTTPS URL on an exact operator-approved DNS hostname."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ExtractionError('web_destination', 'The source URL is invalid.') from None
    if (len(url) > 180 or re.search(r'[\x00-\x20\x7f\\]', url) or parsed.scheme != 'https'
            or not host or host not in hosts or not re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,63}', host)
            or parsed.username is not None or parsed.password is not None or port not in {443, None}
            or parsed.query or parsed.fragment):
        raise ExtractionError('web_destination', 'Use an approved HTTPS hostname on port 443 without credentials or query parameters.')
    return parsed


def public_ip(host: str) -> str:
    """Resolve only public addresses and pin the connection to one vetted result."""
    try:
        addresses = {ipaddress.ip_address(result[4][0]) for result in
                     socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except (OSError, ValueError):
        raise ExtractionError('web_dns', 'The source hostname could not be resolved.') from None
    if not addresses or any(not public_unicast(ip) for ip in addresses):
        raise ExtractionError('web_destination', 'The source hostname must resolve only to public addresses.')
    return str(sorted(addresses, key=lambda ip: (ip.version, int(ip)))[0])


def public_unicast(address) -> bool:
    """Exclude local, reserved, and IPv6 transition addresses from pinned connections."""
    if isinstance(address, ipaddress.IPv6Address) and (
            address.ipv4_mapped or address.sixtofour or address.teredo
            or any(address in network for network in IPv6_TRANSLATION)):
        return False
    return address.is_global and not (
        address.is_multicast or address.is_reserved or address.is_loopback
        or address.is_link_local or address.is_unspecified
    )


class PinnedHTTPS(http.client.HTTPSConnection):
    """Connect directly to the vetted IP and validate TLS against the hostname."""

    def __init__(self, host: str, address: str, timeout: float):
        """Keep the original hostname for SNI, certificate checking, and Host."""
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        """Open a socket by numeric IP, with no second DNS lookup or proxy."""
        raw = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def remaining(deadline: float) -> float:
    """Report the remaining absolute request allowance."""
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ExtractionError('web_timeout', 'The web source exceeded its time limit.')
    return seconds


def fetch_page(url: str, hosts: set[str]) -> tuple[str, bytes]:
    """Fetch UTF-8 HTML with bounded redirects, response bytes, and time."""
    deadline = time.monotonic() + FETCH_SECONDS
    for hop in range(MAX_REDIRECTS + 1):
        target = allowed_url(url, hosts)
        address = public_ip(target.hostname)
        connection = PinnedHTTPS(target.hostname, address, remaining(deadline))
        try:
            connection.request('GET', target.path or '/', headers={
                'Accept': 'text/html, application/xhtml+xml', 'Accept-Encoding': 'identity',
                'User-Agent': 'SupportDeskKnowledge/1',
            })
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader('Location')
                if not location or hop == MAX_REDIRECTS:
                    raise ExtractionError('web_redirect', 'The web source exceeded its redirect limit.')
                url = urljoin(url, location)
                continue
            if response.status != 200:
                raise ExtractionError('web_status', 'The web source did not return a successful HTML page.')
            media = response.getheader('Content-Type', '').lower().partition(';')[0].strip()
            if media not in {'text/html', 'application/xhtml+xml'}:
                raise ExtractionError('web_content_type', 'The web source must return HTML.')
            if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                raise ExtractionError('web_content_type', 'The web source must return uncompressed HTML.')
            length = response.getheader('Content-Length')
            if length and (not length.isdecimal() or len(length) > 9 or int(length) > MAX_HTML_BYTES):
                raise ExtractionError('file_limit', 'The web page exceeds 512 KiB.')
            data = bytearray()
            while len(data) <= MAX_HTML_BYTES:
                remaining(deadline)
                block = response.read1(min(65536, MAX_HTML_BYTES + 1 - len(data)))
                if not block:
                    return url, bytes(data)
                data.extend(block)
            raise ExtractionError('file_limit', 'The web page exceeds 512 KiB.')
        except TimeoutError:
            raise ExtractionError('web_timeout', 'The web source exceeded its time limit.') from None
        except (OSError, http.client.HTTPException):
            raise ExtractionError('web_network', 'The secure web request did not complete.') from None
        finally:
            connection.close()
    raise ExtractionError('web_redirect', 'The web source exceeded its redirect limit.')
