"""Vercel entrypoint for ParseAPP."""

from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request, send_file

from registry import PAGE_SIZE, Registry, RegistryError, company_key, preview, select_records
from registry_workbook import export_workbook


ROOT = Path(__file__).parent
SNAPSHOT = ROOT / 'snapshot' / 'minkult-registry.json.gz'
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
app = Flask(__name__, static_folder=None)
bundled = Registry(SNAPSHOT).snapshot
registry = Registry(Path(gettempdir()) / 'parseapp-vercel-registry.json.gz')
if bundled is None:
    raise RuntimeError('The deployment is missing the registry snapshot.')
if registry.snapshot is None or registry.snapshot.as_of < bundled.as_of:
    registry.snapshot = bundled
refresh_slot = Lock()
last_refresh = float('-inf')
refresh_notice = ''


@app.after_request
def set_headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.get('/')
def home():
    return send_file(ROOT / 'index.html')


@app.get('/health')
def health():
    return jsonify(status='ok')


@app.get('/api/registry')
def metadata():
    return jsonify(registry.snapshot.metadata())


@app.post('/api/refresh')
def refresh():
    global last_refresh, refresh_notice
    origin = urlsplit(request.headers.get('Origin', ''))
    if request.headers.get('X-OKN-Request') != 'local' or (origin.netloc and origin.netloc != request.host):
        return jsonify(error='Обновите реестр со страницы приложения.'), 403
    if not refresh_slot.acquire(blocking=False):
        return jsonify(error='Загрузка реестра уже идёт. Повторите через минуту.'), 409
    try:
        if monotonic() - last_refresh >= 60:
            last_refresh = monotonic()
            try:
                registry.refresh(timeout=8)
                refresh_notice = ''
            except RegistryError as error:
                app.logger.warning('Registry refresh failed: %s', error.__cause__ or error)
                refresh_notice = 'Минкультуры не ответило на обновление. Доступна сохранённая копия.'
        return jsonify(registry.snapshot.metadata() | {'notice': refresh_notice})
    finally:
        refresh_slot.release()


@app.get('/api/licenses')
def licenses():
    snapshot = registry.snapshot
    try:
        records = select_records(snapshot, request.args.to_dict(flat=False))
        page = max(1, int(request.args.get('page', '1')))
    except RegistryError as error:
        return jsonify(error=str(error)), 400
    except ValueError:
        return jsonify(error='Проверьте параметры поиска.'), 400
    start = (page - 1) * PAGE_SIZE
    return jsonify(
        rows=[preview(general, snapshot.works) for general, _ in records[start:start + PAGE_SIZE]],
        page=page, page_size=PAGE_SIZE, total=len(records),
        companies=len({company_key(general) for general, _ in records}),
        version=f'{snapshot.version}@{snapshot.as_of}',
    )


@app.get('/export.xlsx')
def export():
    requested = request.args.get('version')
    snapshot = registry.snapshot
    if requested == f'{bundled.version}@{bundled.as_of}':
        snapshot = bundled
    elif requested and requested != f'{snapshot.version}@{snapshot.as_of}':
        return jsonify(error='На сервере обновился снимок. Примените фильтры ещё раз.'), 409
    try:
        records = select_records(snapshot, request.args.to_dict(flat=False))
    except RegistryError as error:
        return jsonify(error=str(error)), 400
    if not records:
        return jsonify(error='По выбранным фильтрам лицензии не найдены.'), 404
    filename = f'minkult-licenses-{snapshot.as_of}.xlsx'
    temporary = TemporaryDirectory()
    file = Path(temporary.name) / filename
    try:
        export_workbook(snapshot, records, file)
    except OSError:
        temporary.cleanup()
        app.logger.exception('Excel export failed')
        return jsonify(error='Не удалось подготовить книгу Excel.'), 500
    except Exception:
        temporary.cleanup()
        raise

    def chunks():
        with file.open('rb') as stream:
            while chunk := stream.read(256 * 1024):
                yield chunk

    response = Response(chunks(), mimetype=XLSX, headers={
        'Content-Disposition': f'attachment; filename="{filename}"',
    })
    response.call_on_close(temporary.cleanup)
    return response
