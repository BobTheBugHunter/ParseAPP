"""Join published procurement records to unambiguous licensees."""

import json
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

from phones import eligible_identities


SNAPSHOT = Path(__file__).with_name('snapshot')
EIS_CONTRACT = 'https://zakupki.gov.ru/epz/contract/contractCard/common-info.html?reestrNumber='


@lru_cache(maxsize=1)
def pilot_data():
    return json.loads((SNAPSHOT / 'tender-pilot.json').read_text(encoding='utf-8'))


@lru_cache(maxsize=1)
def contract_search():
    return json.loads((SNAPSHOT / 'tender-contract-search.json').read_text(encoding='utf-8'))


def evidence_by_inn(snapshot, records):
    eligible = eligible_identities(snapshot, records)
    pilot = pilot_data()
    search = contract_search()
    contracts = defaultdict(dict)
    applications = defaultdict(list)
    other_work = defaultdict(list)
    for row in pilot['contracts']:
        if row['inn'] in eligible:
            contracts[row['inn']][row['number']] = row
    for inn, rows in search['companies'].items():
        if inn not in eligible:
            continue
        for row in rows:
            number = row['number']
            known = contracts[inn].get(number, {})
            contracts[inn][number] = dict(known, **row, inn=inn, source=EIS_CONTRACT + number)
    for row in pilot['applications']:
        if row['inn'] in eligible:
            applications[row['inn']].append(row)
    for row in pilot['other_work']:
        if row['inn'] in eligible:
            other_work[row['inn']].append(row)

    return {
        inn: {
            'contracts': sorted(contracts[inn].values(), key=lambda row: row['date'], reverse=True),
            'applications': applications[inn],
            'other_work': other_work[inn],
            'coverage': ('Первые страницы DaMIA, 44-ФЗ и 223-ФЗ, 2022–2026'
                         if inn in search['companies'] else pilot['coverage'].get(inn, {}).get('state', 'Требуется проверка')),
        }
        for inn in eligible
    }
