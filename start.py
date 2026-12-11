"""Start the registry and, when configured, its HTTPS reverse proxy."""

import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from threading import Event

from web_app import serve


HOSTNAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}', re.I)


def main():
    hostname = os.environ.get('OKN_HTTPS_HOST', '')
    if not hostname:
        serve()
        return 0
    if not HOSTNAME.fullmatch(hostname):
        sys.exit('OKN_HTTPS_HOST должен содержать доменное имя без схемы и порта.')
    stopping = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    app = Path(__file__).parent
    commands = [
        [sys.executable, str(app / 'web_app.py')],
        ['caddy', 'run', '--config', str(app / 'Caddyfile'), '--adapter', 'caddyfile'],
    ]
    children = []
    try:
        for command in commands:
            children.append(subprocess.Popen(command))
        while not stopping.wait(0.25):
            for child in children:
                status = child.poll()
                if status is not None:
                    return status or 1
        return 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == '__main__':
    sys.exit(main())
