FROM aiogram/telegram-bot-api:latest

RUN apk add --no-cache proxychains-ng

COPY proxychains.conf /etc/proxychains/proxychains.conf
COPY entrypoint-proxy.sh /entrypoint-proxy.sh
RUN chmod +x /entrypoint-proxy.sh

ENTRYPOINT ["/entrypoint-proxy.sh"]
