"""Discover and read the published Ministry of Culture license dataset."""

import gzip
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from urllib.error import URLError
from urllib.request import Request, urlopen


SOURCE = 'https://opendata.mkrf.ru/opendata/7705851331-heritage_safekeeping_licenses/'
VERSION = re.compile(r'data-([1-9]\d*)-structure-([1-9]\d*)')
CARD = re.compile(re.escape(SOURCE) + r'(?:\$|\d+)/\d+/?')
PAGE_SIZE = 50
SHORT_WORK_TITLES = {
    'newWork1': 'Проектирование и технадзор по реставрации, консервации, воссозданию и приспособлению ОКН',
    'newWork2': 'Проектирование и технадзор по ремонту и приспособлению ОКН и их инженерных систем',
    'newWork3': 'Реставрация фундаментов, кладок, ограждающих конструкций и распорных систем',
    'newWork4': 'Реставрация металлических конструкций и деталей',
    'newWork5': 'Реставрация деревянных конструкций и деталей',
    'newWork6': 'Реставрация декоративных покрасок, штукатурки и лепного декора',
    'newWork7': 'Реставрация конструкций и деталей из естественного и искусственного камня',
    'newWork8': 'Реставрация скульптуры и декоративно-прикладного искусства',
    'newWork9': 'Реставрация монументальной и станковой живописи',
    'newWork10': 'Реставрация исторического ландшафта и садово-паркового искусства',
    'newWork11': 'Ремонт и приспособление ОКН без затрагивания исторически ценных элементов',
}
EVENTS = (
    ('changeOrder', 'Переоформление', ('changeOrderNumber',), ('changeOrderDate',)),
    ('pccOrder', 'Подтверждение соответствия', ('PCCNumberOrder',), ('PCCDataOrder',)),
    ('stoppingInfo', 'Приостановление', ('decisionRequisites',), ('decisionDate', 'terminationDate')),
    ('inspectionsInfo', 'Проверка', ('actRequisites', 'statement'), ('startDate', 'endDate')),
    ('penaltyInfo', 'Административное наказание', ('requisites',), ('date',)),
)


class RegistryError(ValueError):
    pass


class Passport(HTMLParser):
    def __init__(self):
        super().__init__()
        self.versions = set()
        self.as_of = ''
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        attrs = dict(attrs)
        name = attrs.get('data-name', '')
        if VERSION.fullmatch(name) and 'jsons' in attrs.get('data-formats', '').split(','):
            self.versions.add(name)

    def handle_data(self, data):
        if self.row is not None:
            self.row.append(data)

    def handle_endtag(self, tag):
        if tag != 'tr' or self.row is None:
            return
        text = ' '.join(self.row)
        self.row = None
        if 'Дата актуальности набора данных' in text and (match := re.search(r'\b\d{2}\.\d{2}\.\d{4}\b', text)):
            self.as_of = datetime.strptime(match[0], '%d.%m.%Y').date().isoformat()


def fetch(url, timeout=45):
    response = urlopen(Request(url, headers={'User-Agent': 'OKNPartnersRegistry/2.0'}), timeout=timeout)
    if not response.url.startswith(SOURCE) or response.status != 200:
        response.close()
        raise RegistryError('Минкультуры не вернуло ожидаемую выгрузку.')
    return response


def text(value):
    return str(value).strip() if value is not None else ''


def normalized(value):
    return ' '.join(text(value).casefold().replace('ё', 'е').split())


def date_value(value):
    value = text(value)
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def company_name(general):
    return (text(general.get('shortName')) or text(general.get('fullName'))
            or ' '.join(filter(None, (text(general.get(key)) for key in ('surname', 'name', 'patronymic')))))


def company_key(general):
    return text(general.get('inn')) or text(general.get('ogrn')) or f"record:{general['id']}"


def status_of(general):
    return text((general.get('lcStatus') or {}).get('name')) or text(general.get('status'))


def address_of(general):
    return text((general.get('address') or {}).get('address'))


def work_codes(general):
    return [code for code, included in (general.get('newWorks') or {}).items() if included is True]


def work_titles(general, catalog, *, short=False):
    titles = []
    for code in work_codes(general):
        title = catalog.get(code)
        if not title:
            title = f'Наименование в схеме отсутствует ({code})'
        elif short:
            title = SHORT_WORK_TITLES.get(code, title)
        titles.append(title)
    return titles


def card_url(general):
    published = text(general.get('qrCodeData'))
    return published if CARD.fullmatch(published) else f"{SOURCE}$/{general['id']}"


@dataclass(frozen=True)
class Snapshot:
    version: str
    as_of: str
    works: dict
    records: list

    @property
    def download(self):
        return f'{SOURCE}{self.version}.jsons'

    def metadata(self):
        return {
            'version': int(VERSION.fullmatch(self.version)[1]),
            'as_of': self.as_of, 'source': SOURCE, 'records': len(self.records),
            'companies': len({company_key(general) for general, _ in self.records}),
            'statuses': sorted({status_of(general) for general, _ in self.records} - {''}),
            'works': self.works,
        }


def source_snapshot(previous, timeout=45):
    passport = Passport()
    with fetch(SOURCE, timeout) as response:
        passport.feed(response.read(2_000_000).decode('utf-8-sig'))
    if not passport.versions or not passport.as_of:
        raise RegistryError('На странице Минкультуры не найдены версия или дата официальной выгрузки.')
    version = max(passport.versions, key=lambda x: tuple(map(int, VERSION.fullmatch(x).groups())))
    if previous and (previous.version, previous.as_of) == (version, passport.as_of):
        return previous
    schema_number = VERSION.fullmatch(version)[2]
    with fetch(f'{SOURCE}structure-{schema_number}.json', timeout) as response:
        schema = json.load(response)
    props = schema['properties']['general']['properties']
    if props.get('licenseDate', {}).get('title') != 'Дата регистрации лицензии':
        raise RegistryError('Минкультуры изменило описание даты регистрации лицензии.')
    works = {code: text(field['title']).removeprefix('ОЛД_')
             for code, field in props['newWorks']['properties'].items()}
    records = []
    seen = set()
    received = 0
    with fetch(f'{SOURCE}{version}.jsons', timeout) as response:
        expected = response.headers.get('Content-Length')
        for line in response:
            received += len(line)
            if not line.strip():
                continue
            row = json.loads(line.decode('utf-8-sig'))['data']
            general = row['general']
            record_id = general['id']
            if not str(record_id).isdigit() or record_id in seen:
                raise RegistryError('В официальной выгрузке обнаружен повторяющийся или пустой ID записи.')
            seen.add(record_id)
            records.append((general, row.get('info') or {}))
        if expected and received != int(expected):
            raise RegistryError('Файл Минкультуры загрузился не полностью.')
    if not records:
        raise RegistryError('Официальная выгрузка не содержит записей.')
    records.sort(key=lambda row: (date_value(row[0].get('licenseDate')) or date.min, int(row[0]['id'])), reverse=True)
    return Snapshot(version, passport.as_of, works, records)


class Registry:
    def __init__(self, path: Path):
        self.path = path
        self.lock = Lock()
        self.snapshot = None
        try:
            with gzip.open(path, 'rt', encoding='utf-8') as file:
                self.snapshot = Snapshot(**json.load(file))
        except (OSError, EOFError, ValueError, TypeError):
            pass

    def refresh(self, timeout=45):
        with self.lock:
            try:
                updated = source_snapshot(self.snapshot, timeout)
                if updated is self.snapshot:
                    return updated
                with NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
                    staged = Path(file.name)
                try:
                    with gzip.open(staged, 'wt', encoding='utf-8') as file:
                        json.dump(vars(updated), file, ensure_ascii=False, separators=(',', ':'))
                    staged.replace(self.path)
                finally:
                    staged.unlink(missing_ok=True)
            except (URLError, OSError, EOFError, HTTPException) as error:
                raise RegistryError('Не удалось полностью загрузить или сохранить официальный реестр. Попробуйте обновить позже.') from error
            except (KeyError, TypeError, json.JSONDecodeError) as error:
                raise RegistryError('Формат выгрузки Минкультуры изменился. Реестр не был заменён.') from error
            self.snapshot = updated
            return updated


def select_records(snapshot, params):
    def param(key):
        return params.get(key, [''])[0]

    query = normalized(param('query')[:200])
    address = normalized(param('address')[:200])
    status = normalized(param('status'))
    work = param('work')
    date_from = date_value(param('from'))
    date_to = date_value(param('to'))
    if (param('from') and not date_from) or (param('to') and not date_to):
        raise RegistryError('Проверьте даты в фильтре.')
    if date_from and date_to and date_from > date_to:
        raise RegistryError('Начало периода должно быть раньше окончания.')
    due_from = date_value(param('due_from'))
    due_to = date_value(param('due_to'))
    if param('due_from') or param('due_to'):
        if not due_from or not due_to or due_from > due_to:
            raise RegistryError('Проверьте период подтверждения лицензии.')

    rows = []
    for general, info in snapshot.records:
        if query and query not in normalized(company_name(general)) and not any(
            query in normalized(general.get(key)) for key in ('fullName', 'inn', 'ogrn', 'licenseNumber', 'erulNumber')
        ):
            continue
        if address and address not in normalized(address_of(general)):
            continue
        if status and status != normalized(status_of(general)):
            continue
        if due_from:
            deadline = date_value(general.get('pccDate'))
            if normalized(status_of(general)) != 'действующая' or not deadline or not due_from <= deadline <= due_to:
                continue
        if work and work not in work_codes(general):
            continue
        if date_from or date_to:
            issued = date_value(general.get('licenseDate'))
            if not issued or (date_from and issued < date_from) or (date_to and issued > date_to):
                continue
        rows.append((general, info))
    if due_from:
        rows.sort(key=lambda row: date_value(row[0]['pccDate']))
    return rows


def preview(general, catalog):
    issued = date_value(general.get('licenseDate'))
    return {
        'id': text(general['id']), 'name': company_name(general), 'inn': text(general.get('inn')),
        'address': address_of(general), 'ogrn': text(general.get('ogrn')),
        'number': text(general.get('licenseNumber')), 'erul': text(general.get('erulNumber')),
        'date': issued.isoformat() if issued else '', 'status': status_of(general), 'url': card_url(general),
        'pcc_date': text(general.get('pccDate')),
        'work_titles': work_titles(general, catalog),
        'work_short_titles': work_titles(general, catalog, short=True),
    }


def registry_events(general):
    for field, event, details, dates in EVENTS:
        for entry in general.get(field) or []:
            yield {
                'event': event,
                'reference': text(entry.get(details[0])),
                'date': text(entry.get(dates[0])),
                'end': text(entry.get(dates[1])) if len(dates) > 1 else '',
                'basis': text(entry.get(details[1])) if len(details) > 1 else '',
            }


def group_licenses(records):
    groups = {}
    for general, _ in records:
        groups.setdefault(company_key(general), []).append(general)
    return groups


def registry_page(snapshot, params, version):
    records = select_records(snapshot, params)
    companies = len({company_key(general) for general, _ in records})
    page = max(1, int(params.get('page', ['1'])[0]))
    start = (page - 1) * PAGE_SIZE
    return {
        'rows': [preview(general, snapshot.works) for general, _ in records[start:start + PAGE_SIZE]],
        'total': len(records), 'companies': companies,
        'page': page, 'page_size': PAGE_SIZE, 'version': version,
    }


def license_detail(snapshot, record_id):
    for general, info in snapshot.records:
        if text(general['id']) != record_id:
            continue
        get = general.get
        return dict(
            preview(general, snapshot.works),
            full_name=text(get('fullName')), ogrn=text(get('ogrn')),
            licensing_organization=text(get('licensingOrganization')),
            order_number=text(get('orderNumber')), order_date=text(get('orderDate')),
            termination_date=text(get('terminationDate')), termination_statement=text(get('terminationStatement')),
            duplicate_number=text(get('dublicatNumber')),
            duplicate_date=text(get('dublicatDate')), status_comment=text((get('lcStatus') or {}).get('comment')),
            notes=text(get('anotherInfo')), updated=text(info.get('updateDate')),
            events=list(registry_events(general)),
        )
    return None
