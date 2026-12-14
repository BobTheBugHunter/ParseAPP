import unittest
from datetime import datetime, timezone
from io import BytesIO
from xml.etree import ElementTree as ET
from unittest.mock import patch

import tender_rss as rss

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
NUMBER = '0155500000626000788'
ENTRY = {
    'legal_regime':'44', 'purchase_number':NUMBER,
    'title':'Разработка проекта реставрации объекта культурного наследия',
    'eis_url':'https://zakupki.gov.ru/epz/order/notice/view.html?regNumber='+NUMBER,
    'price':'1250000.50', 'currentness':{'state':'open'},
    'source_published_at':'2026-12-11T12:00:00+03:00', 'application_deadline':'2026-12-21T11:00:00+05:00',
    'customer_name':'ООО «Музей & Архив»',
}


class Feed(unittest.TestCase):
    def test_select_and_remove_irrelevant_and_expired(self):
        self.assertTrue(rss.notice(ENTRY,NOW))
        for title in ('Бензин автомобильный', 'Предварительный отбор подрядных организаций по сохранению ОКН',
                      'Выполнение работ по проведению государственной историко-культурной экспертизы ОКН',
                      'Оказание услуг по охране объекта культурного наследия'):
            self.assertIsNone(rss.notice(dict(ENTRY,title=title),NOW))
        self.assertIsNone(rss.notice(dict(ENTRY,application_deadline='2026-12-11T14:00:00+03:00'),NOW))
        self.assertIsNone(rss.notice(dict(ENTRY,eis_url='https://invalid.example/epz/notice?regNumber='+NUMBER),NOW))

    def test_duplicate_search_results_keep_stable_item(self):
        page = {'results':[ENTRY], 'total':1}
        data = rss.assemble([('реставрация',page),('объекты',page)],NOW)
        self.assertEqual(len(data['items']),1)
        with patch.object(rss,'active',lambda snapshot: snapshot['items']):
            xml = rss.xml(data,'https://parseapp.example/#tenders','https://parseapp.example/tenders.rss')
        node = ET.fromstring(xml).find('./channel/item')
        self.assertEqual(node.findtext('guid'),'parseapp:44:'+NUMBER)
        self.assertEqual(node.findtext('link'),ENTRY['eis_url'])
        self.assertIn('Музей & Архив',node.findtext('description'))

    def test_coverage_flag_and_timezone(self):
        data = rss.assemble([('объекты',{'results':[ENTRY], 'total':30})],NOW)
        self.assertTrue(data['truncated'])
        self.assertEqual(data['items'][0]['deadline'],'2026-12-21T06:00:00+00:00')
        self.assertFalse(rss.active(data,datetime(2026,12,22,tzinfo=timezone.utc)))

    def test_web_endpoints_read_stored_state(self):
        from app import app
        data = rss.assemble([('объекты',{'results':[ENTRY], 'total':1})],NOW)
        with patch('phone_client.enabled',return_value=True), patch('phone_client.call',return_value=data) as remote, \
                patch.object(rss,'retrieve',side_effect=AssertionError('RSS reader fetched live')):
            client = app.test_client()
            self.assertEqual(client.get('/api/tenders/live').json['mode'],'server')
            self.assertEqual(client.get('/tenders.rss').mimetype,'application/rss+xml')
            self.assertEqual([x.args for x in remote.call_args_list],[('tenders-feed',{}),('tenders-feed',{})])

    def test_upstream_stale_empty_response_does_not_replace_snapshot(self):
        response = BytesIO(b'{"results": [], "freshness": {"snapshot_stale": true}}')
        with patch.object(rss, 'urlopen', return_value=response):
            with self.assertRaisesRegex(ValueError, 'устаревшие'):
                rss.retrieve()
