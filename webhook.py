# ============================================================================
# webhook.py — приём Telegram webhook (вместо long polling)
#
# Режимы:
#   1) Мы сами ставим webhook: нужен WEBHOOK_URL → POST {url}/tg/{bot_id}
#   2) Хост сам ставит webhook (bothost): WEBHOOK_LISTEN=1, публичный адрес
#      берётся из панели; сюда приходит POST на любой путь (/, /webhook…)
#      → сервер принимает и маршрутизирует в ShardPool.
#
# Зависимости: только stdlib.
# ============================================================================

from __future__ import annotations

import json
import logging
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# bot_id (цифры) в пути: /tg/123, /webhook/123, /123
_BOT_ID_RE = re.compile(r'(?:^|/)(?:tg|webhook|telegram)?/(\d{5,})/?$')
# токен бота в пути: /123:AAH... или /bot/123:AAH...
_TOKEN_RE = re.compile(r'(\d{5,}:[A-Za-z0-9_-]{20,})')

# submit(bot_id_or_empty, update, path) → True, если апдейт взят в работу
SubmitFn = Callable[[str, dict, str], bool]


class _Handler(BaseHTTPRequestHandler):
    secret: str = ''
    require_secret: bool = False
    # Не plain-функция в class dict — иначе self.submit(...) получит self.
    submit: Optional[SubmitFn] = None
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug('[webhook] %s', fmt % args)

    def _reply(self, status: int, body: bytes = b'{}') -> None:
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split('?', 1)[0] in ('/', '/health', '/healthz'):
            self._reply(200, b'{"ok":true}')
            return
        self._reply(404, b'{"error":"not found"}')

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split('?', 1)[0]

        token_header = self.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
        if self.require_secret:
            if not self.secret or token_header != self.secret:
                logger.warning('[webhook] неверный secret с %s path=%s',
                               self.client_address, path)
                self._reply(403, b'{"error":"forbidden"}')
                return
        elif self.secret and token_header and token_header != self.secret:
            # Secret выставлен, но хост шлёт другой/пустой — не режем,
            # если require_secret=False (хост мог зарегистрировать webhook
            # без нашего secret).
            logger.debug('[webhook] чужой/пустой secret, continue path=%s',
                         path)

        try:
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b'{}'
            update = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as error:
            logger.warning('[webhook] bad body: %s', error)
            self._reply(400, b'{"error":"bad json"}')
            return

        if not isinstance(update, dict):
            self._reply(400, b'{"error":"not object"}')
            return

        bot_id = ''
        m = _BOT_ID_RE.search(path)
        if m:
            bot_id = m.group(1)

        submit = self.submit
        handled = bool(submit and submit(bot_id, update, path))
        if not handled:
            logger.warning('[webhook] не удалось сопоставить апдейт path=%s',
                           path)
            # 200 — Telegram не должен ретраить вечно из-за нашего маппинга.
            self._reply(200, b'{"ok":false,"reason":"no worker"}')
            return
        self._reply(200, b'{"ok":true}')


class WebhookServer:
    """HTTP-сервер вебхука; start() неблокирующий (daemon-поток)."""

    def __init__(self, port: int, secret: str, submit: SubmitFn,
                 require_secret: bool = False):
        self.port = port
        self.secret = secret
        self.submit = submit
        self.require_secret = require_secret
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        # staticmethod: функция в class dict иначе привязывается как метод
        # и при self.submit(...) получает лишний первый аргумент.
        handler = type(
            '_BoundHandler',
            (_Handler,),
            {
                'secret': self.secret,
                'require_secret': self.require_secret,
                'submit': staticmethod(self.submit),
            },
        )
        self._httpd = ThreadingHTTPServer(('0.0.0.0', self.port), handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name='tg-webhook',
            daemon=True,
        )
        self._thread.start()
        mode = 'secret' if self.require_secret else 'open (host webhook)'
        logger.info('[webhook] слушаю 0.0.0.0:%d (%s)', self.port, mode)

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None


def path_token(path: str) -> str:
    m = _TOKEN_RE.search(path)
    return m.group(1) if m else ''
