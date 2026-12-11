"""Public business phones. Only look up identities in the ministry snapshot."""
import re
import time
from html import unescape
from threading import Lock
from urllib.parse import quote

from company_sites import EMAIL, SEARCH, PROFILE, find_site
from polite_http import Unavailable, fetch, all_paused
from registry import RegistryError, address_of, company_name, text

BATCH = 1
CACHE = {}
CACHE_LOCK = Lock()
LOOKUP_LOCKS = [Lock() for _ in range(64)]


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


def site_hints(field):
    # These are leads only. A website must independently publish matching identifiers.
    urls = []
    site = re.search(r'>Веб-сайт</strong>(.*?)</div>', field, re.S | re.I)
    if site:
        urls.extend(unescape(u) for u in re.findall(r'href="(https?://[^"]+)"', site[1]))
    for email in EMAIL.findall(field):
        urls.append('https://' + email.split('@')[1])
    return {'hints': list(dict.fromkeys(urls))[:3]} if urls else None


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
        return site_hints(cells[4])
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
        return site_hints(section)
    # Ignore footers, related companies, masked values and numbers outside the phone field.
    field = re.split(r'</div>|<strong\b|<h[1-6]\b', section[label.end():], maxsplit=1)[0]
    for href, visible in re.findall(r'<a\b[^>]*href="tel:([^"]+)"[^>]*>([^<]*)</a>', field, re.I):
        phone = normal_phone(visible)
        if phone and phone == normal_phone(href):
            return {'phone': phone, 'source': COMPANIUM.base + '/id/' + ogrn}
    return site_hints(section)


class Directory:
    def __init__(self, base, path, parser, timeout):
        self.base, self.path, self.parser, self.timeout = base, path, parser, timeout

    def lookup(self, inn, ogrn):
        url = self.base + self.path.format(inn=inn, ogrn=ogrn)
        try:
            body, _ = fetch(url, time.monotonic() + self.timeout + 16, gap=6, timeout=self.timeout)
            contact = self.parser(body, inn, ogrn)
            return contact, 'found' if contact and contact.get('phone') else 'missing'
        except Unavailable as exc:
            return None, 'missing' if str(exc) in ('http_404', 'http_410') else str(exc)
        except ValueError:
            return None, 'unverified'


COMPANIUM = Directory('https://companium.ru', '/id/{ogrn}', parse_card, 6)
RADAR = Directory('https://xn--80aalsylcdbk.xn--p1ai',
                  quote('/строительные-компании-россии/') + '?q={inn}', parse_radar, 30)


def lookup(pair, name='', city=''):
    # Concurrent requests for the same company share the result, including failures.
    lock = LOOKUP_LOCKS[hash(pair) % len(LOOKUP_LOCKS)]
    if not lock.acquire(timeout=8):
        return {'status': 'unavailable', 'reason': 'busy'}
    try:
        with CACHE_LOCK:
            stored = CACHE.get(pair)
            if stored and stored[0] > time.monotonic():
                return stored[1]
        result = search(pair, name, city)
        ttl = 86400 if result.get('phone') else 600 if result.get('status') == 'unavailable' else 3600
        with CACHE_LOCK:
            CACHE[pair] = (time.monotonic() + ttl, result)
        return result
    finally:
        lock.release()


def search(pair, name, city):
    inn, ogrn = pair
    deadline = time.monotonic() + 116
    sources = []
    if re.fullmatch('[0-9]{13}', ogrn):
        sources.append(COMPANIUM)
    if re.fullmatch('[0-9]{10}(?:[0-9]{2})?', inn):
        sources.append(RADAR)
    if not sources and not re.fullmatch('[0-9]{15}', ogrn):
        return {'status': 'invalid'}
    errors, hints = [], []
    for directory in sources:
        contact, state = directory.lookup(inn, ogrn)
        if contact and contact.get('phone'):
            return contact
        if contact:
            hints.extend(contact.get('hints', []))
        if state != 'missing':
            errors.append(state)
    result = find_site(pair, name, city, hints, normal_phone, deadline)
    if not result.get('phone') and errors:
        result.update(status='unavailable', reason=', '.join(errors + [result.get('reason', '')]).strip(', '))
    if not result.get('phone') and all_paused((COMPANIUM.base, RADAR.base, SEARCH, PROFILE)):
        result['paused'] = True
    return result


def city_of(general):
    address = address_of(general)
    match = re.search(r'(?:^|[,\s])(?:г\.?|город)\s+([А-ЯЁа-яё-]{3,45})\b', address)
    return match[1] if match else ''


def eligible_identities(snapshot, records):
    # A filter may hide another OGRN for the same INN. Exclude ambiguous pairs
    # before batching so one conflict cannot invalidate the entire cache read.
    registered = identities(snapshot.records)
    return {inn: ogrn for inn, ogrn in identities(records).items() if registered.get(inn) == ogrn}


def check_requested(snapshot, requested, limit):
    if not isinstance(requested, dict) or not 1 <= len(requested) <= limit:
        raise RegistryError('Проверьте размер группы для поиска телефонов.')
    registered = identities(snapshot.records)
    if any(not isinstance(ogrn, str) or registered.get(inn) != ogrn for inn, ogrn in requested.items()):
        raise RegistryError('Реквизиты не совпадают с реестром. Обновите выборку.')


def phone_batch(snapshot, requested, resolve=lookup):
    check_requested(snapshot, requested, BATCH)
    result = {}
    for inn, ogrn in requested.items():
        general = next(g for g, _ in snapshot.records if text(g.get('inn')) == inn)
        result[inn] = resolve((inn, ogrn), company_name(general), city_of(general))
    return result
