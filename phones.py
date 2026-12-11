"""Public business phones. Only look up identities in the ministry snapshot."""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape
from http.client import HTTPException
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from registry import RegistryError, text

USER_AGENT = 'ParseAPP/1.0 (+https://github.com/BobTheBugHunter/ParseAPP)'
BATCH = 10
MAX_BYTES = 2_000_000
INTERVAL = 2.0
CACHE = {}
CACHE_LOCK = Lock()


def identities(records):
    """Use a single registered OGRN per INN. Never guess from a company name."""
    by_inn = {}
    for general, _ in records:
        inn, ogrn = text(general.get('inn')), text(general.get('ogrn'))
        if (len(inn), len(ogrn)) not in ((10, 13), (12, 15)) or not re.fullmatch('[0-9]+', inn + ogrn):
            continue
        if by_inn.setdefault(inn, ogrn) != ogrn:
            by_inn[inn] = None
    return {inn: ogrn for inn, ogrn in by_inn.items() if ogrn}


def parse_card(html, inn, ogrn):
    # Both directories mark the primary company's tax and registration numbers.
    for field, expected in (('inn', inn), ('ogrn', ogrn)):
        match = re.search(r'\bid="copy-' + field + r'"[^>]*>\s*([0-9]+)\s*<', html)
        if not match or match[1] != expected:
            raise ValueError('Unverified registry identity')
    start = html.find('id="contacts"')
    if start < 0:
        return None
    section = re.split(r'</section>|<h2\b[^>]*\bid="(?!contacts")', html[start:start+16000], maxsplit=1)[0]
    label = re.search(r'>\s*Телефон(?:ы)?\s*</strong>', section, re.I)
    if not label:
        return None
    # Ignore footers, related companies, masked values and numbers outside the phone field.
    field = re.split(r'</div>|<strong\b|<h[1-6]\b', section[label.end():], maxsplit=1)[0]
    for href, visible in re.findall(r'<a\b[^>]*href="tel:([^"]+)"[^>]*>([^<]*)</a>', field, re.I):
        digits = re.sub('[^0-9]', '', unescape(visible))
        if not re.fullmatch('[78][3489][0-9]{9}', digits) or digits != re.sub('[^0-9]', '', href):
            continue
        if len(set(digits[1:])) < 2:
            continue
        return f'+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:]}'
    return None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Directory:
    def __init__(self, base):
        self.base = base
        self.lock = Lock()
        self.next_request = self.blocked_until = self.rules_expire = 0
        self.failures = 0
        self.opener = build_opener(NoRedirect())

    def read(self, url):
        delay = self.next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.next_request = time.monotonic() + INTERVAL
        with self.opener.open(Request(url, headers={'User-Agent': USER_AGENT}), timeout=5) as response:
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError('Page too large')
            return data.decode('utf-8-sig')

    def lookup(self, inn, ogrn, path):
        url = self.base + path + ogrn
        with self.lock:
            if time.monotonic() < self.blocked_until:
                return None, 'cooldown'
            try:
                if time.monotonic() >= self.rules_expire:
                    rules = RobotFileParser()
                    rules.parse(self.read(self.base + '/robots.txt').splitlines())
                    self.rules = rules
                    self.rules_expire = time.monotonic() + 3600
                if not self.rules.can_fetch(USER_AGENT, url):
                    return None, 'robots'
                body = self.read(url)
                if re.search(r'<title>[^<]*(?:captcha|капча|проверка браузера|доступ ограничен)', body, re.I):
                    self.blocked_until = time.monotonic() + 900
                    return None, 'challenge'
                phone = parse_card(body, inn, ogrn)
                self.failures = 0
                if phone:
                    return {'phone': phone, 'source': url}, 'found'
                return None, 'missing'
            except HTTPError as exc:
                reason = f'http_{exc.code}'
                if exc.code == 404 and exc.url == url:
                    return None, 'missing'
                if exc.code in (401, 403, 429):
                    retry = exc.headers.get('Retry-After', '')
                    self.blocked_until = time.monotonic() + max(900, int(retry) if retry.isdecimal() else 0)
            except URLError as exc:
                reason = type(exc.reason).__name__
            except (OSError, ValueError, HTTPException) as exc:
                reason = type(exc).__name__
            self.failures += 1
            if self.failures >= 3:
                self.blocked_until = time.monotonic() + 300
            return None, reason


CHECKO = Directory('https://checko.ru')
COMPANIUM = Directory('https://companium.ru')


def lookup(pair, directory):
    inn, ogrn = pair
    with CACHE_LOCK:
        stored = CACHE.get(pair)
        if stored and stored[0] > time.monotonic():
            return stored[1]
    path = '/entrepreneur/' if len(inn) == 12 else '/company/' if directory is CHECKO else '/id/'
    contact, state = directory.lookup(inn, ogrn, path)
    if state not in ('found', 'missing'):
        return {'status': 'unavailable', 'reason': state, 'directory': directory.base}
    result = contact or {'status': state}
    with CACHE_LOCK:
        CACHE[pair] = (time.monotonic() + (86400 if contact else 3600), result)
    return result


def phone_batch(snapshot, requested):
    if not isinstance(requested, dict) or not 1 <= len(requested) <= BATCH:
        raise RegistryError('Проверьте размер группы для поиска телефонов.')
    registered = identities(snapshot.records)
    if any(not ogrn or registered.get(inn) != ogrn for inn, ogrn in requested.items()):
        raise RegistryError('Реквизиты не совпадают с реестром. Обновите выборку.')
    jobs = {CHECKO: [], COMPANIUM: []}
    for pair in requested.items():
        directory = CHECKO if len(pair[0]) == 12 else min(
            jobs, key=lambda source: (source.blocked_until > time.monotonic(), len(jobs[source])))
        jobs[directory].append(pair)

    def search(directory):
        return {pair[0]: lookup(pair, directory) for pair in jobs[directory]}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(search, jobs)
    return first | second
