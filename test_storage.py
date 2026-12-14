"""Use the server container for the PostgreSQL tests. Only a temporary schema is touched."""
import os
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

PAIR = ('4632254590', '1194632005743')
NUMBER = {'phone': '+7 (999) 000-00-01', 'source': 'https://companium.ru/id/' + PAIR[1]}


@unittest.skipUnless(os.getenv('TEST_POSTGRES') == '1', 'Run inside the PostgreSQL test stack')
class Storage(unittest.TestCase):
    def setUp(self):
        import phone_store
        self.store = phone_store
        schema = 'qa_' + uuid.uuid4().hex
        with phone_store.connect() as db:
            db.execute('CREATE SCHEMA ' + schema)
        def cleanup():
            with phone_store.connect() as db:
                db.execute('DROP SCHEMA ' + schema + ' CASCADE')
        self.addCleanup(cleanup)
        options = patch.dict(os.environ, {'PGOPTIONS': '-c search_path=' + schema})
        options.start()
        self.addCleanup(options.stop)
        self.store.initialize()

    def test_two_requests_one_search_and_restart(self):
        def slow(*args):
            time.sleep(.25)
            return NUMBER
        with patch.object(self.store, 'lookup', side_effect=slow) as parser:
            with ThreadPoolExecutor(2) as pool:
                rows = list(pool.map(lambda _: self.store.resolve(PAIR, 'Test', ''), range(2)))
            self.assertEqual([x['phone'] for x in rows], [NUMBER['phone']]*2)
            self.assertEqual(sum(bool(x.get('cached')) for x in rows), 1)
            self.store.initialize()
            self.assertTrue(self.store.resolve(PAIR, 'Test', '')['cached'])
            self.assertEqual(parser.call_count, 1)
        with self.store.connect() as db:
            db.execute("UPDATE company_contacts SET checked_at=now()-interval '2 years'")
        self.assertIn(PAIR[0], self.store.cached(dict([PAIR])))
        self.assertFalse(self.store.cached({PAIR[0]: '1194632005744'}))

    def test_missing_expires_and_failure_is_not_saved(self):
        with patch.object(self.store, 'lookup', side_effect=[
                {'status':'unavailable'}, {'status':'missing'}, NUMBER]) as parser:
            self.store.resolve(PAIR, '', '')
            self.assertFalse(self.store.cached(dict([PAIR])))
            self.store.resolve(PAIR, '', '')
            self.assertEqual(self.store.resolve(PAIR, '', '')['status'], 'missing')
            with self.store.connect() as db:
                db.execute("UPDATE company_contacts SET checked_at=now()-interval '2 hours'")
            self.assertEqual(self.store.resolve(PAIR, '', ''), NUMBER)
            self.assertEqual(parser.call_count, 3)

    def test_saved_landline_is_replaced_only_after_mobile_search(self):
        from psycopg.types.json import Jsonb
        landline = dict(NUMBER, phone='+7 (495) 000-00-01')
        with self.store.connect() as db:
            db.execute("INSERT INTO company_contacts (inn,ogrn,company_name,details) VALUES (%s,%s,%s,%s)",
                       (*PAIR, 'Test', Jsonb(landline)))
        self.assertEqual(self.store.cached(dict([PAIR])), {})
        with patch.object(self.store, 'lookup', return_value=NUMBER) as parser:
            self.assertEqual(self.store.resolve(PAIR, '', ''), NUMBER)
            parser.assert_called_once()
        cached = self.store.cached(dict([PAIR]))[PAIR[0]]
        self.assertEqual(cached['phone'], NUMBER['phone'])
        self.assertNotIn('previous_contact', cached)
        with self.store.connect() as db:
            result = db.execute("SELECT details->'previous_contact' FROM company_contacts").fetchone()[0]
            self.assertEqual(result, landline)

    def test_tender_refresh_is_throttled_and_rss_read_preserves_data(self):
        import tender_feed_store
        tender_feed_store.initialize()
        data = {'items': [], 'checked_at': '2026-12-11T12:00:00+00:00', 'truncated': False}
        with patch('tender_rss.retrieve',return_value=data) as source:
            tender_feed_store.refresh()
            tender_feed_store.refresh()
            self.assertEqual(tender_feed_store.current(),data)
            source.assert_called_once()
        with self.store.connect() as db:
            db.execute("UPDATE tender_feed SET next_poll=now()-interval '1 second'")
        from urllib.error import HTTPError
        with patch('tender_rss.retrieve',side_effect=HTTPError('https://sprosradar.ru',429,'',{},None)):
            tender_feed_store.refresh()
        self.assertEqual(tender_feed_store.current(),data)
        self.assertFalse(tender_feed_store.claim())

    def test_no_client_writes_and_auth_required(self):
        from phone_service import app
        client = app.test_client()
        headers = {'Authorization': 'Bearer ' + os.environ['PHONE_TOKEN']}
        self.assertEqual(client.post('/v1/cached', json=dict([PAIR])).status_code, 401)
        data = dict(inn=PAIR[0], ogrn=PAIR[1], name='Test', city='')
        self.assertEqual(client.post('/v1/lookup', json={**data, **NUMBER}, headers=headers).status_code, 400)
        with patch.object(self.store, 'lookup', return_value=NUMBER) as parser:
            for _ in range(2):
                result = client.post('/v1/lookup', json=data, headers=headers)
                self.assertEqual(result.json['phone'], NUMBER['phone'])
            parser.assert_called_once()

    def test_import_web_book_then_new_cli_file(self):
        import phone_export
        from registry import Registry
        from registry_workbook import export_contacts, export_workbook
        snapshot = Registry(phone_export.SNAPSHOT).snapshot
        records = [r for r in snapshot.records if r[0]['inn'] == PAIR[0]]
        with TemporaryDirectory() as folder, patch.object(self.store, 'lookup') as parser:
            path = Path(folder) / 'web.xlsx'
            export_workbook(snapshot, records, path, export_contacts({PAIR[0]: NUMBER}))
            self.store.import_report(path)
            self.store.import_report(path)
            rows = list(phone_export.companies([('Test', *PAIR)], snapshot))
            output = Path(folder) / 'fresh.xlsx'
            with patch.dict(os.environ, {'PARSEAPP_USE_DB':'1'}):
                self.assertEqual(phone_export.run(rows, output), 0)
            self.assertEqual(phone_export.saved_numbers(output)[PAIR]['phone'], NUMBER['phone'])
            self.store.import_report(output)
            parser.assert_not_called()


class Vercel(unittest.TestCase):
    def setUp(self):
        from app import app
        self.client = app.test_client()
        self.headers = {'X-OKN-Request':'local'}
        env = patch.dict(os.environ, {'PARSEAPP_PHONE_SERVER':'invalid-secret'})
        env.start()
        self.addCleanup(env.stop)

    def test_disconnected_does_not_run_local_parser(self):
        with patch('phones.search') as parser:
            for suffix in ('', '?cached=1'):
                r = self.client.post('/api/phones'+suffix, json=dict([PAIR]), headers=self.headers)
                self.assertEqual(r.status_code, 503)
                self.assertNotIn(b'invalid-secret', r.data)
            parser.assert_not_called()

    def test_cache_requires_registry_match_and_header(self):
        with patch('phone_client.call', return_value={PAIR[0]: NUMBER}) as remote:
            url = '/api/phones?cached=1'
            self.assertEqual(self.client.post(url, json=dict([PAIR])).status_code, 403)
            bad = {PAIR[0]: '0000000000000'}
            self.assertEqual(self.client.post(url, json=bad, headers=self.headers).status_code, 400)
            r = self.client.post(url, json=dict([PAIR]), headers=self.headers)
            self.assertEqual(r.json[PAIR[0]], NUMBER)
            remote.assert_called_once_with('cached', dict([PAIR]))

    def test_filtered_cache_groups_match_the_full_registry(self):
        data = self.client.get('/api/phones?due_from=2027-03-11&due_to=2027-08-11').json
        rows = list(data['identities'].items())
        limit = data['cacheBatch']
        self.assertGreater(len(rows), limit)
        with patch('phone_client.call', return_value={}):
            for offset in range(0, len(rows), limit):
                group = dict(rows[offset:offset+limit])
                r = self.client.post('/api/phones?cached=1', json=group, headers=self.headers)
                self.assertEqual(r.status_code, 200)

    def test_tender_pilot_book_keeps_all_companies_and_mobile_only(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from tender_pilot import MATCHED
        rows = self.client.get('/api/tenders/pilot').json
        self.assertEqual(len(rows['companies']), 388)
        self.assertEqual(len(rows['contract_history']), 127)
        self.assertTrue(any(r['category'] == MATCHED for r in rows['contracts']))
        self.assertTrue(any(r['checked'] == 'Страница не проверена' for r in rows['companies']))
        sample = dict(NUMBER, phone='+7 (495) 000-00-01')
        with patch('phone_client.call', return_value={PAIR[0]:sample}) as lookup:
            response = self.client.get('/api/tenders/pilot.xlsx')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([x.args[0] for x in lookup.call_args_list], ['cached', 'cached'])
        with BytesIO(response.data) as data:
            book = load_workbook(data)
            sheet = book['Лицензиаты']
            self.assertEqual(sheet.max_row - 5, 388)
            self.assertTrue(all(not row[4] for row in sheet.iter_rows(min_row=6, values_only=True)))
            book.close()

    def test_registry_export_includes_tender_evidence_for_selected_licensees(self):
        from io import BytesIO
        from openpyxl import load_workbook

        response = self.client.get('/export.xlsx?due_from=2027-03-11&due_to=2027-08-11', buffered=True)
        self.assertEqual(response.status_code, 200)
        with BytesIO(response.data) as data:
            book = load_workbook(data)
            sheet = book['Участие в тендерах']
            rows = list(sheet.iter_rows(min_row=6, values_only=True))
            self.assertEqual(len(rows), 388)
            self.assertEqual(sum(row[4] or 0 for row in rows), 127)
            self.assertEqual(sum(bool(row[4]) for row in rows), 9)
            self.assertTrue(all(row[3] == 'Участие не установлено' for row in rows))
            for index, row in enumerate(rows, 6):
                if row[4]:
                    self.assertTrue(sheet[f'G{index}'].hyperlink.target.endswith(row[5]))
            book.close()


if __name__ == '__main__':
    unittest.main()
