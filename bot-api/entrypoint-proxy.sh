#!/usr/bin/env sh
set -e

if [ -n "${BOT_API_SOCKS5_HOST:-}" ] && [ -n "${BOT_API_SOCKS5_PORT:-}" ]; then
    sed -i "s|^socks5 .*|socks5 ${BOT_API_SOCKS5_HOST} ${BOT_API_SOCKS5_PORT}|" /etc/proxychains/proxychains.conf
    exec proxychains4 -q -f /etc/proxychains/proxychains.conf /docker-entrypoint.sh "$@"
fi

exec /docker-entrypoint.sh "$@"
