"""Direct, bounded requests to public journal sites."""
from collections import defaultdict
from contextlib import contextmanager
from ipaddress import ip_address, ip_network
import os
import random
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests


class SourceError(RuntimeError):
    pass


class AccessRestricted(SourceError):
    pass


def clean_url(value):
    value = str(value or '').strip().replace('&amp;', '&')
    try:
        p = urlsplit(value)
        port = p.port
        if p.scheme in ('http', 'https') and p.hostname and not p.username and not p.password and port in (None, 80, 443):
            return value
    except ValueError:
        pass
    return ''


def host(url):
    return (urlsplit(url).hostname or '').lower().removeprefix('www.')


BENCHMARK_RANGE = ip_network('198.18.0.0/15')


def check_public_url(url):
    if not clean_url(url):
        raise SourceError('不是有效的公开 HTTP/HTTPS 地址')
    parts = urlsplit(url)
    info = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    # Some desktop DNS forwarders return synthetic addresses for public names.
    # On the deployment server, require ordinary public DNS by default.
    allow_os_route = os.environ.get('CSSCI_OS_DNS_ROUTE') == '1' and '.' in parts.hostname and not parts.hostname.replace('.', '').isdigit()
    addresses = [ip_address(item[4][0]) for item in info]
    if not addresses or any(not address.is_global and not (allow_os_route and address in BENCHMARK_RANGE) for address in addresses):
        raise SourceError('地址未指向公网')


def canonical(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or '/', p.query, p.fragment))


class PublicHTTP:
    locks = defaultdict(threading.Lock)
    next_at = defaultdict(float)
    blocked = {}
    lock_guard = threading.Lock()

    def __init__(self, read_timeout=12):
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({'User-Agent': 'CSSCIArchiveWorker/1.0'})
        self.read_timeout = read_timeout

    def close(self):
        self.session.close()

    @contextmanager
    def request(self, url, allowed_hosts, referer=None, depth=0):
        if depth > 5 or host(url) not in allowed_hosts:
            raise SourceError('跳转目标超出本刊配置的域名范围')
        check_public_url(url)
        key = host(url)
        with self.lock_guard:
            lock = self.locks[key]
        redirect = None
        with lock:
            if key in self.blocked:
                raise AccessRestricted(self.blocked[key])
            delay = self.next_at[key] - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            try:
                with self.session.get(url, timeout=(6, self.read_timeout), allow_redirects=False,
                                      stream=True, headers={'Referer': referer} if referer else None) as response:
                    if response.status_code in (401, 403, 412, 429, 451, 483):
                        reason = f'HTTP {response.status_code}，源站限制访问'
                        if response.headers.get('Retry-After'):
                            reason += f'（Retry-After: {response.headers["Retry-After"][:60]}）'
                        self.blocked[key] = reason
                        raise AccessRestricted(reason)
                    if response.is_redirect:
                        redirect = urljoin(url, response.headers['Location'])
                    else:
                        response.raise_for_status()
                        yield response
            finally:
                self.next_at[key] = time.monotonic() + random.uniform(3, 5)
        if redirect:
            with self.request(redirect, allowed_hosts, referer, depth + 1) as response:
                yield response

    def page(self, url, allowed_hosts):
        with self.request(url, allowed_hosts) as response:
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 5_000_000:
                    raise SourceError('目录页面超过大小限制')
            content_type = response.headers.get('Content-Type', '')
            charset = response.encoding if 'charset' in content_type.lower() else None
            return response.url, bytes(data), charset
