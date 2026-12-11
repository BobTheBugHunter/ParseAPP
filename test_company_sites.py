import json
import socket
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

import company_sites as sites
import phone_export
import phones
import polite_http as http
from registry import Registry
from registry_workbook import export_contacts, export_workbook

PAIR = ('7810202583', '1027804872479')
ROOT = 'https://firm.ru/'
NAME = 'АО Тестпроект'
CONTACT = ROOT + 'contacts'
PROOF = ROOT + 'rekvizity'
TEL = '+7 (999) 000-00-01'
PAGES = {
    ROOT: '<title>Тестпроект</title><a href="/rekvizity">Реквизиты</a><a href="/contacts">Контакты</a>',
    CONTACT: '<a href="tel:+79990000001">+7 (999) 000-00-01</a><footer>info@firm.ru</footer>',
    PROOF: '<b>ИНН / КПП</b> 7810202583 / 123456789 <p>ОГРН 1027804872479</p>',
}
HIT = dict(website=ROOT, source=CONTACT, email='info@firm.ru', email_source=CONTACT,
           phone=TEL, evidence=PROOF)


class CompanySearch(unittest.TestCase):
    def setUp(self):
        self.cache = patch.dict(phones.CACHE, {}, clear=True)
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def test_skip_site_if_either_supplies_number(self):
        for first in (True, False):
            with patch.object(phones.COMPANIUM, 'lookup', return_value=(HIT if first else None, 'found' if first else 'missing')), \
                    patch.object(phones.RADAR, 'lookup', return_value=(HIT, 'found')) as radar, \
                    patch.object(phones, 'find_site') as site:
                self.assertEqual(phones.search(PAIR, NAME, ''), HIT)
                self.assertEqual(radar.call_count, int(not first))
                site.assert_not_called()

    def test_real_pipeline_and_cache_with_recorded_shapes(self):
        def read(url, *args, **kwargs):
            if url.startswith(sites.SEARCH):
                return json.dumps({'results':[{'url': ROOT, 'title':NAME}]}), url
            return PAGES[url], url
        with patch.object(phones.COMPANIUM, 'lookup', return_value=(None, 'missing')) as one, \
                patch.object(phones.RADAR, 'lookup', return_value=(None, 'missing')) as two, \
                patch.object(sites, 'fetch', side_effect=read) as network:
            self.assertEqual(phones.lookup(PAIR, NAME), HIT)
            self.assertEqual(phones.lookup(PAIR, NAME), HIT)
            self.assertEqual((one.call_count, two.call_count, network.call_count), (1, 1, 4))
            self.assertIn(PAIR[0], network.call_args_list[0].args[0])

    def test_reject_company_mentioned_in_news(self):
        rows = [dict(title=NAME, snippet=PAIR[0], url=u) for u in
                ('https://news.ru/2017/01/10/153636/', 'https://other.ru/company/abc', 'https://rbc.ru/')]
        self.assertEqual(list(sites.search_results(json.dumps({'results':rows}), PAIR[0], NAME)), [])

    def test_wrong_ambiguous_or_unlabelled_id_is_not_evidence(self):
        for proof in ('ИНН 7711111111', 'ИНН 7810202583 ОГРН 1111111111111',
                      'ИНН 7810202583 ИНН 0123456789', '7810202583', '<script>ИНН 7810202583</script>'):
            pages = dict(PAGES)
            pages[PROOF] = proof
            with patch.object(sites, 'fetch', side_effect=lambda url, *args: (pages[url],url)):
                self.assertIsNone(sites.inspect_site(ROOT, PAIR, phones.normal_phone, time.monotonic()+80, [], NAME))

    def test_site_without_phone_still_has_provenance(self):
        content = '<title>Тестпроект</title>ИНН 7810202583 <p>mail@firm.ru</p> Факс: +7 999 000-00-11'
        with patch.object(sites, 'fetch', return_value=(content, ROOT)):
            result = sites.inspect_site(ROOT, PAIR, phones.normal_phone, time.monotonic()+80, [], NAME)
            self.assertNotIn('phone', result)
            self.assertEqual(result['email_source'], ROOT)

    def test_name_query_and_exact_ogrn(self):
        def read(url, *args, **kwargs):
            if url.startswith(sites.SEARCH):
                records = [] if PAIR[0] in url else [{'title':NAME,'url':ROOT}]
                return json.dumps({'results':records}), url
            if 'peepl.ru' in url:
                return '', url
            return '<title>Тестпроект</title> ОГРН 1027804872479 Телефон: 8 (999) 000-00-01', url
        with patch.object(sites, 'fetch', side_effect=read) as network:
            self.assertEqual(sites.find_site(PAIR, NAME, 'Москва', [], phones.normal_phone,
                                             time.monotonic()+20)['phone'], TEL)
            self.assertIn('Москва', sites.unquote(network.call_args_list[2].args[0]))

    def test_website_excel_fields_and_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'output.xlsx'
            phone_export.save(path, [dict(HIT, name=NAME, inn=PAIR[0], ogrn=PAIR[1], status='found')])
            cached = phone_export.saved_numbers(path)[PAIR]
            for k, v in HIT.items():
                self.assertEqual(cached[k], v)
        snapshot = Registry(phone_export.SNAPSHOT).snapshot
        rows = [r for r in snapshot.records if r[0]['inn']==PAIR[0]]
        buf = BytesIO()
        export_workbook(snapshot, rows, buf, export_contacts({PAIR[0]:HIT}))
        book = load_workbook(buf)
        for sheet in book.worksheets[:2]:
            cells = {c.value:sheet.cell(6,c.column) for c in sheet[5][1:]}
            self.assertEqual(cells['Рабочий телефон'].value, TEL)
            self.assertEqual(cells['Сайт компании'].hyperlink.target, ROOT)
            self.assertEqual(cells['Рабочая почта'].value, HIT['email'])
            self.assertEqual(cells['Реквизиты на сайте'].hyperlink.target, PROOF)
            self.assertEqual(cells['Источник телефона'].hyperlink.target, CONTACT)
        book.close()


class Safety(unittest.TestCase):
    def test_partial_outage_does_not_pause_other_sources(self):
        bases = (phones.COMPANIUM.base, phones.RADAR.base, sites.SEARCH, sites.PROFILE)
        with patch.dict(http._hosts, {}, clear=True), \
                patch.object(phones.COMPANIUM, 'lookup', return_value=(None, 'cooldown')), \
                patch.object(phones.RADAR, 'lookup', return_value=(None, 'cooldown')), \
                patch.object(phones, 'find_site', return_value={'status':'unavailable'}):
            for idx, base in enumerate(bases):
                host = http._hosts[http.domain(base)] = http.Host()
                host.blocked = time.monotonic() + 1800
                self.assertEqual(bool(phones.search(PAIR, NAME, '').get('paused')), idx == 3)

    def test_spacing_and_time_limit(self):
        host = http.Host()
        host.last = 100
        with patch.object(http.time, 'monotonic', return_value=101), \
                patch.object(http.time, 'sleep') as delay, patch.object(http, 'PublicConnection') as conn:
            with self.assertRaisesRegex(http.Unavailable, 'time_budget'):
                host.request(ROOT, 10, 5, 109)
            conn.assert_not_called()
            response = conn.return_value.getresponse.return_value.__enter__.return_value
            response.status = 404
            response.getheader.return_value = ''
            host.request(ROOT, 10, 5, 130, robots=True)
            delay.assert_called_once_with(9)

    def test_fax_and_invalid_links(self):
        page = sites.Page('Факс: <a href="tel:+79990000001">+7 (999) 000-00-01</a>'
                          '<a href="https://[bad">О нас</a>')
        self.assertEqual(page.contacts(phones.normal_phone), ('',''))
        self.assertEqual(list(page.further(ROOT)), [])

    def test_private_and_cross_site(self):
        for u in ('http://127.0.0.1/', 'https://x.ru:8080', 'https://abc@foo.ru', 'file:///etc/passwd'):
            self.assertFalse(http.https_url(u))
        for ip in ('127.0.0.1', '169.254.169.254', '10.0.0.1', '::1', '::ffff:127.0.0.1'):
            with patch.object(socket,'getaddrinfo',return_value=[(2,1,6,'',(ip,443))]):
                with self.assertRaises(http.Unavailable):
                    http.public_address('firm.ru')
        host = http.Host()
        with patch.object(host, 'request', side_effect=[('', None), ('','https://other.ru/')]) as request:
            with self.assertRaisesRegex(http.Unavailable, 'redirect'):
                host.get(ROOT, 4, 5, time.monotonic()+30)
            self.assertEqual(request.call_count, 2)

    def test_robots_and_crawl_delay(self):
        host = http.Host()
        rules = 'User-agent: *\nDisallow: /hidden\nDisallow: /*private*\nCrawl-delay: 12'
        with patch.object(host, 'request', side_effect=[(rules,None), ('hi',None)]) as req:
            for path in ('hidden','abc/private'):
                with self.assertRaisesRegex(http.Unavailable, 'robots'):
                    host.get(ROOT+path, 4, 5, time.monotonic()+45)
            self.assertEqual(host.get(ROOT,4,5,time.monotonic()+45), ('hi',ROOT))
            self.assertEqual(req.call_count, 2)
            self.assertEqual(req.call_args.args[1], 12)

    def test_429_403_and_captcha_stop_host(self):
        for status in (429, 403, 200):
            host = http.Host()
            with patch.object(http,'PublicConnection') as conn:
                response = conn.return_value.getresponse.return_value.__enter__.return_value
                response.status = status
                response.getheader.return_value = '7200' if status==429 else ''
                response.headers.get_content_type.return_value = 'text/html'
                response.headers.get_content_charset.return_value = 'utf-8'
                response.read1.side_effect = [b'<title>Captcha</title>',b'']
                with self.assertRaises(http.Unavailable):
                    host.request(ROOT, 4, 5, time.monotonic()+45)
                with self.assertRaisesRegex(http.Unavailable, 'cooldown'):
                    host.request(ROOT, 4, 5, time.monotonic()+45)
                self.assertEqual(conn.call_count, 1)
                self.assertGreater(host.blocked-time.monotonic(), 7190 if status==429 else 1790)


if __name__ == '__main__':
    unittest.main()
