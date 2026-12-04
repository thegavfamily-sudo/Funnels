# ============================================================================
# chat.py — чат «Чат-бот» (таблица chat_messages)
#
# Входящие: handlers.handle_message вызывает log_incoming_async — каждое
# сообщение пользователя (и его заявка текстом) попадает в chat_messages
# (direction='in') фоном, откуда его видит вкладка «Чат-бот» в приложении.
#
# Автоответы (настройки чата — funnel.data['chat'], их правит лист
# со шестерёнки во вкладке «Чат-бот»):
#   enabled         — мастер-переключатель автоответов;
#   offlineEnabled / offlineText / hoursStart / hoursEnd — текст вне
#                     рабочего окна (шлётся, пока мы не отвечали последними);
#   greeting        — приветствие при первом сообщении пользователя.
# Автоответ ставится в очередь direction='out', status='pending',
# auto=true — отправляет существующий воркер исходящих.
#
# Исходящие: оператор отвечает в приложении — строка уходит со
# status='pending'; воркер (run_worker, отдельный поток в main.py)
# отправляет её токеном бота этой воронки и помечает sent / failed.
# 403 (бот заблокирован) → плюс ставим funnel_users.blocked, как
# делает broadcast.py.
# ============================================================================

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Optional

import config
from shard_pool import ShardPool
from storage import Storage
from telegram_api import TelegramAPI

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0       # как часто смотрим очередь pending
_BATCH = 20              # сколько строк исходящих за один цикл
MAX_429_RETRIES = 3
MAX_TEXT = 4000          # лимит Telegram на текст сообщения (~4096)


def _now() -> datetime:
    """Текущий момент — точка подмены в тестах."""
    return datetime.now()


def log_incoming(ctx: Any, user_id: Any, text: str) -> None:
    """Сообщение пользователя → chat_messages ('in') + автоответ бота.

    Автоответ по настройкам чата (см. шапку файла) уходит в очередь
    pending — отправит воркер. Ошибки записи не должны ломать
    обработку сообщения: всё в try/except с логом.
    """
    clean = str(text or '').strip()
    if not clean or not user_id:
        return
    client = ctx.storage.client
    filters = {
        'funnel_id': f'eq.{ctx.funnel_id}',
        'user_id': f'eq.{user_id}',
    }

    # История диалога (новые сверху): пусто → первое сообщение,
    # направление последнего — отвечали ли мы последними.
    try:
        history = client.select(
            'chat_messages',
            columns='direction',
            filters=filters,
            order='created_at.desc',
            page_size=1,
        )
    except Exception as error:  # noqa: BLE001
        logger.error('[chat] история %s/%s: %s',
                     ctx.funnel_id, user_id, error)
        history = []
    is_first = not history
    last_direction = str(history[0].get('direction') or '') if history else ''

    try:
        client.upsert('chat_messages', [{
            'id': uuid.uuid4().hex,
            'funnel_id': str(ctx.funnel_id),
            'user_id': str(user_id),
            'direction': 'in',
            'text': clean[:MAX_TEXT],
            'status': 'sent',
        }])
    except Exception as error:  # noqa: BLE001
        logger.error('[chat] входящее от %s не записано: %s', user_id, error)
        return

    auto_text = _auto_reply_text(
        ctx, is_first=is_first, last_direction=last_direction)
    if not auto_text:
        return
    try:
        client.upsert('chat_messages', [{
            'id': uuid.uuid4().hex,
            'funnel_id': str(ctx.funnel_id),
            'user_id': str(user_id),
            'direction': 'out',
            'text': auto_text[:MAX_TEXT],
            'status': 'pending',
            'auto': True,
        }])
        logger.info('[chat] автоответ для %s: %s', user_id, auto_text[:60])
    except Exception as error:  # noqa: BLE001
        logger.error('[chat] автоответ не поставлен в очередь: %s', error)


# ---------------------------------------------------------------------------
# Фоновая запись входящих: бот отвечает СРАЗУ, история пишется в фоне.
# Шард по user_id: сообщения одного пользователя пишутся по порядку,
# пользователи между собой параллельны. log_incoming остаётся
# синхронным — его зовут тесты и воркер.
# ---------------------------------------------------------------------------

_inbox_pool: Optional[ShardPool] = None
_inbox_lock = threading.Lock()


def log_incoming_async(ctx: Any, user_id: Any, text: str) -> None:
    """Поставить запись входящего в фон — не блокирует ответ бота."""
    global _inbox_pool
    if not str(text or '').strip() or not user_id:
        return
    with _inbox_lock:
        if _inbox_pool is None:
            _inbox_pool = ShardPool('chat-inbox', config.CHAT_POOL_SIZE)
    _inbox_pool.submit(user_id, lambda c=ctx, u=user_id, t=text:
                       log_incoming(c, u, t))


def _auto_reply_text(ctx: Any, *, is_first: bool,
                     last_direction: str) -> str:
    """Текст автоответа по настройкам чата; '' — не отвечаем."""
    cfg = ctx.storage.get_chat_cfg(ctx.funnel_id)
    if not isinstance(cfg, dict) or not cfg.get('enabled'):
        return ''

    # Вне часов: текст шлём, только если мы не отвечали последними
    # (иначе один входящий → одна автописьма, без спама).
    offline = str(cfg.get('offlineText') or '').strip()
    if (cfg.get('offlineEnabled') and offline
            and _outside_hours(cfg) and last_direction != 'out'):
        return offline

    # Приветствие — только на самое первое сообщение диалога.
    greeting = str(cfg.get('greeting') or '').strip()
    if is_first and greeting:
        return greeting
    return ''


def _parse_hhmm(value: Any) -> Optional[tuple[int, int]]:
    text = str(value or '').strip()
    m = re.fullmatch(r'(\d{1,2}):(\d{2})', text)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def _outside_hours(cfg: dict, now: Optional[datetime] = None) -> bool:
    """True — сейчас не в рабочем окне hoursStart..hoursEnd.

    Окно через полночь (22:00–09:00) поддерживается. Часы не заданы
    или нулевые — считаем, что «вне часов» нет.
    """
    start = _parse_hhmm(cfg.get('hoursStart'))
    end = _parse_hhmm(cfg.get('hoursEnd'))
    if start is None or end is None or start == end:
        return False
    moment = now if now is not None else _now()
    minutes = moment.hour * 60 + moment.minute
    s = start[0] * 60 + start[1]
    e = end[0] * 60 + end[1]
    if s < e:
        return not (s <= minutes < e)
    return not (minutes >= s or minutes < e)


# ---------------------------------------------------------------------------
# Воркер исходящих (ответы оператора из приложения)
# ---------------------------------------------------------------------------

def run_worker(storage: Storage) -> None:
    """Запускается в отдельном потоке из main.py."""
    logger.info('[chat] воркер исходящих запущен (опрос каждые %.1f сек)',
                POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[chat] ошибка цикла: %s', error)
        time.sleep(POLL_SECONDS)


def _tick(storage: Storage) -> None:
    client = storage.client
    rows = client.select(
        'chat_messages',
        columns='id,funnel_id,user_id,text',
        filters={'status': 'eq.pending'},
        order='created_at.asc',
        page_size=_BATCH,
    )
    if not rows:
        return
    tokens = {
        str(f.get('id') or ''): str(f.get('token') or '').strip()
        for f in client.select('funnels', columns='id,token')
    }
    for row in rows:
        _deliver(client, tokens, row)


def _deliver(client: Any, tokens: dict, row: dict) -> None:
    mid = str(row.get('id') or '')
    fid = str(row.get('funnel_id') or '')
    uid = str(row.get('user_id') or '')
    text = str(row.get('text') or '').strip()[:MAX_TEXT]

    # Claim: статус всё ещё pending (защита от параллельных воркеров).
    claimed = client.patch(
        'chat_messages',
        {'status': 'sending'},
        filters={'id': f'eq.{mid}', 'status': 'eq.pending'},
    )
    if not claimed:
        return

    token = tokens.get(fid, '')
    if not token or not text:
        client.patch('chat_messages', {'status': 'failed'},
                     filters={'id': f'eq.{mid}'})
        return

    outcome = _send_text(TelegramAPI(token), uid, text)
    if outcome == 'blocked':
        try:
            client.patch('funnel_users', {'blocked': True},
                         filters={'funnel_id': f'eq.{fid}',
                                  'user_id': f'eq.{uid}'})
        except Exception as error:  # noqa: BLE001
            logger.error('[chat] blocked %s/%s: %s', fid, uid, error)
        client.patch('chat_messages', {'status': 'failed'},
                     filters={'id': f'eq.{mid}'})
        return

    status = 'sent' if outcome == 'ok' else 'failed'
    client.patch('chat_messages', {'status': status},
                 filters={'id': f'eq.{mid}'})


def _send_text(tg: TelegramAPI, chat_id: str, text: str) -> str:
    """→ 'ok' | 'blocked' | 'fail'. Повтор по 429, как в broadcast."""
    payload = {'chat_id': chat_id, 'text': text}
    for _attempt in range(MAX_429_RETRIES + 1):
        result = tg.send_request('sendMessage', payload)
        if result.get('ok'):
            return 'ok'
        code = result.get('error_code')
        desc = str(result.get('description') or '')
        if code == 429 or 'Too Many Requests' in desc:
            retry = int((result.get('parameters') or {}).get('retry_after')
                        or 5)
            time.sleep(retry + 1)
            continue
        if code == 403 or desc.startswith('Forbidden'):
            return 'blocked'
        logger.warning('[chat] chat=%s: %s', chat_id, desc)
        return 'fail'
    return 'fail'
