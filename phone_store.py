"""PostgreSQL storage shared by the server API and the server-side CLI."""
import os

import psycopg
from psycopg.types.json import Jsonb

from phones import lookup, normal_phone


def connect():
    return psycopg.connect(host=os.environ['PGHOST'], dbname=os.environ['PGDATABASE'],
                           user=os.environ['PGUSER'], password=os.environ['PGPASSWORD'],
                           connect_timeout=4, application_name='parseapp')


def initialize():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS company_contacts (
                inn text NOT NULL,
                ogrn text NOT NULL,
                company_name text NOT NULL,
                details jsonb NOT NULL,
                checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                PRIMARY KEY (inn, ogrn),
                CHECK (details ? 'phone' OR details->>'status' = 'missing')
            )
        """)


MOBILE = r'^\+7 \(9[0-9]{2}\) [0-9]{3}-[0-9]{2}-[0-9]{2}$'


def read(db, requested):
    rows = db.execute("""
        SELECT c.inn, c.details - 'previous_contact', c.checked_at FROM company_contacts c
        JOIN unnest(%s::text[], %s::text[]) AS wanted(inn,ogrn) USING (inn,ogrn)
        WHERE c.details->>'phone' ~ %s
           OR (NOT (c.details ? 'phone') AND c.checked_at > now() - interval '1 hour')
    """, (list(requested), list(requested.values()), MOBILE))
    return {inn: dict(data, cached=True, checked=checked.date().isoformat())
            for inn, data, checked in rows}


def cached(requested):
    with connect() as db:
        return read(db, requested)


def save(db, pair, name, data, checked=None):
    mobile = normal_phone(data['phone']) if data.get('phone') else None
    if data.get('phone') and not mobile:
        raise ValueError('Ожидался российский мобильный номер.')
    if mobile:
        data = dict(data, phone=mobile)
    return db.execute("""
        INSERT INTO company_contacts (inn,ogrn,company_name,details,checked_at)
        VALUES (%s,%s,%s,%s,COALESCE(%s::timestamptz,clock_timestamp()))
        ON CONFLICT (inn,ogrn) DO UPDATE SET
            company_name=excluded.company_name,
            details=excluded.details || CASE
                WHEN company_contacts.details ? 'phone' THEN jsonb_build_object(
                    'previous_contact', company_contacts.details - 'previous_contact')
                WHEN company_contacts.details ? 'previous_contact' THEN
                    jsonb_build_object('previous_contact', company_contacts.details->'previous_contact')
                ELSE '{}'::jsonb END,
            checked_at=excluded.checked_at
        WHERE NOT COALESCE(company_contacts.details->>'phone' ~ %s, false)
    """, (*pair, name, Jsonb(data), checked, MOBILE)).rowcount


def import_report(path):
    from phone_export import SNAPSHOT, saved_numbers
    from phones import identities
    from registry import Registry, company_name, text
    from registry_workbook import export_contacts
    if not path.is_file():
        raise ValueError('Файл не найден.')
    contacts = saved_numbers(path, allow_web=True)
    records = Registry(SNAPSHOT).snapshot.records
    allowed = identities(records)
    names = {text(g.get('inn')): company_name(g) for g, _ in records}
    added = 0
    with connect() as db:
        for (inn, ogrn), data in contacts.items():
            if allowed.get(inn) != ogrn:
                continue
            export_contacts({inn: data})
            checked = data.pop('checked')
            added += save(db, (inn, ogrn), names[inn], data, checked)
    print(f'Номеров с источником: {len(contacts)}. Добавлено: {added}.')


def resolve(pair, name, city):
    with connect() as db:
        # Serialize just this exact identity, including requests from another process.
        # A concurrent reader rechecks after the writer commits. A crash releases the lock.
        db.execute("SET LOCAL lock_timeout = '120s'")
        db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (':'.join(pair),))
        existing = read(db, {pair[0]: pair[1]})
        if existing:
            return existing[pair[0]]
        result = lookup(pair, name, city)
        if result.get('phone') or result.get('status') == 'missing':
            save(db, pair, name, result)
        return result
