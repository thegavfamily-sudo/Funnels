# ============================================================================
# broadcast.py — рассылка по подписчикам (funnel_users)
#
# Фоновый воркер (один поток в main.py): видит в таблице broadcasts запись
# со статусом queued → забирает её (claim в running) → отправляет сообщение
# всем подписчикам аудитории с паузой ~1/сек → пишет счётчики и статус done.
#
# Аудитория: funnel_users (blocked = false). Рассылка по конкретной воронке
# шлётся токеном её бота; «все боты» — каждый пользователь получает сообщение
# от бота своей воронки.
#
# Ошибки Telegram: 429 → ждём retry_after и повторяем; 403 (bot blocked) →
# помечаем юзера funnel_users.blocked, больше его не трогаем.
# ============================================================================

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from storage import Storage, iso_now
from telegram_api import TelegramAPI

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0        # как часто смотрим в таблицу broadcasts
RATE_DELAY = 1.0          # пауза между отправками (лимит Telegram ~30/сек)
MAX_429_RETRIES = 3
PROGRESS_EVERY = 10       # раз в N сообщений обновлять счётчики

_MEDIA_METHODS = {'photo': 'sendPhoto', 'video': 'sendVideo',
                  'document': 'sendDocument'}
_VIDEO_EXT = ('.mp4', '.mov', '.webm', '.mkv', '.m4v')


# ---------------------------------------------------------------------------
# Воркер
# ---------------------------------------------------------------------------

def run_worker(storage: Storage) -> None:
    """Запускается в отдельном потоке из main.py."""
    logger.info('[broadcast] воркер запущен (опрос каждые %.0f сек)',
                POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[broadcast] ошибка цикла: %s', error)
        time.sleep(POLL_SECONDS)


def _tick(storage: Storage) -> None:
    client = storage.client
    row = client.select_one(
        'broadcasts', filters={'status': 'eq.queued'},
        order='created_at.asc')
    if not row:
        return
    # Claim: успеваем только если статус всё ещё queued (защита от
    # параллельных воркеров).
    claimed = client.patch(
        'broadcasts',
        {'status': 'running', 'updated_at': iso_now()},
        filters={'id': f"eq.{row['id']}", 'status': 'eq.queued'})
    if not claimed:
        return
    logger.info('[broadcast] %s: старт', row.get('id'))
    try:
        _process(client, row)
    except Exception as error:  # noqa: BLE001
        logger.error('[broadcast] %s: сбой — %s', row.get('id'), error)
        client.patch(
            'broadcasts',
            {'status': 'failed', 'updated_at': iso_now()},
            filters={'id': f"eq.{row['id']}"},)


# ---------------------------------------------------------------------------
# Отправка
# ---------------------------------------------------------------------------

def _process(client: Any, row: dict) -> None:
    bid = str(row.get('id') or '')
    funnel_id = str(row.get('funnel_id') or '').strip()
    message = row.get('message') or {}

    funnels = client.select('funnels', columns='id,token')
    tokens = {str(f.get('id') or ''): str(f.get('token') or '').strip()
              for f in funnels}

    filters: dict[str, Any] = {'blocked': 'eq.false'}
    if funnel_id:
        filters['funnel_id'] = f'eq.{funnel_id}'
    users = client.select('funnel_users', columns='funnel_id,user_id',
                          filters=filters)
    # Только те, у кого есть токен бота (иначе отправить нечем).
    audience = [u for u in users if tokens.get(str(u.get('funnel_id') or ''))]
    total = len(audience)

    sent = failed = 0
    client.patch('broadcasts',
                 {'total': total, 'updated_at': iso_now()},
                 filters={'id': f'eq.{bid}'})

    tg_cache: dict[str, TelegramAPI] = {}
    for index, user in enumerate(audience, 1):
        fid = str(user.get('funnel_id') or '')
        uid = str(user.get('user_id') or '')
        tg = tg_cache.get(fid)
        if tg is None:
            tg = TelegramAPI(tokens[fid])
            tg_cache[fid] = tg

        result = _send_one(tg, uid, message)
        if result == 'ok':
            sent += 1
        else:
            failed += 1
            if result == 'blocked':
                try:
                    client.patch('funnel_users', {'blocked': True},
                                 filters={'funnel_id': f'eq.{fid}',
                                          'user_id': f'eq.{uid}'})
                except Exception:  # noqa: BLE001
                    pass

        if index % PROGRESS_EVERY == 0:
            client.patch('broadcasts',
                         {'sent': sent, 'failed': failed,
                          'updated_at': iso_now()},
                         filters={'id': f'eq.{bid}'})
        time.sleep(RATE_DELAY)

    client.patch('broadcasts',
                 {'status': 'done', 'total': total, 'sent': sent,
                  'failed': failed, 'updated_at': iso_now()},
                 filters={'id': f'eq.{bid}'})
    logger.info('[broadcast] %s: готово — отправлено %d, ошибок %d, '
                'всего %d', bid, sent, failed, total)


def _send_one(tg: TelegramAPI, chat_id: str, message: dict) -> str:
    """→ 'ok' | 'blocked' | 'fail'. Учёт 429/403 внутри."""
    method, payload = _build_payload(chat_id, message)
    if not method or not payload:
        return 'fail'
    for _attempt in range(MAX_429_RETRIES + 1):
        result = tg.send_request(method, payload)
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
        logger.warning('[broadcast] chat=%s: %s', chat_id, desc)
        return 'fail'
    return 'fail'


def _build_payload(chat_id: str, message: dict) -> tuple[Optional[str],
                                                          Optional[dict]]:
    mtype = str(message.get('type') or 'text')
    text = str(message.get('text') or '')
    buttons = message.get('buttons') or []

    keyboard = []
    for button in buttons:
        label = str(button.get('text') or '').strip()
        url = str(button.get('url') or '').strip()
        if label and url:
            keyboard.append([{'text': label, 'url': url}])
    reply_markup = {'inline_keyboard': keyboard} if keyboard else None

    if mtype == 'poll':
        poll = message.get('poll') or {}
        answers = [str(a).strip()
                   for a in (poll.get('answers') or [])
                   if str(a).strip()]
        if not answers:
            return None, None
        payload: dict[str, Any] = {
            'chat_id': chat_id,
            'question': str(poll.get('question') or text or 'Вопрос'),
            'options': answers,
            'is_anonymous': bool(poll.get('anonymous', True)),
            'allows_multiple_answers': bool(poll.get('multiple', False)),
        }
        return 'sendPoll', payload

    if mtype == 'media_group':
        urls = [str(u).strip()
                for u in (message.get('media_urls') or [])
                if str(u).strip()]
        if not urls:
            return None, None
        media = []
        for index, media_url in enumerate(urls):
            item: dict[str, Any] = {
                'type': 'video' if _is_video_url(media_url) else 'photo',
                'media': media_url,
            }
            if index == 0 and text:
                item['caption'] = text
                item['parse_mode'] = 'HTML'
            media.append(item)
        return 'sendMediaGroup', {'chat_id': chat_id, 'media': media}

    payload = {'chat_id': chat_id, 'parse_mode': 'HTML'}
    if mtype in _MEDIA_METHODS:
        media_url = str(message.get('media_url') or '').strip()
        if not media_url:
            return None, None
        payload[_MEDIA_PAYLOAD_FIELD[mtype]] = media_url
        payload['caption'] = text
    else:
        if not text.strip():
            return None, None
        payload['text'] = text
    if reply_markup:
        payload['reply_markup'] = reply_markup
    return _MEDIA_METHODS.get(mtype, 'sendMessage'), payload


_MEDIA_PAYLOAD_FIELD = {'photo': 'photo', 'video': 'video',
                        'document': 'document'}


def _is_video_url(url: str) -> bool:
    low = url.lower().split('?')[0]
    return any(low.endswith(ext) for ext in _VIDEO_EXT)
