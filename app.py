"""Vercel entrypoint for ParseAPP."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request, send_file
import phone_client
import tender_pilot
import tender_rss
from phones import BATCH, check_requested, eligible_identities, phone_batch

from registry import Registry, RegistryError, license_detail, registry_page, select_records
from registry_workbook import CONTACTS_LIMIT, export_contacts, export_workbook, workbook_filename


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


@app.get('/api/tenders/pilot')
def pilot_data():
    return jsonify(tender_pilot.report(bundled, tender_pilot.selection(bundled)))


def feed_data():
    if phone_client.enabled():
        try:
            snapshot = phone_client.call('tenders-feed', {})
            if isinstance(snapshot.get('items'), list):
                return tender_rss.public_data(snapshot, 'server')
        except phone_client.StoreUnavailable:
            pass
    return tender_rss.public_data(tender_rss.load_seed(), 'snapshot')


@app.get('/api/tenders/live')
def live_tenders():
    return jsonify(feed_data())


@app.get('/tenders.rss')
def tender_feed():
    base = tender_rss.PUBLIC_PAGE
    return Response(tender_rss.xml(feed_data(), base+'/#open-tenders', base+'/tenders.rss'),
                    mimetype='application/rss+xml')


@app.get('/api/tenders/pilot.xlsx')
def pilot_xlsx():
    records = tender_pilot.selection(bundled)
    contacts = {}
    if phone_client.enabled():
        pairs = list(eligible_identities(bundled, records).items())
        limit = phone_client.REMOTE_BATCH
        try:
            for offset in range(0, len(pairs), limit):
                contacts.update(phone_client.call('cached', dict(pairs[offset:offset+limit])))
        except phone_client.StoreUnavailable:
            return jsonify(error='База телефонов временно недоступна. Повторите выгрузку.'), 503
    workbook = BytesIO()
    tender_pilot.write_excel(workbook, tender_pilot.report(bundled, records, contacts))
    workbook.seek(0)
    return send_file(workbook, mimetype=XLSX, as_attachment=True, download_name='parseapp-tender-pilot.xlsx')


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
        return jsonify(registry_page(snapshot, request.args.to_dict(flat=False), f'{snapshot.version}@{snapshot.as_of}'))
    except RegistryError as error:
        return jsonify(error=str(error)), 400
    except ValueError:
        return jsonify(error='Проверьте параметры поиска.'), 400


@app.get('/api/licenses/<int:record_id>')
def detail(record_id):
    requested = request.args.get('version')
    snapshot = registry.snapshot
    if requested == f'{bundled.version}@{bundled.as_of}':
        snapshot = bundled
    elif requested and requested != f'{snapshot.version}@{snapshot.as_of}':
        return jsonify(error='Реестр обновился. Примените фильтры ещё раз.'), 409
    result = license_detail(snapshot, str(record_id))
    if result is None:
        return jsonify(error='Лицензия не найдена.'), 404
    return jsonify(result)


@app.route('/api/phones', methods=['GET', 'POST'])
@app.route('/export.xlsx', methods=['GET', 'POST'])
def export():
    requested = request.args.get('version')
    snapshot = registry.snapshot
    if requested == f'{bundled.version}@{bundled.as_of}':
        snapshot = bundled
    elif requested and requested != f'{snapshot.version}@{snapshot.as_of}':
        return jsonify(error='На сервере обновился снимок. Примените фильтры ещё раз.'), 409
    params = request.args.to_dict(flat=False)
    try:
        if request.path == '/api/phones':
            if request.method == 'GET':
                return jsonify(identities=eligible_identities(snapshot, select_records(snapshot, params)), batch=BATCH,
                               cacheBatch=phone_client.REMOTE_BATCH if phone_client.enabled() else 0)
            origin = urlsplit(request.headers.get('Origin', ''))
            if request.headers.get('X-OKN-Request') != 'local' or (origin.netloc and origin.netloc != request.host):
                return jsonify(error='Запустите поиск из приложения.'), 403
            if phone_client.enabled():
                if request.args.get('cached') == '1':
                    request.max_content_length = 16384
                    requested = request.get_json(silent=True)
                    check_requested(snapshot, requested, phone_client.REMOTE_BATCH)
                    return jsonify(phone_client.call('cached', requested))
                request.max_content_length = 2048
                return jsonify(phone_batch(snapshot, request.get_json(silent=True), phone_client.lookup))
            if request.args.get('cached') == '1':
                raise phone_client.StoreUnavailable()
            request.max_content_length = 2048
            return jsonify(phone_batch(snapshot, request.get_json(silent=True)))
        contacts = None
        if request.method == 'POST':
            request.max_content_length = CONTACTS_LIMIT
            contacts = export_contacts(request.get_json(silent=True))
        records = select_records(snapshot, params)
    except phone_client.StoreUnavailable:
        return jsonify(error='Нет связи с базой телефонов. Повторный поиск остановлен.'), 503
    except RegistryError as error:
        return jsonify(error=str(error)), 400
    if not records:
        return jsonify(error='По выбранным фильтрам лицензии не найдены.'), 404
    filename = workbook_filename(snapshot, params)
    temporary = TemporaryDirectory()
    file = Path(temporary.name) / filename
    try:
        export_workbook(snapshot, records, file, contacts)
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
