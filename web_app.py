"""Local web app for the public Ministry of Culture license registry."""

import json
import re
from io import BytesIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit
import tender_pilot
import tender_rss
from phones import BATCH, eligible_identities, phone_batch

from registry import SOURCE, Registry, RegistryError, license_detail, registry_page, select_records
from registry_workbook import CONTACTS_LIMIT, export_contacts, export_workbook, workbook_filename


PORT = 8765
DATA = Path('/data')
PAGE = Path(__file__).with_name('index.html')
HOST = re.compile(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?', re.I)
OLD_DOWNLOAD = re.compile(r'(?:candidates|enriched|maps)_\d{8}-\d{6}_[a-f0-9]{8}\.xlsx')
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
EXPORT_SLOTS = BoundedSemaphore(2)


class Handler(BaseHTTPRequestHandler):
    def allowed(self):
        host = self.headers.get('Host', '')
        origin = self.headers.get('Origin')
        return bool(HOST.fullmatch(host)) and (not origin or origin == f'http://{host}')

    def headers_for(self, code, size, content_type, filename=None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(size))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if filename:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()

    def send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.headers_for(code, len(body), 'application/json; charset=utf-8')
        self.wfile.write(body)

    def send_file(self, path, content_type, filename=None):
        with path.open('rb') as file:
            self.headers_for(200, path.stat().st_size, content_type, filename)
            copyfileobj(file, self.wfile)

    def do_GET(self):
        if not self.allowed():
            return self.send_json(403, {'error': 'Откройте приложение по локальному адресу.'})
        address = urlsplit(self.path)
        path = address.path
        if path == '/':
            return self.send_file(PAGE, 'text/html; charset=utf-8')
        if path == '/health':
            return self.send_json(200, {'status': 'ok'})
        if path in ('/api/tenders/live','/tenders.rss'):
            data = tender_rss.public_data(tender_rss.load_seed(), 'snapshot')
            if path == '/api/tenders/live':
                return self.send_json(200, data)
            host = 'http://' + self.headers['Host']
            body = tender_rss.xml(data, host+'/#open-tenders', host+'/tenders.rss')
            self.headers_for(200, len(body), 'application/rss+xml; charset=utf-8')
            self.wfile.write(body)
            return
        if path in ('/api/tenders/pilot', '/api/tenders/pilot.xlsx'):
            pilot = self.server.pilot_snapshot
            result = tender_pilot.report(pilot, tender_pilot.selection(pilot))
            if path == '/api/tenders/pilot':
                return self.send_json(200, result)
            workbook = BytesIO()
            tender_pilot.write_excel(workbook, result)
            body = workbook.getvalue()
            self.headers_for(200, len(body), XLSX, 'parseapp-tender-pilot.xlsx')
            self.wfile.write(body)
            return
        snapshot = self.server.registry.snapshot
        if path == '/api/registry':
            return self.send_json(200, snapshot.metadata() if snapshot else {'source': SOURCE})
        if path.startswith('/downloads/') and OLD_DOWNLOAD.fullmatch(filename := path.rsplit('/', 1)[-1]):
            file = DATA / filename
            if file.is_file():
                return self.send_file(file, XLSX, filename)
        detail = re.fullmatch(r'/api/licenses/(\d+)', path)
        if not detail and path not in ('/api/licenses', '/api/phones', '/export.xlsx'):
            return self.send_json(404, {'error': 'Страница не найдена.'})
        if snapshot is None:
            return self.send_json(409, {'error': 'Сначала загрузите реестр Минкультуры.'})
        try:
            params = parse_qs(address.query, keep_blank_values=True, max_num_fields=20)
            if params.get('version', [snapshot.version])[0] != snapshot.version:
                return self.send_json(409, {'error': 'Реестр обновился. Примените фильтры ещё раз.'})
            if detail:
                result = license_detail(snapshot, detail[1])
                if result is None:
                    return self.send_json(404, {'error': 'Лицензия не найдена.'})
                return self.send_json(200, result)
            if path == '/api/licenses':
                return self.send_json(200, registry_page(snapshot, params, snapshot.version))
            if path == '/api/phones':
                return self.send_json(200, {'identities': eligible_identities(snapshot, select_records(snapshot, params)), 'batch': BATCH})
            return self.serve_export(snapshot, params)
        except (BrokenPipeError, ConnectionResetError):
            return
        except RegistryError as error:
            self.send_json(400, {'error': str(error)})
        except ValueError:
            self.send_json(400, {'error': 'Проверьте параметры поиска.'})
        except OSError:
            self.send_json(500, {'error': 'Не удалось подготовить книгу Excel.'})

    def serve_export(self, snapshot, params, contacts=None):
        selected = select_records(snapshot, params)
        if not selected:
            return self.send_json(404, {'error': 'По выбранным фильтрам лицензии не найдены.'})
        if not EXPORT_SLOTS.acquire(blocking=False):
            return self.send_json(503, {'error': 'Две выгрузки уже формируются. Попробуйте через минуту.'})
        filename = workbook_filename(snapshot, params)
        try:
            with TemporaryDirectory() as folder:
                result = Path(folder) / filename
                export_workbook(snapshot, selected, result, contacts)
                self.send_file(result, XLSX, filename)
        finally:
            EXPORT_SLOTS.release()

    def do_POST(self):
        if not self.allowed() or self.headers.get('X-OKN-Request') != 'local':
            return self.send_json(403, {'error': 'Откройте приложение по локальному адресу.'})
        address = urlsplit(self.path)
        if address.path in ('/export.xlsx', '/api/phones'):
            snapshot = self.server.registry.snapshot
            if snapshot is None:
                return self.send_json(409, {'error': 'Сначала загрузите реестр Минкультуры.'})
            try:
                params = parse_qs(address.query, keep_blank_values=True, max_num_fields=20)
                if params.get('version', [snapshot.version])[0] != snapshot.version:
                    return self.send_json(409, {'error': 'Реестр обновился. Примените фильтры ещё раз.'})
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= (2048 if address.path == '/api/phones' else CONTACTS_LIMIT):
                    return self.send_json(400, {'error': 'Проверьте размер данных рабочих телефонов.'})
                data = json.loads(self.rfile.read(size))
                if address.path == '/api/phones':
                    return self.send_json(200, phone_batch(snapshot, data))
                contacts = export_contacts(data)
                return self.serve_export(snapshot, params, contacts)
            except RegistryError as error:
                return self.send_json(400, {'error': str(error)})
            except ValueError:
                return self.send_json(400, {'error': 'Проверьте параметры выгрузки.'})
            except OSError:
                return
        if address.path != '/api/refresh':
            return self.send_json(404, {'error': 'Действие не найдено.'})
        try:
            snapshot = self.server.registry.refresh()
            return self.send_json(200, snapshot.metadata())
        except RegistryError as error:
            return self.send_json(502, {'error': str(error)})


def serve():
    with ThreadingHTTPServer(('0.0.0.0', PORT), Handler) as server:
        server.registry = Registry(DATA / 'minkult-registry.json.gz')
        server.pilot_snapshot = Registry(PAGE.parent / 'snapshot/minkult-registry.json.gz').snapshot
        print(f'Реестр лицензий Минкультуры доступен на http://localhost:{PORT}/', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    serve()
