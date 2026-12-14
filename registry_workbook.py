"""Write the selected registry records and their related public details to Excel."""

import re
from datetime import date
from functools import lru_cache
from urllib.parse import urlsplit

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.utils import get_column_letter
from openpyxl.workbook.properties import CalcProperties
from company_sites import EMAIL
from phones import normal_phone
from polite_http import domain, https_url
from tender_evidence import evidence_by_inn

from registry import (
    SOURCE, RegistryError, address_of, card_url, company_name, date_value, group_licenses, registry_events,
    status_of, text, work_codes, work_titles,
)


def font(color, *, bold=False, size=10, link=False):
    return Font(name='Helvetica Neue', size=size, bold=bold, color=color, underline='single' if link else None)


TITLE = font('19374B', bold=True, size=14)
HEADER = font('FFFFFF', bold=True)
TEXT = font('293E50')
STRONG = font('19374B', bold=True)
LINK = font('086C82', link=True)
DEADLINE = font('884509', bold=True)
STATUS = {'действующая': font('12654F'), 'прекращена': font('933B3B'), 'приостановлена': font('88500F')}
HEADER_FILL = PatternFill('solid', fgColor='233F56')
DUE_HEADER = PatternFill('solid', fgColor='905415')
BANDS = (PatternFill('solid', fgColor='FFFFFF'), PatternFill('solid', fgColor='EFF5F8'))
DUE_BANDS = (PatternFill('solid', fgColor='FFF5DE'), PatternFill('solid', fgColor='FCEBCB'))
RULE = Border(bottom=Side(style='thin', color='B8CFDA'))
DIVIDER = Border(right=Side(style='thin', color='FFFFFF'))
LEFT = Alignment(horizontal='left', vertical='center', wrap_text=True)
RIGHT = Alignment(horizontal='right', vertical='center', indent=1)
CENTER = Alignment(horizontal='center', vertical='center', wrap_text=True)
DATE_FORMAT = 'dd.mm.yyyy'
FIRST_ROW = 6
CONTACTS_LIMIT = 3 * 1024 * 1024


def export_contacts(data):
    if not isinstance(data, dict):
        raise RegistryError('Проверьте данные рабочих телефонов.')
    contacts = {}
    for inn, entry in data.items():
        if not re.fullmatch(r'[0-9]{10}(?:[0-9]{2})?', inn) or not isinstance(entry, dict):
            raise RegistryError('Проверьте ИНН компании и данные рабочего телефона.')
        phone = normal_phone(text(entry.get('phone')))
        source = text(entry.get('source'))
        try:
            url = urlsplit(source)
            valid_source = url.scheme in ('https', 'http') and url.hostname and not url.username and not url.password
        except ValueError:
            valid_source = False
        if phone and (not valid_source or len(source) > 1024 or any(character.isspace() for character in source)):
            raise RegistryError(f'Проверьте ссылку на источник телефона компании с ИНН {inn}.')
        site = https_url(text(entry.get('website')))
        evidence = https_url(text(entry.get('evidence')))
        email = text(entry.get('email'))
        email_source = https_url(text(entry.get('email_source')))
        if not site or not evidence or domain(site) != domain(evidence):
            site = evidence = ''
        if not site or not EMAIL.fullmatch(email) or domain(site) != domain(email_source):
            email = email_source = ''
        if phone or site:
            contacts[inn] = (phone or '', source if phone else '', site, email, evidence, email_source)
    return contacts


SITE_COLUMNS = (('Сайт компании', 25, 'site'), ('Рабочая почта', 32, ''),
                ('Реквизиты на сайте', 20, 'source'), ('Источник почты', 18, 'source'))


def contact_fields(contacts, inn):
    fields = contacts.get(inn, ())
    return (*fields, *(('',) * (6 - len(fields))))


def workbook_filename(snapshot, params):
    beginning = date_value(params.get('from', [''])[0])
    ending = date_value(params.get('to', [''])[0])
    due_from = date_value(params.get('due_from', [''])[0])
    due_to = date_value(params.get('due_to', [''])[0])
    if due_from and due_to:
        return f'minkult-confirmation-{due_from}_to_{due_to}.xlsx'
    period = f'{beginning or "start"}_to_{ending or "end"}' if beginning or ending else snapshot.as_of
    return f'minkult-licenses-{period}.xlsx'


def cell_for(sheet, value, face=TEXT, align=LEFT):
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub('', value)[:32767]
    cell = WriteOnlyCell(sheet, value)
    if isinstance(value, str):
        cell.data_type = 's'
    if isinstance(value, date):
        cell.number_format = DATE_FORMAT
    cell.font = face
    cell.alignment = align
    return cell


@lru_cache(maxsize=8192)
def lines_needed(value, width, bold):
    # Approximate proportional glyph widths, including long unbroken words.
    limit = (width - 2) / (1.13 if bold else 1)
    count = 0
    for line in value.split('\n'):
        count += 1
        used = 0
        for word in line.split():
            size = sum(1.65 if char in 'ЖШЩЮМФЫД@W' else 1.32 if char.isupper()
                       else .55 if char in '.,:;!il|()' else 1.07 for char in word)
            if used and used + .6 + size > limit:
                count += 1
                used = 0
            used += size + (.6 if used else 0)
            while used > limit:
                count += 1
                used -= limit
    return count


class Table:
    """Keep summary columns on screen, with extra registry fields in one Excel outline."""

    def __init__(self, book, name, columns, visible, as_of, *, subtitle=None):
        self.sheet = sheet = book.create_sheet(name)
        self.columns = columns
        self.visible = visible
        self.count = 0
        sheet.freeze_panes = f'C{FIRST_ROW}'
        sheet.sheet_view.showGridLines = False
        sheet.sheet_properties.outlinePr.summaryRight = False
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.sheet_properties.tabColor = '16746F' if name == 'Лицензии' else '446882'
        sheet.page_setup.orientation = 'landscape'
        sheet.page_setup.paperSize = Worksheet.PAPERSIZE_A4
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.page_margins = PageMargins(left=.25, right=.25, top=.35, bottom=.4, header=.15, footer=.2)
        sheet.print_title_rows = f'1:{FIRST_ROW - 1}'
        sheet.oddFooter.right.text = '&P / &N'
        sheet.column_dimensions['A'].width = 2.83203125
        sheet.sheet_format.defaultRowHeight = 15
        for row, height in enumerate((7, 24, 19, 5, 33), 1):
            sheet.row_dimensions[row].height = height
        title = [None]
        header = [None]
        for i, (label, width, kind) in enumerate(columns):
            dimension = sheet.column_dimensions[get_column_letter(i + 2)]
            dimension.width = width
            if i >= visible:
                dimension.hidden = True
                dimension.outlineLevel = 1
            elif i == visible - 1 and visible < len(columns):
                dimension.collapsed = True
            top = cell_for(sheet, name if i == 0 else None, TITLE)
            top.border = RULE
            title.append(top)
            cell = cell_for(sheet, label, HEADER, CENTER if kind in ('works', 'card', 'source') else LEFT)
            cell.fill = DUE_HEADER if kind == 'due' else HEADER_FILL
            cell.border = DIVIDER
            header.append(cell)
        sheet.append([])
        sheet.append(title)
        if subtitle:
            source = cell_for(sheet, subtitle)
        else:
            source = cell_for(sheet, 'Реестр Минкультуры' + (as_of.strftime(' от %d.%m.%Y') if as_of else ''), LINK)
            source.hyperlink = SOURCE
        sheet.append([None, source])
        sheet.append([])
        sheet.append(header)

    def append(self, values, *, stripe=None, work_row=None):
        band = (self.count if stripe is None else stripe) % 2
        row = FIRST_ROW + self.count
        cells = [None]
        lines = 1
        for i, ((_, width, kind), value) in enumerate(zip(self.columns, values, strict=True)):
            visible = i < self.visible
            if not visible and value in (None, ''):
                cells.append(None)
                continue
            face = STRONG if kind == 'name' else TEXT
            align = RIGHT if isinstance(value, (date, int)) else LEFT
            target = None
            if kind == 'due' and value:
                face = DEADLINE
            elif kind == 'status':
                face = STATUS.get(value.casefold(), TEXT)
            elif kind == 'phone' and value:
                face = STRONG
            elif kind == 'site' and value:
                target, value = value, domain(value)
                face = LINK
            elif kind in ('card', 'source') and value:
                target = value
                value = 'Карточка' if kind == 'card' else 'Источник'
                face, align = LINK, CENTER
            elif kind == 'works' and value:
                target = Hyperlink(ref='A1', location=f"'Виды работ'!B{work_row}",
                                   tooltip='Перейти к перечню работ по этой лицензии')
                face, align = LINK, CENTER
            if visible and isinstance(value, str) and value:
                lines = max(lines, lines_needed(value, width, kind == 'name'))
            cell = cell_for(self.sheet, value, face, align)
            if target:
                cell.hyperlink = target
            cell.fill = DUE_BANDS[band] if kind == 'due' and value else BANDS[band]
            cells.append(cell)
        self.sheet.row_dimensions[row].height = min(405, 15 * lines + 6)
        self.sheet.append(cells)
        self.count += 1

    def finish(self):
        end = FIRST_ROW - 1 + self.count
        self.sheet.auto_filter.ref = f'B{FIRST_ROW - 1}:{get_column_letter(len(self.columns) + 1)}{end}'
        self.sheet.print_area = f'B2:{get_column_letter(self.visible + 1)}{end}'


def detail(general, info, catalog, contact, work_count):
    get = general.get
    status = get('lcStatus') or {}
    return [
        company_name(general), contact[0], date_value(get('pccDate')), text(get('inn')), text(get('licenseNumber')),
        date_value(get('licenseDate')), status_of(general), work_count, card_url(general), *contact[1:],
        text(get('ogrn')), text(get('erulNumber')), address_of(general),
        '\n'.join(work_titles(general, catalog, short=True)),
        text(get('fullName')), text(get('shortName')),
        text(get('postalCode')), text(get('licensingOrganization')), text(get('orderNumber')),
        date_value(get('orderDate')), text(get('terminationStatement')), date_value(get('terminationDate')),
        text(get('dublicatNumber')), date_value(get('dublicatDate')),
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
        ('Лицензиат', 38, 'name'), ('Рабочий телефон', 23, 'phone'), ('Срок подтверждения', 22, 'due'), ('ИНН', 17, ''),
        ('№ лицензии', 18, ''), ('Дата выдачи', 17, ''), ('Статус', 21, 'status'),
        ('Виды работ', 16, 'works'), ('Минкультуры', 18, 'card'),
        ('Источник телефона', 17, 'source'), *SITE_COLUMNS,
        ('ОГРН / ОГРНИП', 20, ''), ('Номер лицензии ЕРУЛ', 29, ''),
        ('Адрес лицензиата', 58, ''), ('Виды работ по лицензии', 76, ''),
        ('Полное наименование', 62, ''), ('Сокращённое наименование', 43, ''), ('Почтовый индекс', 16, ''),
        ('Лицензирующий орган', 43, ''), ('Номер приказа', 17, ''), ('Дата приказа', 16, ''),
        ('Основание прекращения', 60, ''), ('Дата прекращения', 18, ''),
        ('Номер дубликата', 17, ''), ('Дата выдачи дубликата', 20, ''), ('Серия бланка', 17, ''),
        ('Комментарий к статусу', 40, ''), ('Статус в прежнем поле', 25, ''), ('Иные сведения', 58, ''),
        ('Должность подписавшего приказ', 36, ''), ('Подписавший приказ', 29, ''), ('Сведения ФНС СМЭВ3', 40, ''),
        ('ID записи реестра', 19, ''), ('ID лицензии', 16, ''), ('Дата создания записи', 20, ''),
        ('Дата изменения записи', 20, ''), ('Фамилия', 20, ''), ('Имя', 19, ''), ('Отчество', 22, ''),
        ('Дата актуальности реестра', 22, ''),
    )
    company_columns = (
        ('Лицензиат', 38, 'name'), ('Рабочий телефон', 23, 'phone'), ('ИНН', 17, ''), ('Адрес по последней лицензии', 52, ''),
        ('Лицензий', 14, ''), ('Действует', 15, ''), ('Последняя лицензия', 18, ''),
        ('Минкультуры', 18, 'card'), ('Источник телефона', 17, 'source'), *SITE_COLUMNS,
        ('ОГРН / ОГРНИП', 20, ''), ('Ранняя дата в выборке', 20, ''),
        ('Последняя дата в выборке', 20, ''), ('Виды работ по лицензиям в выборке', 76, ''),
    )
    work_columns = (
        ('Лицензиат', 38, 'name'), ('№ лицензии', 18, ''), ('Вид работ по схеме Минкультуры', 76, ''),
        ('ИНН', 17, ''), ('Перечень', 16, ''), ('ID записи реестра', 18, ''), ('Код вида работ', 17, ''),
    )
    event_columns = (
        ('Лицензиат', 38, 'name'), ('Дата приказа / начала', 19, ''), ('Событие', 25, ''),
        ('Приказ / реквизиты', 23, ''), ('№ лицензии', 18, ''), ('ИНН', 17, ''),
        ('Окончание / приостановка', 21, ''), ('Основание проверки', 45, ''), ('ID записи реестра', 18, ''),
    )
    participation_columns = (
        ('Лицензиат', 38, 'name'), ('ИНН', 17, ''), ('Участие по протоколам', 29, ''),
        ('Найдено контрактов', 18, ''), ('Последний найденный контракт', 23, ''),
        ('Карточка контракта', 18, 'source'), ('Источник заявки', 17, 'source'),
        ('Охват поиска', 37, ''), ('Другие работы по ОКН', 22, 'source'),
    )
    procurement = evidence_by_inn(snapshot, records)
    as_of = date_value(snapshot.as_of)
    extra = 2 if any(len(c) > 2 and c[2] for c in contacts.values()) else 0
    licenses = Table(workbook, 'Лицензии', license_columns, 10 + extra, as_of)
    companies = Table(workbook, 'Лицензиаты', company_columns, 9 + extra, as_of)
    works = Table(workbook, 'Виды работ', work_columns, 5, as_of)
    events = Table(workbook, 'Приказы и проверки', event_columns, 8, as_of)
    participation = Table(workbook, 'Участие в тендерах', participation_columns, len(participation_columns), as_of,
                          subtitle='Контракты подтверждают работу поставщика. Участие в торгах проверяется по протоколам.')
    for index, (general, info) in enumerate(records):
        name = company_name(general)
        inn = text(general.get('inn'))
        number = text(general.get('licenseNumber'))
        record_id = text(general.get('id'))
        contact = contact_fields(contacts, inn)
        codes = work_codes(general)
        licenses.append([*detail(general, info, snapshot.works, contact, len(codes)), as_of],
                        work_row=FIRST_ROW + works.count)
        for code in codes:
            description = snapshot.works.get(code) or f'Наименование в схеме отсутствует ({code})'
            works.append([name, number, description, inn, 'Текущий' if code.startswith('new') else 'Прежний',
                          record_id, code], stripe=index)
        for event in registry_events(general):
            events.append([name, date_value(event['date']) or event['date'], event['event'], event['reference'],
                           number, inn, date_value(event['end']) or event['end'], event['basis'], record_id])
    for group in group_licenses(records).values():
        latest = max(group, key=lambda record: (date_value(record.get('licenseDate')) or date.min, int(record['id'])))
        dates = [issued for row in group if (issued := date_value(row.get('licenseDate')))]
        titles = dict.fromkeys(title for license in group for title in work_titles(license, snapshot.works, short=True))
        phone, *links = contact_fields(contacts, text(latest.get('inn')))
        companies.append([
            company_name(latest), phone, text(latest.get('inn')), address_of(latest),
            len(group), sum(status_of(row).casefold() == 'действующая' for row in group),
            text(latest.get('licenseNumber')), card_url(latest), *links,
            text(latest.get('ogrn')), min(dates, default=None), max(dates, default=None), '\n'.join(titles),
        ])
        inn = text(latest.get('inn'))
        evidence = procurement.get(inn, {})
        contracts = evidence.get('contracts', [])
        applications = evidence.get('applications', [])
        other_work = evidence.get('other_work', [])
        contract = contracts[0] if contracts else {}
        participation.append([
            company_name(latest), inn, f'Найдено заявок: {len(applications)}' if applications else 'Участие не установлено',
            len(contracts) if contracts else None, contract.get('number', ''), contract.get('source', ''),
            applications[0].get('source', '') if applications else '',
            evidence.get('coverage', 'Реквизиты неоднозначны или неполные'),
            other_work[0].get('source', '') if other_work else '',
        ])
    for table in (licenses, companies, works, events, participation):
        table.finish()
    workbook.save(destination)
