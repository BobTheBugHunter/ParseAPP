"""Active public procurement notices for conservation work on heritage sites."""
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

ORIGIN = 'https://sprosradar.ru'
PUBLIC_PAGE = 'https://parse-app-min-min-minkults.vercel.app'
SEED = Path(__file__).with_name('snapshot') / 'tender-feed.json'
QUERIES = (('объектов культурного наследия', 3), ('реставрация', 1))
PAGE_SIZE = 20
REGIMES = {'44': '44-ФЗ', '223': '223-ФЗ', '615': 'ПП РФ № 615'}
HERITAGE = re.compile(r'объект\w* культурн\w* наследи\w*|\bокн\b|памятник\w* (?:архитектур\w*|истории|культуры)', re.I)
LICENSE = re.compile(r'лицензи\w*\s+(?:минкульт\w*|министерств\w* культуры)', re.I)
WORK = re.compile(r'сохранени\w*|реставраци\w*|консерваци\w*|приспособлени\w*|'
                  r'проектн\w*|проектировани\w*|изыскани\w*|ремонт\w*|'
                  r'историко[ -]культурн\w* экспертиз\w*|противоаварийн\w*|'
                  r'авторск\w* надзор\w*|инженерн\w* обследовани\w*', re.I)
UNRELATED = re.compile(r'^.{0,100}\b(?:услуг\w* по охран\w*|охранн\w* услуг\w*|'
                       r'доставк\w* периодическ\w*|обработк\w* и восстановлени\w* тел)\b', re.I)
OTHER_PROCEDURE = re.compile(r'предварительн\w* отбор\w*|обосновывающ\w* исключени\w* объектов|'
                             r'независим\w* экспертиз\w* выполненн\w* работ\w*', re.I)
EXPERTISE_ONLY = re.compile(r'^.{0,60}проведени\w* государственн\w* историко[ -]культурн\w* экспертиз\w*', re.I)
UNSAFE_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def cleaned(value, limit=500):
    return ' '.join(UNSAFE_XML.sub('', str(value or '')).split())[:limit]


def notice(row, now):
    number, law = cleaned(row.get('purchase_number'), 30), cleaned(row.get('legal_regime'), 4)
    if not re.fullmatch('[0-9]{11,25}', number) or law not in REGIMES:
        return None
    subject = cleaned(row.get('title'), 1800)
    if (not WORK.search(subject) or not (HERITAGE.search(subject) or LICENSE.search(subject))
            or UNRELATED.search(subject) or OTHER_PROCEDURE.search(subject) or EXPERTISE_ONLY.search(subject)):
        return None
    deadline = timestamp(row.get('application_deadline'))
    published = timestamp(row.get('source_published_at'))
    status = row.get('currentness')
    if (not isinstance(status, dict) or status.get('state') != 'open' or not deadline or deadline <= now
            or not published or published > now):
        return None
    source = cleaned(row.get('eis_url'), 1200)
    try:
        url = urlsplit(source)
        if (url.scheme != 'https' or url.netloc not in ('zakupki.gov.ru', 'www.zakupki.gov.ru')
                or not url.path.startswith('/epz/') or number not in parse_qs(url.query).get('regNumber', [])):
            return None
    except ValueError:
        return None
    try:
        cost = Decimal(str(row.get('price')))
        price = f'{cost:,.2f}'.replace(',', ' ').replace('.', ',') if cost.is_finite() and 0 <= cost < 10**15 else ''
    except InvalidOperation:
        price = ''
    return dict(number=number, law=law, title=subject, link=source, price=price,
                customer=cleaned(row.get('customer_name')),
                published=published.isoformat(), deadline=deadline.isoformat())


def assemble(pages, now):
    """Keep one publication per law and registry number, regardless of search terms."""
    entries = {}
    seen_by_query = {}
    totals = {}
    for query, page in pages:
        rows = page['results']
        seen_by_query[query] = seen_by_query.get(query, 0) + len(rows)
        totals[query] = max(totals.get(query, 0), int(page.get('total', 0)))
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = notice(row, now)
            if item:
                key = item['law'], item['number']
                if key not in entries or entries[key]['published'] < item['published']:
                    entries[key] = item
    return dict(checked_at=now.isoformat(), source=ORIGIN, items=sorted(entries.values(),
                key=lambda i:(i['published'],i['number']),reverse=True),
                truncated=any(seen_by_query.get(q, 0) < t for q,t in totals.items()))


def retrieve():
    pages = []
    for query, count in QUERIES:
        params = dict(q=query,state='open',fields='compact',limit=PAGE_SIZE)
        used = set()
        for _ in range(count):
            query_string = urlencode(params)
            request = Request(ORIGIN+'/api/tenders?'+query_string,headers={'Accept':'application/json'})
            with urlopen(request, timeout=16) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ValueError('Ответ источника слишком большой')
            data = json.loads(body)
            if not isinstance(data, dict) or not isinstance(data.get('results'), list):
                raise ValueError('Формат выдачи источника изменился')
            freshness = data.get('freshness')
            if isinstance(freshness, dict) and freshness.get('snapshot_stale') is True:
                raise ValueError('Источник пометил свои данные как устаревшие')
            pages.append((query,data))
            cursor = data.get('next_cursor')
            if not isinstance(cursor, str) or not cursor or len(cursor) > 2048 or cursor in used:
                break
            used.add(cursor)
            params['cursor'] = cursor
    return assemble(pages, datetime.now(timezone.utc))


def load_seed():
    return json.loads(SEED.read_text(encoding='utf-8'))


def active(snapshot, now=None):
    current = now or datetime.now(timezone.utc)
    return [item for item in snapshot['items'] if (timestamp(item['deadline']) or current) > current]


def public_data(snapshot, mode):
    now = datetime.now(timezone.utc)
    checked = timestamp(snapshot.get('checked_at'))
    stale = not checked or now - checked >= timedelta(hours=6)
    return dict(snapshot, mode=mode, stale=stale, items=active(snapshot, now))


def xml(snapshot, page_url, feed_url):
    root = ET.Element('rss', {'version':'2.0', 'xmlns:atom':'http://www.w3.org/2005/Atom'})
    channel = ET.SubElement(root,'channel')
    def field(parent, name, value):
        ET.SubElement(parent,name).text = value
    field(channel,'title','ParseAPP — закупки по сохранению культурного наследия')
    field(channel,'link',page_url)
    checked = timestamp(snapshot.get('checked_at'))
    description = 'Открытые закупки по предмету извещения. Условия лицензирования проверяйте в документации.'
    if checked:
        description += f' Срез источника от {checked:%d.%m.%Y %H:%M} UTC.'
        field(channel,'lastBuildDate',format_datetime(checked,usegmt=True))
    if snapshot.get('truncated'):
        description += ' Поисковая выборка имеет ограниченный охват.'
    if snapshot.get('stale'):
        description += ' Обновление этого среза пока не подтверждено.'
    field(channel,'description',description)
    field(channel,'language','ru')
    field(channel,'ttl','180')
    ET.SubElement(channel,'atom:link',href=feed_url,rel='self',type='application/rss+xml')
    for entry in active(snapshot):
        item = ET.SubElement(channel,'item')
        field(item,'title',entry['title'])
        field(item,'link',entry['link'])
        ET.SubElement(item,'guid',isPermaLink='false').text = f"parseapp:{entry['law']}:{entry['number']}"
        field(item,'pubDate',format_datetime(timestamp(entry['published']),usegmt=True))
        field(item,'category',REGIMES[entry['law']])
        deadline = timestamp(entry['deadline'])
        parts = [entry['customer'], f'НМЦК {entry["price"]} ₽' if entry['price'] else '',
                 f'Приём заявок до {deadline:%d.%m.%Y %H:%M} UTC']
        field(item,'description','. '.join(part for part in parts if part))
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)
