"""Vercel -> private phone service. Credentials never cross the browser boundary."""
import json
import os
import ssl
from base64 import b64decode
from http.client import HTTPSConnection, HTTPException


REMOTE_BATCH = 200


class StoreUnavailable(Exception):
    pass


def enabled():
    return 'PARSEAPP_PHONE_SERVER' in os.environ


def call(action, payload):
    try:
        config = json.loads(os.environ['PARSEAPP_PHONE_SERVER'])
        ca = b64decode(config['ca'], validate=True).decode('ascii')
        # Trust only the CA provisioned by this server. Verify its IP/DNS SAN too.
        context = ssl.create_default_context(cadata=ca)
        client = HTTPSConnection(config['host'], int(config['port']), timeout=6, context=context)
        try:
            client.connect()
            client.sock.settimeout(132 if action == 'lookup' else 12)
            client.request('POST', '/v1/' + action, json.dumps(payload).encode(),
                           {'Authorization': 'Bearer ' + config['token'], 'Content-Type': 'application/json'})
            with client.getresponse() as response:
                if response.status != 200:
                    raise StoreUnavailable()
                data = json.loads(response.read(2_000_001))
                if not isinstance(data, dict):
                    raise StoreUnavailable()
                return data
        finally:
            client.close()
    except (HTTPException, OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise StoreUnavailable() from exc


def lookup(pair, name, city):
    return call('lookup', dict(inn=pair[0], ogrn=pair[1], name=name[:500], city=city[:100]))
