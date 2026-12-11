"""Write the selected registry records and their related public details to Excel."""

import re
from datetime import date
from textwrap import wrap as split_lines
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties

from registry import (
    SOURCE, RegistryError, address_of, card_url, company_name, date_value, group_licenses, registry_events,
    status_of, text, work_codes, work_titles,
)


HEADER_FILL = PatternFill('solid', fgColor='DCEBE8')
HEADER_FONT = Font(name='Helvetica Neue', size=10, color='164D4C', bold=True)
BODY_FONT = Font(name='Helvetica Neue', size=10, color='203937')
LINK_FONT = Font(name='Helvetica Neue', size=10, color='145C76', underline='single')
TITLE_FONT = Font(name='Helvetica Neue', size=14, color='164D4C', bold=True)
MIDDLE = Alignment(vertical='center')
WRAP = Alignment(vertical='top', wrap_text=True)
DATE_FORMAT = 'dd.mm.yyyy'
CONTACTS_LIMIT = 256 * 1024


def export_contacts(data):
    if not isinstance(data, dict):
        raise RegistryError('Проверьте данные рабочих телефонов.')
    contacts = {}
    for inn, entry in data.items():
        if not re.fullmatch(r'[0-9]{10}(?:[0-9]{2})?', inn) or not isinstance(entry, dict):
            raise RegistryError('Проверьте ИНН компании и данные рабочего телефона.')
        phone = text(entry.get('phone'))
        source = text(entry.get('source'))
        if (not re.fullmatch(r'[+0-9 ()-]{7,40}', phone)
                or not 7 <= sum(character.isdigit() for character in phone) <= 15):
            raise RegistryError(f'Проверьте рабочий телефон компании с ИНН {inn}.')
        try:
            url = urlsplit(source)
            valid_source = url.scheme in ('https', 'http') and url.hostname and not url.username and not url.password
        except ValueError:
            valid_source = False
        if not valid_source or len(source) > 1024 or any(character.isspace() for character in source):
            raise RegistryError(f'Проверьте ссылку на источник телефона компании с ИНН {inn}.')
        contacts[inn] = (phone, source)
    return contacts


def workbook_filename(snapshot, params):
    beginning = date_value(params.get('from', [''])[0])
    ending = date_value(params.get('to', [''])[0])
    due_from = date_value(params.get('due_from', [''])[0])
    due_to = date_value(params.get('due_to', [''])[0])
    if due_from and due_to:
        return f'minkult-confirmation-{due_from}_to_{due_to}.xlsx'
    period = f'{beginning or "start"}_to_{ending or "end"}' if beginning or ending else snapshot.as_of
    return f'minkult-licenses-{period}.xlsx'

def markup_cell(sheet, value, *, font=BODY_FONT, wrap=False):
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub('', value)[:32767]
    cell = WriteOnlyCell(sheet, value)
    if isinstance(value, str):
        cell.data_type = 's'
    if isinstance(value, date):
        cell.number_format = DATE_FORMAT
    if isinstance(value, str) and value.startswith(SOURCE):
        cell.hyperlink = value
        font = LINK_FONT
    cell.font = font
    cell.alignment = WRAP if wrap else MIDDLE
    return cell


def table(book, name, columns, *, hidden_columns=()):
    sheet = book.create_sheet(name)
    sheet.freeze_panes = 'C5'
    sheet.sheet_view.showGridLines = False
    sheet.column_dimensions['A'].width = 2.8
    sheet.sheet_format.defaultRowHeight = 15
    sheet.row_dimensions[2].height = 23
    sheet.row_dimensions[4].height = 34
    for column, (_, width) in enumerate(columns, 2):
        sheet.column_dimensions[get_column_letter(column)].width = width
    for column in hidden_columns:
        sheet.column_dimensions[column].hidden = True
    sheet.append([])
    sheet.append([None, markup_cell(sheet, name, font=TITLE_FONT)])
    sheet.append([None, markup_cell(sheet, SOURCE)])
    header = [None]
    for title, _ in columns:
        cell = markup_cell(sheet, title, font=HEADER_FONT, wrap=True)
        cell.fill = HEADER_FILL
        header.append(cell)
    sheet.append(header)
    return sheet


def append(sheet, values, row, wrap_columns):
    line_count = max(
        (sum(max(1, len(split_lines(line, width=width))) for line in values[index].splitlines())
         for index, width in wrap_columns.items() if isinstance(values[index], str)),
        default=1,
    )
    if line_count > 1:
        sheet.row_dimensions[row].height = min(390, 15 * line_count)
    sheet.append([None, *(markup_cell(sheet, value, wrap=(index in wrap_columns)) if value not in (None, '') else None
                          for index, value in enumerate(values))])


def finish(sheet, columns, rows):
    sheet.auto_filter.ref = f'B4:{get_column_letter(columns + 1)}{4 + rows}'


def detail(general, info, catalog, contact):
    get = general.get
    status = get('lcStatus') or {}
    return [
        company_name(general), text(get('inn')), text(get('ogrn')), text(get('licenseNumber')),
        date_value(get('licenseDate')), status_of(general), text(get('erulNumber')), address_of(general),
        '\n'.join(work_titles(general, catalog, short=True)), card_url(general), *contact,
        text(get('fullName')), text(get('shortName')),
        text(get('postalCode')), text(get('licensingOrganization')), text(get('orderNumber')),
        date_value(get('orderDate')), text(get('terminationStatement')), date_value(get('terminationDate')),
        date_value(get('pccDate')), text(get('dublicatNumber')), date_value(get('dublicatDate')),
        text(get('blancSeries')), text(status.get('comment')), text(get('status')), text(get('anotherInfo')),
        text((get('orderPosition') or {}).get('name')), text((get('orderSignature') or {}).get('name')),
        text(get('fnsSMEV3')), text(get('id')), text(get('licenseId')),
        date_value(info.get('createDate')), date_value(info.get('updateDate')),
        text(get('surname')), text(get('name')), text(get('patronymic')),
    ]


def export_workbook(snapshot, records, destination, contacts=None):
    contacts = contacts or {}
    workbook = Workbook(write_only=True)
    workbook.calculation = CalcProperties(calcMode='autoNoTable', iterate=True, iterateCount=100, iterateDelta=0.001)
    license_columns = (
        ('Лицензиат', 43), ('ИНН', 16), ('ОГРН / ОГРНИП', 20), ('Номер лицензии Минкультуры', 23),
        ('Дата получения лицензии Минкульт', 23), ('Статус лицензии', 20), ('Номер лицензии ЕРУЛ', 29),
        ('Адрес лицензиата', 68), ('Виды работ по лицензии', 76), ('Карточка Минкультуры', 42),
        ('Рабочий телефон', 23), ('Источник телефона', 42),
        ('Полное наименование', 62), ('Сокращённое наименование', 43), ('Почтовый индекс', 16),
        ('Лицензирующий орган', 43), ('Номер приказа', 17), ('Дата приказа', 16),
        ('Основание прекращения', 60), ('Дата прекращения', 18), ('Срок подтверждения соответствия', 24),
        ('Номер дубликата', 17), ('Дата выдачи дубликата', 20), ('Серия бланка', 17),
        ('Комментарий к статусу', 40), ('Статус в прежнем поле', 25), ('Иные сведения', 58),
        ('Должность подписавшего приказ', 36), ('Подписавший приказ', 29), ('Сведения ФНС СМЭВ3', 40),
        ('ID записи реестра', 19), ('ID лицензии', 16), ('Дата создания записи', 20),
        ('Дата изменения записи', 20), ('Фамилия', 20), ('Имя', 19), ('Отчество', 22),
        ('Дата актуальности реестра', 22),
    )
    company_columns = (
        ('Лицензиат', 45), ('ИНН', 16), ('ОГРН / ОГРНИП', 20), ('Адрес по последней лицензии в выборке', 65),
        ('Рабочий телефон', 23), ('Источник телефона', 42),
        ('Лицензий в выборке', 17), ('Действующих в выборке', 18), ('Ранняя дата в выборке', 20),
        ('Последняя дата в выборке', 20), ('Последняя лицензия', 25), ('Карточка последней лицензии', 42),
        ('Виды работ по лицензиям в выборке', 76),
    )
    work_columns = (
        ('Лицензиат', 40), ('ИНН', 16), ('Номер лицензии Минкультуры', 23), ('ID записи реестра', 18),
        ('Вид работ по схеме Минкультуры', 105), ('Перечень', 18), ('Код вида работ', 17),
    )
    event_columns = (
        ('Лицензиат', 40), ('ИНН', 16), ('Номер лицензии Минкультуры', 23), ('ID записи реестра', 18),
        ('Событие', 31), ('Приказ / реквизиты', 50), ('Дата приказа / начала', 22),
        ('Дата окончания / приостановки', 23), ('Основание проверки', 55),
    )
    licenses = table(workbook, 'Лицензии', license_columns)
    companies = table(workbook, 'Лицензиаты', company_columns)
    works = table(workbook, 'Виды работ', work_columns, hidden_columns=('H',))
    events = table(workbook, 'Приказы и проверки', event_columns)
    as_of = date_value(snapshot.as_of)
    groups = group_licenses(records)
    work_count = event_count = 0
    for row, (general, info) in enumerate(records, 5):
        contact = contacts.get(text(general.get('inn')), ('', ''))
        append(licenses, [*detail(general, info, snapshot.works, contact), as_of], row,
               {0:39, 7:62, 8:68, 12:56, 13:39, 18:53, 26:50})
        identity = (company_name(general), text(general.get('inn')), text(general.get('licenseNumber')), text(general.get('id')))
        for code in work_codes(general):
            description = snapshot.works.get(code) or f'Наименование в схеме отсутствует ({code})'
            append(works, [*identity, description, 'Текущий' if code.startswith('new') else 'Прежний', code],
                   work_count + 5, {0:36, 4:96})
            work_count += 1
        for event in registry_events(general):
            append(events, [*identity, event['event'], event['reference'], date_value(event['date']) or event['date'],
                            date_value(event['end']) or event['end'], event['basis']],
                   event_count + 5, {0:36, 5:45, 8:49})
            event_count += 1
    for row, group in enumerate(groups.values(), 5):
        latest = max(group, key=lambda record: (date_value(record.get('licenseDate')) or date.min, int(record['id'])))
        dates = [issued for row in group if (issued := date_value(row.get('licenseDate')))]
        titles = dict.fromkeys(title for license in group for title in work_titles(license, snapshot.works, short=True))
        append(companies, [
            company_name(latest), text(latest.get('inn')), text(latest.get('ogrn')), address_of(latest),
            *contacts.get(text(latest.get('inn')), ('', '')),
            len(group), sum(status_of(row).casefold() == 'действующая' for row in group), min(dates, default=None),
            max(dates, default=None), text(latest.get('licenseNumber')), card_url(latest),
            '\n'.join(titles),
        ], row, {0:41, 3:60, 12:68})
    for sheet, columns, count in (
        (licenses, license_columns, len(records)), (companies, company_columns, len(groups)),
        (works, work_columns, work_count), (events, event_columns, event_count),
    ):
        finish(sheet, len(columns), count)
    workbook.save(destination)
