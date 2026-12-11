#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077

compose() {
    docker compose --env-file .env.server -f compose.server.yaml "$@"
}

if [ "${1:-}" = install ]; then
    docker compose version
    if [ ! -e .env.server ]; then
        host=${2:-$(printf '%s' "${SSH_CONNECTION:-}" | cut -d' ' -f3)}
        if ! printf '%s\n' "$host" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$'; then
            echo 'Укажите публичный IPv4 сервера: sh server.sh install IP' >&2
            exit 1
        fi
        db_password=$(openssl rand -hex 32)
        token=$(openssl rand -hex 32)
        printf 'PHONE_HOST=%s\nPHONE_PORT=8443\nDB_PASSWORD=%s\nPHONE_TOKEN=%s\n' \
            "$host" "$db_password" "$token" > .env.server
    fi
    mkdir -p data
    compose up -d --wait --build
    echo 'Контейнеры запущены. Проверяем HTTPS и чтение из базы.'
fi

case "${1:-}" in
    install|check|vercel)
        host=$(sed -n 's/^PHONE_HOST=//p' .env.server)
        port=$(sed -n 's/^PHONE_PORT=//p' .env.server)
        token=$(sed -n 's/^PHONE_TOKEN=//p' .env.server)
        ca=$(mktemp)
        trap 'rm -f "$ca"' EXIT
        attempts=0
        until compose exec -T gateway cat /data/caddy/pki/authorities/local/root.crt > "$ca" 2>/dev/null &&
            compose exec -T api python -c '
import http.client, json, os, socket, ssl, sys
host = sys.argv[1]
ctx = ssl.create_default_context(cadata=sys.stdin.read())
client = http.client.HTTPConnection(host, 8443, timeout=8)
with socket.create_connection(("gateway", 8443), timeout=8) as sock:
    client.sock = ctx.wrap_socket(sock, server_hostname=host)
    client.request("POST", "/v1/cached", json.dumps({"4632254590": "1194632005743"}),
                   {"Authorization": "Bearer " + os.environ["PHONE_TOKEN"], "Content-Type": "application/json"})
    with client.getresponse() as response:
        if response.status != 200 or not isinstance(json.load(response), dict):
            sys.exit(1)
' "$host" < "$ca"; do
            attempts=$((attempts+1))
            if [ "$attempts" -ge 10 ]; then echo 'Не прошла проверка HTTPS и базы' >&2; exit 1; fi
            sleep 2
        done
        if [ "$1" = vercel ]; then
            printf '{"host":"%s","port":%s,"token":"%s","ca":"%s"}\n' \
                "$host" "$port" "$token" "$(base64 < "$ca" | tr -d '\n')"
        else
            echo "OK. HTTPS и PostgreSQL работают. Адрес для Vercel: $host:$port"
            echo 'Для получения секрета PARSEAPP_PHONE_SERVER выполните sh server.sh vercel'
        fi
        ;;
    export)
        shift
        compose exec -T --user "$(id -u):$(id -g)" -w /data api python /app/phone_export.py "$@"
        ;;
    import)
        compose exec -T --user "$(id -u):$(id -g)" api python -c \
            'from pathlib import Path; import sys, phone_store; phone_store.import_report(Path("/data") / Path(sys.argv[1]).name)' "${2:?Укажите имя файла из data}"
        ;;
    feed-on) compose --profile tenders up -d --wait --build tender-feed ;;
    feed-logs) compose --profile tenders logs --tail 60 tender-feed ;;
    feed-off) compose --profile tenders stop tender-feed ;;
    status) compose ps ;;
    *) echo 'sh server.sh install [IPv4] | check | vercel | status | feed-on | feed-logs | feed-off | import файл.xlsx | export [аргументы]' >&2; exit 1 ;;
esac
