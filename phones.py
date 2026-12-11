"""Public business phones. Only look up identities in the ministry snapshot."""
import re
import time
from html import unescape
from http.client import HTTPException
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from registry import RegistryError, text

USER_AGENT = 'ParseAPP/1.0 (+https://github.com/BobTheBugHunter/ParseAPP)'
BATCH = 1
MAX_BYTES = 2_000_000
INTERVAL = 2.0
CACHE = {}
CACHE_LOCK = Lock()


def identities(records):
    """Use a single registered OGRN per INN. Never guess from a company name."""
    by_inn = {}
    for general, _ in records:
        inn, ogrn = text(general.get('inn')), text(general.get('ogrn'))
        if (len(inn), len(ogrn)) not in ((10, 13), (12, 15), (10, 0), (12, 0)) or not re.fullmatch('[0-9]+', inn + ogrn):
            continue
        if inn not in by_inn or by_inn[inn] == '':
            by_inn[inn] = ogrn
        elif ogrn and by_inn[inn] != ogrn:
            by_inn[inn] = None
    return {inn: ogrn for inn, ogrn in by_inn.items() if ogrn is not None}


def normal_phone(value):
    value = unescape(value).strip()
    if not re.fullmatch(r'\+?[0-9()\s.-]+', value):
        return None
    digits = re.sub('[^0-9]', '', value)
    if len(digits) == 10:
        digits = '7' + digits
    if not re.fullmatch('[78][3489][0-9]{9}', digits) or len(set(digits[1:])) < 2:
        return None
    return f'+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:]}'


def parse_radar(html, inn, ogrn):
    # The search term is also echoed in the form. Only match the actual INN column.
    if not re.search(r'<th>ИНН</th>.*?<th>Контакты</th>', html, re.S):
        if re.search('Компании не найдены|Ничего не найдено|По вашему запросу ничего', html, re.I):
            return None
        raise ValueError('Unexpected directory layout')
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', html, re.S):
        cells = re.findall(r'<td\b[^>]*>(.*?)</td>', row, re.S)
        if len(cells) != 5 or cells[2].strip() != inn:
            continue
        card = re.search(r'href="(/компании/[0-9]+/)"', cells[1])
        if not card:
            continue
        for item in re.split(r'<br\s*/?>|[,;]', cells[4], flags=re.I):
            phone = normal_phone(re.sub('<[^>]*>', '', item))
            if phone:
                return {'phone': phone, 'source': RADAR.base + quote(card[1])}
    return None


def parse_card(html, inn, ogrn):
    # Verify the primary record, never a related company in a sidebar.
    for field, expected in (('inn', inn), ('ogrn', ogrn)):
        match = re.search(r'\bid="copy-' + field + r'"[^>]*>\s*([0-9]+)\s*<', html)
        if not match or (expected and match[1] != expected) or (field == 'inn' and len(match[1]) != 10):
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
        phone = normal_phone(visible)
        if phone and phone == normal_phone(href):
            return {'phone': phone, 'source': COMPANIUM.base + '/id/' + ogrn}
    return None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Directory:
    def __init__(self, base, path, parser, timeout):
        self.path, self.parser, self.timeout = path, parser, timeout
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
        with self.opener.open(Request(url, headers={'User-Agent': USER_AGENT}), timeout=self.timeout) as response:
            data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError('Page too large')
            return data.decode('utf-8-sig')

    def lookup(self, inn, ogrn):
        url = self.base + self.path.format(inn=inn, ogrn=ogrn)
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
                contact = self.parser(body, inn, ogrn)
                self.failures = 0
                if contact:
                    return contact, 'found'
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


COMPANIUM = Directory('https://companium.ru', '/id/{ogrn}', parse_card, 6)
RADAR = Directory('https://xn--80aalsylcdbk.xn--p1ai',
                  quote('/строительные-компании-россии/') + '?q={inn}', parse_radar, 30)


def lookup(pair):
    inn, ogrn = pair
    with CACHE_LOCK:
        stored = CACHE.get(pair)
        if stored and stored[0] > time.monotonic():
            return stored[1]
    sources = []
    if re.fullmatch('[0-9]{13}', ogrn):
        sources.append(COMPANIUM)
    if re.fullmatch('[0-9]{10}(?:[0-9]{2})?', inn):
        sources.append(RADAR)
    errors = []
    for directory in sources:
        contact, state = directory.lookup(inn, ogrn)
        if contact:
            result = contact
            break
        if state != 'missing':
            errors.append(state)
    else:
        if errors:
            return {'status': 'unavailable', 'reason': ', '.join(errors)}
        return {'status': 'missing' if sources else 'invalid'}
    with CACHE_LOCK:
        CACHE[pair] = (time.monotonic() + 86400, result)
    return result


def phone_batch(snapshot, requested):
    if not isinstance(requested, dict) or not 1 <= len(requested) <= BATCH:
        raise RegistryError('Проверьте размер группы для поиска телефонов.')
    registered = identities(snapshot.records)
    if any(not isinstance(ogrn, str) or registered.get(inn) != ogrn for inn, ogrn in requested.items()):
        raise RegistryError('Реквизиты не совпадают с реестром. Обновите выборку.')
    return {inn: lookup((inn, ogrn)) for inn, ogrn in requested.items()}
