"""Published procurement evidence for the 388-license cohort."""
from collections import Counter

from openpyxl import Workbook

from phones import normal_phone
from registry import (address_of, card_url, company_name, date_value, select_records, status_of, text, work_titles)
from registry_workbook import Table
from tender_evidence import evidence_by_inn, pilot_data

DUE_FROM, DUE_TO = '2027-03-11', '2027-08-11'
MINISTRY = 'https://opendata.mkrf.ru/opendata/7705851331-heritage_safekeeping_licenses/'
EIS = 'https://zakupki.gov.ru/epz/contract/search/results.html'
CHECKED = 'Таблица получена'
MATCHED = 'ОКН в предмете закупки'
UNKNOWN = 'Участие и применение лицензии не установлены'
CANDIDATE = 'Связь контракта с ОКН требует проверки'
CONTRACT = 'Найден опубликованный контракт по ОКН'
SUPPLEMENT = 'Работы по ОКН подтверждены отдельным документом'
APPLICATION = 'Найдена опубликованная заявка'


def selection(snapshot):
    return select_records(snapshot, {'due_from': [DUE_FROM], 'due_to': [DUE_TO]})


def report(snapshot, records, contacts=None):
    data = pilot_data()
    contacts = contacts or {}
    procurement = evidence_by_inn(snapshot, records)
    safe_inns = procurement.keys()
    contracts = [row for row in data['contracts'] if row['inn'] in safe_inns]
    applications = [row for row in data['applications'] if row['inn'] in safe_inns]
    other_work = [row for row in data['other_work'] if row['inn'] in safe_inns]
    hit = Counter(row['inn'] for row in contracts if row['category'] == MATCHED)
    maybe = Counter(row['inn'] for row in contracts if row['category'] != MATCHED)
    bidding = {row['inn'] for row in applications}
    private = {row['inn'] for row in other_work}
    companies = []
    seen = set()
    for general, _ in records:
        inn, ogrn = text(general.get('inn')), text(general.get('ogrn'))
        key = (inn, ogrn) if inn or ogrn else ('', text(general.get('id')))
        if key in seen:
            continue
        seen.add(key)
        coverage = data['coverage'].get(inn, {})
        valid = inn in safe_inns
        contact = contacts.get(inn, {}) if valid else {}
        mobile = normal_phone(contact.get('phone') or '')
        companies.append(dict(
            name=company_name(general), inn=inn, ogrn=ogrn, address=address_of(general),
            license=text(general.get('licenseNumber')), issued=text(general.get('licenseDate'))[:10],
            due=text(general.get('pccDate'))[:10], status=status_of(general), license_source=card_url(general),
            types='\n'.join(work_titles(general, snapshot.works, short=True)), phone=mobile or '',
            phone_source=contact.get('source','') if mobile else '',
            website=contact.get('website',''), email=contact.get('email',''),
            checked=(coverage.get('state', 'Страница не проверена') if valid else 'Реквизиты неоднозначны'),
            index_source=coverage.get('source','') if valid else '',
            index_rows=coverage.get('rows') if valid and coverage.get('state') == CHECKED else None,
            matches=hit[inn], candidates=maybe[inn],
            finding=(CONTRACT if hit[inn] else APPLICATION if inn in bidding else SUPPLEMENT if inn in private
                     else CANDIDATE if maybe[inn] else UNKNOWN),
        ))
    names = {company['inn']: company['name'] for company in companies if company['inn'] in safe_inns}
    history = [dict(row, company=names[inn]) for inn, evidence in procurement.items() for row in evidence['contracts']]
    history.sort(key=lambda row: row['date'], reverse=True)
    return dict(date=data['date'], companies=companies, contracts=contracts,
                applications=applications, other_work=other_work, contract_history=history)


COMPANY_COLS = (
    ('name','Лицензиат',36,''), ('inn','ИНН',16,''), ('ogrn','ОГРН / ОГРНИП',20,''),
    ('phone','Мобильный',22,''), ('finding','Что установлено',36,''),
    ('checked','Проверка источника',32,''), ('matches','Контрактов по ОКН',16,''),
    ('candidates','Контрактов на проверку',16,''), ('index_rows','Строк просмотрено',16,''),
    ('license','Лицензия',19,''), ('issued','Дата выдачи',16,''), ('due','Срок подтверждения',18,''),
    ('status','Статус лицензии',18,''), ('types','Виды работ по лицензии',62,''),
    ('address','Адрес',49,''), ('license_source','Карточка лицензии',17,'source'),
    ('index_source','Карточка поставщика',17,'source'), ('phone_source','Источник мобильного',17,'source'),
    ('website','Сайт',17,'site'), ('email','Рабочая почта',31,''),
)
TENDER_COLS = (
    ('notice','Номер закупки',24,''), ('number','Номер контракта',25,''),
    ('subject','Предмет закупки',75,''), ('customer','Заказчик',42,''),
    ('region','Регион',25,''), ('date','Дата контракта',17,''),
    ('price_label','Цена по источнику',22,''), ('method','Способ',19,''),
    ('category','Связь с ОКН',28,''), ('eis','Контракт в ЕИС',16,'source'),
    ('source','Открытая карточка',17,'source'),
)
ROLE_COLS = (
    ('name','Лицензиат',40,''), ('inn','ИНН',16,''), ('role','Роль по документу',27,''),
    ('notice','Номер закупки',24,''), ('number','Номер контракта',25,''),
    ('subject','Предмет',73,''), ('source','Источник',18,'source'),
)
WORK_COLS = (
    ('name','Лицензиат',40,''), ('inn','ИНН',16,''), ('role','Роль',31,''),
    ('subject','Объект / работа',68,''), ('date','Дата / год',18,''),
    ('basis','Что подтверждает документ',49,''), ('source','Документ',18,'source'),
)
SCOPE_COLS = (('metric','Показатель',52,''), ('value','Значение / пояснение',108,''), ('source','Источник',20,'source'))


def sheet_data(result):
    companies, contracts = result['companies'], result['contracts']
    names = {c['inn']: c['name'] for c in companies}
    lots = {}
    roles = []
    for contract in contracts:
        number = contract['number']
        link = ('https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber=' + number
                if number.isascii() and len(number) == 19 and number.isdecimal() else '')
        lots[number] = dict(contract, eis=contract.get('eis', link))
        roles.append(dict(contract, name=names[contract['inn']], role='Поставщик по карточке контракта'))
    for row in result['applications']:
        roles.append(dict(row, name=names[row['inn']]))
    work = [dict(row,name=names[row['inn']]) for row in result['other_work']]
    statuses = Counter(c['checked'] for c in companies)
    counts = [
        ('Компании в выборке',len(companies),MINISTRY),
        ('Сохранённые мобильные',sum(bool(c['phone']) for c in companies),''),
        ('Таблица контрактов получена',statuses[CHECKED],'https://tenderdata.net/postavshiki'),
        ('Карточка не найдена у источника',statuses['Карточка не найдена у источника'],''),
        ('Источник недоступен или формат изменился',statuses['Источник недоступен']+statuses['Формат страницы требует проверки'],''),
        ('Страница не проверена',statuses['Страница не проверена'],''),
        ('Реквизиты неоднозначны',statuses['Реквизиты неоднозначны'],MINISTRY),
        ('Контрактов с ОКН в предмете',sum(r['category']==MATCHED for r in lots.values()),''),
        ('Компаний с контрактом по ОКН',sum(c['matches']>0 for c in companies),''),
        ('Связь с ОКН требует проверки',sum(r['category']!=MATCHED for r in lots.values()),''),
        ('Именных заявок в пилоте',len(result['applications']),EIS),
        ('Документов о применении лицензии вне карточек ЕИС',len(work),''),
        ('Границы выборки','Срок подтверждения лицензии с 11.03.2027 по 11.08.2027',MINISTRY),
        ('Полнота источника','Проверялась первая открытая страница контрактов поставщика. Покрытие 2022–2026 и состав заявителей не установлены.',EIS),
        ('Остановка сбора','Источник вернул HTTP 429. Остальные карточки отмечены как непроверенные.', 'https://tenderdata.net/usloviya'),
        ('Официальная выгрузка','Для массового получения данных ЕИС требуется регистрация. Официальный архив в пилот не поступил.',
         'https://t.me/s/gis_eiszakupki?before=1973'),
        ('Если нет записи','Работа по лицензии и участие остаются неизвестными. Контракт подтверждает роль поставщика, а не состав участников.',''),
        ('Проверка связи с ОКН','Работы с прямым упоминанием ОКН в предмете отделены от реставрационных работ, для которых объект ещё требуется подтвердить.',''),
    ]
    scope = [dict(metric=k,value=v,source=url) for k,v,url in counts]
    return (('Охват',SCOPE_COLS,scope), ('Лицензиаты',COMPANY_COLS,companies),
            ('Закупки и контракты',TENDER_COLS,list(lots.values())), ('Заявки и поставщики',ROLE_COLS,roles),
            ('Работы по документам',WORK_COLS,work))


def write_excel(destination, result):
    book = Workbook(write_only=True)
    for name, columns, rows in sheet_data(result):
        table = Table(book, name, tuple((label,width,kind) for _,label,width,kind in columns),
                      min(7,len(columns)), date_value(result['date']))
        for row in rows:
            table.append([row.get(key) for key, *_ in columns])
        table.finish()
    book.save(destination)
