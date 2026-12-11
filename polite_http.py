"""Small, bounded public HTTPS reader shared by directories and company sites."""
import ipaddress
import os
import re
import socket
import ssl
import time
from collections import OrderedDict
from email.utils import parsedate_to_datetime
from http.client import HTTPException, HTTPSConnection
from threading import Lock
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

USER_AGENT = 'ParseAPP/2.0 (+https://github.com/BobTheBugHunter/ParseAPP)'
MAX_BYTES = 2_000_000
TLS = ssl.create_default_context()


class Unavailable(Exception):
    pass


def https_url(value):
    """No credentials, nonstandard ports, literal addresses or non-HTTPS callbacks."""
    try:
        if len(value) > 1024 or re.search(r'[\s\\\x00-\x1f]', value):
            return ''
        parts = urlsplit(value)
        host = (parts.hostname or '').encode('idna').decode('ascii').lower()
        if parts.scheme not in ('http', 'https') or parts.port is not None or '@' in parts.netloc:
            return ''
        if not re.fullmatch(r'(?:[a-z0-9][a-z0-9-]{0,62}\.)+(?:[a-z]{2,24}|xn--[a-z0-9-]+)', host):
            return ''
        if host.endswith(('.internal', '.local', '.localhost', '.home', '.test', '.invalid', '.onion')):
            return ''
        path = quote(parts.path or '/', safe='/%-._~')
        if '..' in unquote(path).split('/') or unquote(path).startswith('//'):
            return ''
        result = urlunsplit(('https', host, path, quote(parts.query, safe='&%+=,;:-_./'), ''))
        return result if len(result) <= 1024 else ''
    except (ValueError, UnicodeError):
        return ''


def domain(url):
    return (urlsplit(url).hostname or '').removeprefix('www.')


def public_address(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        # Some local VPN clients resolve every public name to a synthetic address.
        # This exception is opt-in on the operator's machine. HTTPS still checks the hostname.
        if (os.getenv('PARSEAPP_FAKE_DNS') == '1' and not os.getenv('VERCEL')
                and ip in ipaddress.ip_network('198.18.0.0/15')):
            continue
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback or
                (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))):
            raise Unavailable('private_address')
    if not addresses:
        raise Unavailable('no_address')
    return min(addresses, key=lambda a: a[0] != socket.AF_INET)


class PublicConnection(HTTPSConnection):
    def connect(self):
        # Connect to the checked IP, keeping the original DNS name for TLS and Host.
        family, kind, proto, _, addr = public_address(self.host)
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(self.timeout)
            sock.connect(addr)
            self.sock = TLS.wrap_socket(sock, server_hostname=self.host)


def retry_delay(value):
    try:
        return max(1800, int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 1800


def challenge(body):
    return bool(re.search(r'<title[^>]*>[^<]*(?:captcha|капча|проверка браузера|доступ ограничен|'
                          r'just a moment|access denied|вы не робот|security check|are you human)|'
                          r'(?:id|class)=["\'](?:challenge-form|cf-challenge|captcha-page)', body, re.I))


class Host:
    def __init__(self):
        self.lock = Lock()
        self.rules = {}
        self.last = self.blocked = self.failures = 0

    def request(self, url, gap, timeout, deadline, robots=False):
        now = time.monotonic()
        if self.blocked > now:
            raise Unavailable('cooldown')
        delay = max(0, self.last + gap - now) if self.last else 0
        if delay + 1 >= deadline - now:
            raise Unavailable('time_budget')
        if delay:
            time.sleep(delay)
        address = urlsplit(url)
        conn = PublicConnection(address.hostname, timeout=min(timeout, max(1, deadline-time.monotonic())), context=TLS)
        try:
            self.last = time.monotonic()
            conn.request('GET', address.path + ('?' + address.query if address.query else ''),
                         headers={'User-Agent': USER_AGENT, 'Accept-Encoding': 'identity', 'Connection': 'close'})
            with conn.getresponse() as resp:
                code = resp.status
                if code in (401, 403, 429, 503) or resp.getheader('Retry-After'):
                    self.blocked = time.monotonic() + retry_delay(resp.getheader('Retry-After', ''))
                    raise Unavailable(f'http_{code}')
                if code in (301, 302, 303, 307, 308):
                    return '', resp.getheader('Location') or ''
                if robots and code in (404, 410):
                    return '', None
                if code != 200:
                    raise Unavailable(f'http_{code}')
                mime = resp.headers.get_content_type()
                if mime not in ('text/plain', 'text/html', 'application/xhtml+xml', 'application/json'):
                    raise Unavailable('content_type')
                limit = 512_000 if robots else MAX_BYTES
                data = bytearray()
                while len(data) <= limit:
                    if time.monotonic() > deadline:
                        raise Unavailable('time_budget')
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                if len(data) > limit:
                    raise Unavailable('oversize')
                encoding = resp.headers.get_content_charset() or 'utf-8-sig'
                if encoding.lower() not in ('utf-8-sig', 'utf-8', 'utf8', 'cp1251', 'windows-1251', 'us-ascii'):
                    encoding = 'utf-8-sig'
                try:
                    body = data.decode(encoding)
                except UnicodeError:
                    body = data.decode('cp1251', errors='replace')
                if challenge(body):
                    self.blocked = time.monotonic() + 1800
                    raise Unavailable('challenge')
                return body, None
        except (OSError, HTTPException, ValueError) as error:
            raise Unavailable(type(error).__name__) from error
        finally:
            conn.close()

    def policy(self, origin, gap, timeout, deadline):
        saved = self.rules.get(origin)
        if saved and saved[0] > time.monotonic():
            return saved[1:]
        path = origin + '/robots.txt'
        for _ in range(2):
            content, redirect = self.request(path, gap, min(7, timeout), deadline, robots=True)
            if redirect is None:
                break
            path = https_url(urljoin(path, redirect))
            if not path or domain(path) != domain(origin) or urlsplit(path).path != '/robots.txt':
                raise Unavailable('robots_redirect')
        else:
            raise Unavailable('robots_redirect')
        if re.search(r'<(?:html|!doctype|body)\b', content, re.I):
            raise Unavailable('invalid_robots')
        rules = RobotFileParser()
        rules.parse(content.splitlines())
        rate = rules.request_rate(USER_AGENT)
        gap = max(gap, rules.crawl_delay(USER_AGENT) or 0, rate.seconds / max(1, rate.requests) if rate else 0)
        # RobotFileParser treats wildcard paths literally. Also enforce these exclusions.
        patterns, applies, seen_rules = [], False, False
        for line in content.splitlines():
            key, _, arg = line.partition('#')[0].partition(':')
            key, arg = key.lower().strip(), arg.strip()
            if key == 'user-agent':
                if seen_rules:
                    applies = False
                seen_rules = False
                applies |= arg == '*' or arg.lower() == 'parseapp'
            elif applies and key in ('disallow', 'allow', 'crawl-delay'):
                seen_rules = True
                if key == 'crawl-delay' and re.fullmatch(r'\d+(?:\.\d+)?', arg):
                    gap = max(gap, float(arg))
                if key == 'disallow' and ('*' in arg or arg.endswith('$')):
                    patterns.append(arg)
        self.rules[origin] = time.monotonic() + 3600, rules, gap, patterns
        return rules, gap, patterns

    def get(self, url, gap, timeout, deadline):
        if not self.lock.acquire(timeout=min(8, max(0, deadline - time.monotonic()))):
            raise Unavailable('busy')
        try:
            for _ in range(3):
                origin = 'https://' + urlsplit(url).netloc
                rules, wait, patterns = self.policy(origin, gap, timeout, deadline)
                path = unquote(url[len(origin):])
                if not rules.can_fetch(USER_AGENT, url) or any(wildcard(p, path) for p in patterns):
                    raise Unavailable('robots')
                body, redirect = self.request(url, max(gap, wait), timeout, deadline)
                if redirect is None:
                    self.failures = 0
                    return body, url
                target = https_url(urljoin(url, redirect))
                if not target or target == url or domain(target) != domain(url):
                    raise Unavailable('redirect')
                url = target
            raise Unavailable('redirect')
        except Unavailable as exc:
            if str(exc) not in ('http_404', 'http_410', 'cooldown', 'time_budget', 'robots'):
                self.failures += 1
                if self.failures >= 3:
                    self.blocked = max(self.blocked, time.monotonic() + 300)
            raise
        finally:
            self.lock.release()


def wildcard(pattern, path):
    # Match '*' without backtracking on untrusted robots files.
    parts = pattern.removesuffix('$').split('*')
    if not path.startswith(parts[0]):
        return False
    if len(parts) == 1:
        return path == parts[0]
    offset = len(parts[0])
    for part in parts[1:-1]:
        position = path.find(part, offset)
        if position < 0:
            return False
        offset = position + len(part)
    return path.endswith(parts[-1], offset) if pattern.endswith('$') else parts[-1] in path[offset:]


_hosts = OrderedDict()
_lock = Lock()


def all_paused(urls):
    with _lock:
        now = time.monotonic()
        return all((host := _hosts.get(domain(url))) and host.blocked > now for url in urls)


def fetch(url, deadline, gap=4, timeout=7):
    url = https_url(url)
    if not url:
        raise Unavailable('unsafe_url')
    key = domain(url)
    with _lock:
        if key not in _hosts:
            if len(_hosts) >= 1024:
                for other, state in list(_hosts.items()):
                    if not state.lock.locked() and max(state.last + 300, state.blocked) < time.monotonic():
                        del _hosts[other]
                        break
                else:
                    raise Unavailable('capacity')
            _hosts[key] = Host()
        host = _hosts[key]
        _hosts.move_to_end(key)
    return host.get(url, gap, timeout, deadline)
