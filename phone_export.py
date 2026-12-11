"""Build a standalone business telephone list from a registry selection, XLSX or CSV."""
import argparse
import csv
import os
import re
import sys
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from phones import COMPANIUM, RADAR, city_of, lookup, normal_phone
from company_sites import find_site
from polite_http import domain, https_url
from time import monotonic
from registry import Registry, RegistryError, company_name, select_records, text
from registry_workbook import FIRST_ROW, SITE_COLUMNS, Table

SNAPSHOT = Path(__file__).parent / 'snapshot/minkult-registry.json.gz'
SHEET = 'Телефоны компаний'
COLUMNS = (
    ('Лицензиат', 39, 'name'), ('Рабочий телефон', 23, 'phone'), ('ИНН', 17, ''),
    ('ОГРН / ОГРНИП', 20, ''), ('Источник телефона', 19, 'source'),
    ('Результат поиска', 32, ''), ('Дата проверки', 18, ''),
    *SITE_COLUMNS,
)
ALIASES = {
    'inn': ('инн', 'inn', 'инн лицензиата', 'инн организации'),
    'ogrn': ('огрн', 'огрн / огрнип', 'огрн/огрнип', 'огрнип', 'ogrn', 'ogrnip'),
    'name': ('компания', 'лицензиат', 'наименование', 'название', 'организация', 'company_name', 'name'),
}
MESSAGES = {'found': 'Найден', 'missing': 'Открытый номер не найден',
            'unavailable': 'Источник недоступен', 'invalid': 'Проверьте реквизиты',
            'pending': 'Ещё не проверено', 'conflict': 'Реквизиты расходятся'}


def parse_rows(rows):
    fields = {}
    for number, row in enumerate(rows, 1):
        if not fields:
            labels = [text(value).casefold() for value in row]
            fields = {key: labels.index(label) for key, names in ALIASES.items()
                      for label in names if label in labels}
            if 'inn' in fields or 'ogrn' in fields:
                continue
            fields = {}
            if number >= 30:
                break
        elif any(text(v) for v in row):
            data = {key: text(row[i]) for key, i in fields.items() if i < len(row)}
            yield data.get('name', ''), data.get('inn', ''), data.get('ogrn', '')
    if not fields:
        raise ValueError('Не найдены столбцы ИНН или ОГРН в первых 30 строках.')


def read_input(path):
    if path.suffix.lower() == '.csv':
        raw = path.read_bytes()
        try:
            content = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = raw.decode('cp1251')
        first = content.splitlines()[0] if content else ''
        sep = max((';', ',', '\t'), key=first.count)
        yield from parse_rows(csv.reader(content.splitlines(), delimiter=sep))
    elif path.suffix.lower() == '.xlsx':
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
        try:
            sheet = book['Лицензии'] if 'Лицензии' in book.sheetnames else book.worksheets[0]
            yield from parse_rows(sheet.values)
        finally:
            book.close()
    else:
        raise ValueError('Нужен файл .xlsx или .csv.')


def registry_row(general):
    return company_name(general), text(general.get('inn')), text(general.get('ogrn'))


def companies(rows, snapshot):
    # Fill an omitted identifier only when the registry has one unambiguous counterpart.
    by_inn, by_ogrn, cities = {}, {}, {}
    for general, _ in snapshot.records:
        name, inn, ogrn = registry_row(general)
        if inn and ogrn:
            cities[inn, ogrn] = city_of(general)
            by_inn.setdefault(inn, {})[ogrn] = name
            by_ogrn.setdefault(ogrn, {})[inn] = name
    seen = set()
    for name, inn, ogrn in rows:
        status = 'pending'
        if not inn and not ogrn:
            status = 'invalid'
        if inn and not re.fullmatch('[0-9]{10}(?:[0-9]{2})?', inn):
            status = 'invalid'
        if ogrn and not re.fullmatch('[0-9]{13}(?:[0-9]{2})?', ogrn):
            status = 'invalid'
        if status == 'pending':
            if not ogrn and len(by_inn.get(inn, {})) == 1:
                ogrn = next(iter(by_inn[inn]))
            if not inn and len(by_ogrn.get(ogrn, {})) == 1:
                inn = next(iter(by_ogrn[ogrn]))
            if inn and ogrn and (len(ogrn) != len(inn) + 3 or
                                 (inn in by_inn and ogrn not in by_inn[inn]) or
                                 (ogrn in by_ogrn and inn not in by_ogrn[ogrn])):
                status = 'conflict'
            name = name or by_inn.get(inn, {}).get(ogrn, '')
        if status == 'pending' and (inn, ogrn) in seen:
            continue
        seen.add((inn, ogrn))
        yield {'name': name, 'inn': inn, 'ogrn': ogrn, 'status': status, 'city': cities.get((inn, ogrn), '')}


def saved_numbers(path, *, allow_web=False):
    """Keep resume strict. A web book may only be opened by the explicit import command."""
    if not path.exists():
        return {}
    book = load_workbook(path, data_only=True, keep_links=False)
    try:
        sheet = book['Лицензиаты'] if allow_web and 'Лицензиаты' in book.sheetnames else book.active
        headers = [c.value for c in sheet[FIRST_ROW - 1][1:]]
        expected = [c[0] for c in COLUMNS]
        web = allow_web and sheet.title == 'Лицензиаты' and set(expected[:5]) <= set(headers)
        if not web and (book.sheetnames != [SHEET] or headers not in (expected, expected[:-len(SITE_COLUMNS)])):
            raise ValueError('Укажите новое имя результата. Этот файл создан другой программой.')
        result = {}
        for row in sheet.iter_rows(min_row=FIRST_ROW, min_col=2):
            fields = dict(zip(headers, row))
            _, phone, inn, ogrn, source, _, checked, website, email, evidence, email_source = (
                fields.get(key) for key in expected)
            key = text(inn.value), text(ogrn.value)
            url = source.hyperlink.target if source.hyperlink else ''
            number = normal_phone(text(phone.value))
            site, proof, mail_url = (https_url(c.hyperlink.target or '') if c and c.hyperlink else ''
                                     for c in (website, evidence, email_source))
            confirmed = site and proof and domain(proof) == domain(site) == domain(https_url(url or ''))
            if number and url and (confirmed or url == COMPANIUM.base + '/id/' + key[1] or url.startswith(RADAR.base + '/')):
                result[key] = dict(phone=number, source=url, checked=checked.value if checked else None, status='found')
                if confirmed:
                    result[key].update(website=site, evidence=proof)
                    if email and mail_url and domain(mail_url) == domain(site):
                        result[key].update(email=text(email.value), email_source=mail_url)
        return result
    finally:
        book.close()


def save(path, rows):
    book = Workbook(write_only=True)
    found = sum(bool(row.get('phone')) for row in rows)
    extra = 2 if any(r.get('website') for r in rows) else 0
    table = Table(book, SHEET, COLUMNS, 7 + extra, None, subtitle=f'С телефоном {found} из {len(rows)}')
    for row in rows:
        table.append([row['name'], row.get('phone'), row['inn'], row['ogrn'], row.get('source'),
                      MESSAGES[row['status']], row.get('checked'), row.get('website'), row.get('email'),
                      row.get('evidence'), row.get('email_source')])
    table.finish()
    with NamedTemporaryFile(dir=path.parent, suffix='.xlsx', delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        book.save(staged)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def run(rows, path):
    if not rows:
        raise ValueError('В выборке нет компаний.')
    known = saved_numbers(path)
    resolve = lookup
    if os.environ.get('PARSEAPP_USE_DB') == '1':
        from phone_store import resolve
    pairs = {(r['inn'], r['ogrn']) for r in rows}
    if known.keys() - pairs:
        raise ValueError('Файл содержит номера для другой выборки. Задайте другое имя через --output.')
    for row in rows:
        if row['status'] == 'pending':
            row.update(known.get((row['inn'], row['ogrn']), {}))
    print(f'Компаний {len(rows)}. Номеров из предыдущей выгрузки {len(known)}.', flush=True)
    try:
        for index, row in enumerate(rows, 1):
            if row['status'] != 'pending':
                continue
            data = resolve((row['inn'], row['ogrn']), row['name'], row.get('city', ''))
            row.update(data)
            row['checked'] = date.fromisoformat(data['checked']) if data.get('checked') else date.today()
            if row.get('phone'):
                row['status'] = 'found'
            print(f"{index}/{len(rows)}  {row['inn'] or row['ogrn']}  {MESSAGES[row['status']]}",
                  data.get('reason', ''), flush=True)
            if data.get('paused'):
                print('Все источники на паузе. Продолжите позже с тем же файлом.', flush=True)
                break
            if index % 10 == 0:
                save(path, rows)
    finally:
        save(path, rows)
    total = sum(bool(row.get('phone')) for row in rows)
    failed = sum(row['status'] == 'unavailable' for row in rows)
    print(f'Готово. Номеров {total}, недоступно {failed}. Файл {path}')
    return 2 if failed and not total else 0


def probe():
    found = False
    for directory in (RADAR, COMPANIUM):
        hit, status = directory.lookup('4632254590', '1194632005743')
        print(directory.base, status, (hit or {}).get('phone', ''), flush=True)
        found |= status == 'found'
    return 0 if found else 2


def main():
    parser = argparse.ArgumentParser(description='Поиск опубликованных рабочих телефонов по реквизитам.')
    parser.add_argument('--probe', action='store_true', help='Проверить источники с текущего IP')
    parser.add_argument('--probe-site', action='store_true', help='Проверить поиск сайта и сверку ИНН')
    parser.add_argument('--input', type=Path, help='Список компаний в XLSX или CSV')
    parser.add_argument('--output', type=Path, default=Path('phones.xlsx'))
    parser.add_argument('--due-from', help='Дата подтверждения от, ГГГГ-ММ-ДД')
    parser.add_argument('--due-to', help='Дата подтверждения до, ГГГГ-ММ-ДД')
    parser.add_argument('--all', action='store_true', help='Все записи снимка реестра')
    parser.add_argument('--limit', type=int, help='Ограничить число компаний')
    args = parser.parse_args()
    if args.probe:
        return probe()
    if args.probe_site:
        result = find_site(('7810202583', '1027804872479'), 'АО «Ленгипротранс»', 'Санкт-Петербург',
                           [], normal_phone, monotonic() + 100)
        print(result)
        return 0 if result.get('phone') else 2
    if sum((bool(args.input), bool(args.due_from or args.due_to), args.all)) != 1:
        parser.error('Выберите --input, период --due-from и --due-to или --all.')
    if args.limit is not None and args.limit < 1:
        parser.error('Укажите положительный лимит.')
    if args.output.suffix.lower() != '.xlsx' or (args.input and args.input.resolve() == args.output.resolve()):
        parser.error('Для результата укажите отдельный файл .xlsx.')
    snapshot = Registry(SNAPSHOT).snapshot
    if not snapshot:
        raise ValueError('Отсутствует снимок реестра.')
    if args.input:
        source = read_input(args.input)
    else:
        selection = select_records(snapshot, {'due_from': [args.due_from or ''], 'due_to': [args.due_to or '']})
        source = (registry_row(g) for g, _ in selection)
        print(f'Снимок реестра от {snapshot.as_of}.')
    rows = list(companies(source, snapshot))[:args.limit]
    args.output.parent.mkdir(exist_ok=True, parents=True)
    return run(rows, args.output)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, BadZipFile, InvalidFileException, RegistryError) as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit('Остановлено. Для продолжения повторите команду.')
