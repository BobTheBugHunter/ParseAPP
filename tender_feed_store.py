"""Refresh one shared feed. RSS readers only read the stored result."""
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError

from psycopg.types.json import Jsonb

import tender_rss
from phone_store import connect

LOG = logging.getLogger(__name__)


def initialize():
    with connect() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS tender_feed (
                id integer PRIMARY KEY CHECK(id=1),
                snapshot jsonb,
                next_poll timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        db.execute('INSERT INTO tender_feed(id) VALUES(1) ON CONFLICT DO NOTHING')


def current():
    with connect() as db:
        row = db.execute('SELECT snapshot FROM tender_feed WHERE id=1').fetchone()
    return row[0] if row and row[0] else None


def claim():
    with connect() as db:
        return bool(db.execute("""
            UPDATE tender_feed SET next_poll=clock_timestamp()+interval '3 hours'
            WHERE id=1 AND next_poll<=clock_timestamp()
            RETURNING id
        """).fetchone())


def postpone(error):
    seconds = 24 * 3600
    value = error.headers.get('Retry-After','') if error.headers else ''
    try:
        seconds = int(value) if value.isascii() and value.isdecimal() else (
            parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds()
    except (TypeError, ValueError, OverflowError):
        pass
    with connect() as db:
        db.execute("""
            UPDATE tender_feed SET next_poll=greatest(next_poll,clock_timestamp()+%s*interval '1 second')
            WHERE id=1
        """,(max(0, seconds),))


def refresh():
    if not claim():
        return
    try:
        snapshot = tender_rss.retrieve()
    except HTTPError as error:
        LOG.warning('Источник закупок ответил HTTP %s. Предыдущий срез сохранён.', error.code)
        if error.code == 429:
            postpone(error)
        return
    except ValueError as error:
        LOG.warning('Предыдущий срез сохранён. %s', error)
        return
    except (URLError, TimeoutError):
        LOG.warning('Не удалось получить закупки. Предыдущий срез сохранён.')
        return
    with connect() as db:
        db.execute('UPDATE tender_feed SET snapshot=%s WHERE id=1',(Jsonb(snapshot),))
    LOG.info('Лента обновлена. Открытых закупок %s. Усечённая выдача: %s.',
             len(snapshot['items']),snapshot['truncated'])


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(message)s')
    initialize()
    while True:
        refresh()
        time.sleep(60)
