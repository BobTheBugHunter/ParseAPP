"""Local web app for the public Ministry of Culture license registry."""

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from registry import PAGE_SIZE, SOURCE, Registry, RegistryError, company_key, preview, select_records
from registry_workbook import export_workbook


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
        snapshot = self.server.registry.snapshot
        if path == '/api/registry':
            return self.send_json(200, snapshot.metadata() if snapshot else {'source': SOURCE})
        if path.startswith('/downloads/') and OLD_DOWNLOAD.fullmatch(filename := path.rsplit('/', 1)[-1]):
            file = DATA / filename
            if file.is_file():
                return self.send_file(file, XLSX, filename)
        if path not in ('/api/licenses', '/export.xlsx'):
            return self.send_json(404, {'error': 'Страница не найдена.'})
        if snapshot is None:
            return self.send_json(409, {'error': 'Сначала загрузите реестр Минкультуры.'})
        try:
            params = parse_qs(address.query, keep_blank_values=True, max_num_fields=20)
            if params.get('version', [snapshot.version])[0] != snapshot.version:
                return self.send_json(409, {'error': 'Реестр обновился. Примените фильтры ещё раз.'})
            selected = select_records(snapshot, params)
            if path == '/api/licenses':
                page = max(1, int(params.get('page', ['1'])[0]))
                start = (page - 1) * PAGE_SIZE
                return self.send_json(200, {
                    'rows': [preview(general, snapshot.works) for general, _ in selected[start:start+PAGE_SIZE]],
                    'page': page, 'page_size': PAGE_SIZE, 'total': len(selected),
                    'companies': len({company_key(general) for general, _ in selected}),
                    'version': snapshot.version,
                })
            if not selected:
                return self.send_json(404, {'error': 'По выбранным фильтрам лицензии не найдены.'})
            if not EXPORT_SLOTS.acquire(blocking=False):
                return self.send_json(503, {'error': 'Две выгрузки уже формируются. Попробуйте через минуту.'})
            filename = f'minkult-licenses-{snapshot.as_of}.xlsx'
            try:
                with TemporaryDirectory() as folder:
                    result = Path(folder) / filename
                    export_workbook(snapshot, selected, result)
                    self.send_file(result, XLSX, filename)
            finally:
                EXPORT_SLOTS.release()
        except (BrokenPipeError, ConnectionResetError):
            return
        except RegistryError as error:
            self.send_json(400, {'error': str(error)})
        except ValueError:
            self.send_json(400, {'error': 'Проверьте параметры поиска.'})
        except OSError:
            self.send_json(500, {'error': 'Не удалось подготовить книгу Excel.'})

    def do_POST(self):
        if not self.allowed() or self.headers.get('X-OKN-Request') != 'local':
            return self.send_json(403, {'error': 'Откройте приложение по локальному адресу.'})
        if self.path != '/api/refresh':
            return self.send_json(404, {'error': 'Действие не найдено.'})
        try:
            snapshot = self.server.registry.refresh()
            return self.send_json(200, snapshot.metadata())
        except RegistryError as error:
            return self.send_json(502, {'error': str(error)})


def serve():
    with ThreadingHTTPServer(('0.0.0.0', PORT), Handler) as server:
        server.registry = Registry(DATA / 'minkult-registry.json.gz')
        print(f'Реестр лицензий Минкультуры доступен на http://localhost:{PORT}/', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    serve()
