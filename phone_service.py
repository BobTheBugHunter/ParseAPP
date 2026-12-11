"""Internal endpoints, called by the Vercel function only."""
import hmac
import os
import re

from flask import Flask, jsonify, request
import psycopg

import phone_store
import tender_feed_store
from phone_client import REMOTE_BATCH

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 16384


@app.before_request
def authenticate():
    token = os.environ.get('PHONE_TOKEN', '')
    supplied = request.headers.get('Authorization', '').encode()
    if len(token) < 32 or not hmac.compare_digest(supplied, ('Bearer ' + token).encode()):
        return '', 401


@app.after_request
def no_cache(response):
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.errorhandler(psycopg.Error)
def database_error(error):
    app.logger.error('Database failure: %s', type(error).__name__)
    return '', 503


def valid(inn, ogrn):
    return (isinstance(inn, str) and isinstance(ogrn, str)
            and (len(inn), len(ogrn)) in ((10, 0), (12, 0), (10, 13), (12, 15))
            and re.fullmatch('[0-9]+', inn + ogrn))


@app.post('/v1/cached')
def cached():
    data = request.get_json(silent=True)
    if (not isinstance(data, dict) or not 1 <= len(data) <= REMOTE_BATCH
            or not all(valid(k, v) for k, v in data.items())):
        return '', 400
    return jsonify(phone_store.cached(data))


@app.post('/v1/tenders-feed')
def feed_snapshot():
    result = tender_feed_store.current()
    return jsonify(result) if result else ('', 404)


@app.post('/v1/lookup')
def resolve():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {'inn', 'ogrn', 'name', 'city'}:
        return '', 400
    pair = data['inn'], data['ogrn']
    if not valid(*pair) or not all(isinstance(data[k], str) for k in ('name', 'city')):
        return '', 400
    return jsonify(phone_store.resolve(pair, data['name'][:500], data['city'][:100]))
