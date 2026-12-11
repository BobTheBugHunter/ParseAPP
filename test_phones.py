import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

import phone_export
import phones
from registry import Registry, RegistryError


class PublicNumbers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = Registry(phone_export.SNAPSHOT).snapshot

    def test_exact_row_in_public_directory(self):
        html = '''<input value="1234567890">
        <table><th>ИНН</th><th>Контакты</th>
        <tr><td>A</td><td><a href="/компании/1/">Компания</a></td>
        <td>1111111111</td><td>Имя</td><td>89990000001</td></tr>
        <tr><td>B</td><td><a href="/компании/2/">Компания</a></td>
        <td>1234567890</td><td>Имя</td><td>+7 (495) 000-00-01<br>8 800 100-00-01<br>(999) 0000002<br>mail@example.org</td></tr></table>'''
        hit = phones.parse_radar(html, '1234567890', '')
        self.assertEqual(hit['phone'], '+7 (999) 000-00-02')
        self.assertTrue(hit['source'].endswith('/2/'))
        self.assertIsNone(phones.parse_radar(html, '0123456789', ''))

    def test_ogrn_identity_and_visible_phone(self):
        html = '''<div id="copy-inn">1234567890</div><div id="copy-ogrn">1234567890123</div>
        <section id="contacts"><strong>Телефон</strong>
        <a href="tel:+79990000001">+7 (999) 000-00-01</a></section>'''
        with self.assertRaises(ValueError):
            phones.parse_card(html, '1234567899', '1234567890123')
        with self.assertRaises(ValueError):
            phones.parse_card(html, '1234567890', '0000000000000')
        self.assertIsNone(phones.parse_card(html.replace('00-01', 'XX-XX'), '1234567890', '1234567890123'))
        self.assertEqual(phones.parse_card(html, '', '1234567890123')['phone'], '+7 (999) 000-00-01')

    def test_no_arbitrary_web_lookup(self):
        with self.assertRaises(RegistryError):
            phones.phone_batch(self.snapshot, {'0000000000': None})
        with self.assertRaises(RegistryError):
            phones.phone_batch(self.snapshot, {'3849070250': '1194632005743'})

    def test_registry_resolution_and_duplicate(self):
        rows = [('А', '3849070250', ''), ('А', '', '1183850025468'), ('Б', '3849070250', '1194632005743')]
        result = list(phone_export.companies(rows, self.snapshot))
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['ogrn'], '1183850025468')
        self.assertEqual(result[1]['status'], 'conflict')

    def test_mobile_only_export(self):
        from registry_workbook import export_contacts
        url = 'https://firm.ru/contacts'
        for landline in ('+7 (495) 000-00-01', '8 800 100-00-01', '343 200-00-01'):
            self.assertIsNone(phones.normal_phone(landline))
            self.assertEqual(export_contacts({'1234567890': {'phone': landline, 'source': url}}), {})
        self.assertEqual(phones.normal_phone('8 (999) 000-00-02'), '+7 (999) 000-00-02')

    def test_fallback_errors_and_reuse(self):
        key = ('0123456789', '1234567890123')
        hit = {'phone': '+7 (999) 000-00-01', 'source': phones.RADAR.base + '/%D0%BA/42/'}
        with patch.dict(phones.CACHE, {}, clear=True), \
                patch.object(phones, 'find_site', return_value={'status':'missing'}), \
                patch.object(phones.COMPANIUM, 'lookup', return_value=(None, 'http_429')), \
                patch.object(phones.RADAR, 'lookup', side_effect=[(None, 'http_403'), (hit, 'found')]) as radar:
            self.assertEqual(phones.lookup(key)['status'], 'unavailable')
            self.assertEqual(phones.lookup(key)['status'], 'unavailable')
            self.assertEqual(radar.call_count, 1)
            phones.CACHE.clear()  # A new lookup after the temporary failure entry expires.
            self.assertEqual(phones.lookup(key), hit)
            self.assertEqual(phones.lookup(key), hit)
            self.assertEqual(radar.call_count, 2)
        with tempfile.TemporaryDirectory() as folder:
            csv = Path(folder) / 'leads.csv'
            csv.write_text('Компания;ИНН;ОГРН\n=Тест;0123456789;1234567890123\n', encoding='utf-8-sig')
            path = Path(folder) / 'phones.xlsx'
            with patch.object(phone_export, 'lookup', return_value=hit) as search:
                for _ in range(2):
                    rows = list(phone_export.companies(phone_export.read_input(csv), self.snapshot))
                    self.assertEqual(phone_export.run(rows, path), 0)
                search.assert_called_once_with(key, '=Тест', '')
            book = load_workbook(path)
            sheet = book.active
            self.assertEqual(sheet['B6'].data_type, 's')
            self.assertEqual(sheet['C6'].value, hit['phone'])
            self.assertEqual(sheet['D6'].value, key[0])
            self.assertEqual(sheet['F6'].hyperlink.target, hit['source'])
            book.close()


if __name__ == '__main__':
    unittest.main()
