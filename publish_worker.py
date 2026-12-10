# ============================================================================
# publish_worker.py — публикация постов по расписанию (модуль pub_*)
#
# Фоновый поток (запускается из main.py рядом с broadcast):
#   1) scheduled → queued для pub_post_targets с подошедшим сроком;
#   2) claim queued → publishing (защита от параллельных воркеров);
#   3) отправка в канал: Telegram Bot API (токен и handle из pub_channels);
#   4) published (+ external_post_id) | failed (+ error, attempts).
#
# Контент: pub_posts (body, media.url, media.inline_keyboard). Медиа —
# URL или Telegram file_id через sendPhoto/sendVideo (Bot API принимает
# оба: file_id приходит, когда файл лежит в канале-хранилище);
# инлайн-клавиатура — reply_markup.
# ============================================================================

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Optional

from storage import Storage, iso_now
from telegram_api import TelegramAPI

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
MAX_ATTEMPTS = 3


def _inline_reply_markup(media: Any) -> Optional[str]:
    """Инлайн-клавиатура поста (JSON вида шага) → reply_markup Bot API.

    В канал принимается только inline-клавиатура; кнопки шага
    {text, type, value} приводим к {text, url | callback_data}.
    """
    if not isinstance(media, dict):
        return None
    raw = str(media.get('inline_keyboard') or '').strip()
    if not raw:
        return None
    try:
        rows = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(rows, list):
        return None

    keyboard: list[list[dict]] = []
    for row in rows:
        if not isinstance(row, list):
            continue
        out_row: list[dict] = []
        for btn in row:
            if not isinstance(btn, dict):
                continue
            text = str(btn.get('text') or '').strip()
            if not text:
                continue
            btype = str(btn.get('type') or 'callback').strip().lower()
            if btype == 'url':
                url = str(btn.get('value') or '').strip() or 'https://t.me'
                out_row.append({'text': text, 'url': url})
            else:
                data = str(btn.get('value') or btn.get('command') or text)
                out_row.append({'text': text, 'callback_data': data[:64]})
        if out_row:
            keyboard.append(out_row)
    if not keyboard:
        return None
    return json.dumps({'inline_keyboard': keyboard}, ensure_ascii=False)


def run_worker(storage: Storage) -> None:
    """Запускается в отдельном потоке из main.py."""
    logger.info('[publish] воркер запущен (опрос каждые %.0f сек)',
                POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[publish] ошибка цикла: %s', error)
        time.sleep(POLL_SECONDS)


def _parse_ts(value: Any) -> Optional[datetime]:
    text = str(value or '').strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _promote_due(client: Any) -> None:
    """scheduled → queued для публикаций, у которых подошло время."""
    for row in client.select(
        'pub_post_targets',
        columns='id,scheduled_at,attempts',
        filters={'status': 'eq.scheduled'},
    ):
        due = _parse_ts(row.get('scheduled_at'))
        if due is None:
            continue
        now = datetime.now(due.tzinfo) if due.tzinfo else datetime.now()
        if due > now:
            continue
        client.patch(
            'pub_post_targets',
            {'status': 'queued', 'updated_at': iso_now()},
            filters={'id': f"eq.{row['id']}", 'status': 'eq.scheduled'},
        )


def _tick(storage: Storage) -> None:
    client = storage.client
    _promote_due(client)

    row = client.select_one(
        'pub_post_targets',
        filters={'status': 'eq.queued'},
        order='scheduled_at.asc',
    )
    if not row:
        return

    # Claim: только если статус всё ещё queued.
    attempts = int(row.get('attempts') or 0)
    claimed = client.patch(
        'pub_post_targets',
        {
            'status': 'publishing',
            'attempts': attempts + 1,
            'updated_at': iso_now(),
        },
        filters={'id': f"eq.{row['id']}", 'status': 'eq.queued'},
    )
    if not claimed:
        return

    try:
        _publish(client, row)
    except Exception as error:  # noqa: BLE001
        logger.error('[publish] %s: сбой — %s', row.get('id'), error)
        _fail(client, row, str(error), attempts + 1)


def _fail(client: Any, row: dict, error: str, attempts: int) -> None:
    status = 'failed' if attempts >= MAX_ATTEMPTS else 'queued'
    if status == 'queued':
        # Небольшая задержка перед повтором: сдвигаем время на 60 сек.
        client.patch(
            'pub_post_targets',
            {
                'status': 'queued',
                'error': error[:500],
                'updated_at': iso_now(),
            },
            filters={'id': f"eq.{row['id']}"},
        )
        return
    client.patch(
        'pub_post_targets',
        {
            'status': 'failed',
            'error': error[:500],
            'updated_at': iso_now(),
        },
        filters={'id': f"eq.{row['id']}"},
    )
    logger.warning('[publish] %s: failed — %s', row.get('id'), error)


def _publish(client: Any, row: dict) -> None:
    target_id = str(row.get('id') or '')
    post_id = str(row.get('post_id') or '')
    channel_id = str(row.get('channel_id') or '')

    post = client.select_one('pub_posts', filters={'id': f'eq.{post_id}'})
    if not post:
        raise RuntimeError(f'Пост {post_id} не найден')

    channel = client.select_one(
        'pub_channels', filters={'id': f'eq.{channel_id}'})
    if not channel:
        raise RuntimeError(f'Канал {channel_id} не найден')

    kind = ''
    platform = client.select_one(
        'pub_platforms',
        columns='kind',
        filters={'id': f"eq.{channel.get('platform_id') or ''}"},
    )
    if platform:
        kind = str(platform.get('kind') or 'telegram')

    body = str(post.get('body') or '')
    title = str(post.get('title') or '')
    # Заголовок — только для себя; в канал уходит body (+ caption медиа).
    text = body if body else title
    media = post.get('media') or {}
    media_url = ''
    media_type = ''
    if isinstance(media, dict):
        media_url = str(media.get('url') or '')
        media_type = str(media.get('type') or 'photo')
    # Инлайн-клавиатура поста (если задана в форме) — уходит с сообщением.
    reply_markup = _inline_reply_markup(media)

    if kind and kind != 'telegram':
        raise RuntimeError(f'Площадка «{kind}» пока не поддерживается')

    token = str(channel.get('token') or '').strip()
    handle = str(channel.get('handle') or '').strip()
    if not token or not handle:
        raise RuntimeError('У канала нет токена или handle')

    # chat_id: числовый id или @username.
    chat_id: Any = int(handle) if handle.lstrip('-').isdigit() else handle

    tg = TelegramAPI(token)
    external_id = ''

    if media_url and media_type in ('photo', 'image', ''):
        payload = {'chat_id': chat_id, 'photo': media_url}
        if text:
            payload['caption'] = text
            payload['parse_mode'] = 'HTML'
        if reply_markup:
            payload['reply_markup'] = reply_markup
        result = tg.send_request('sendPhoto', payload)
        if not result.get('ok'):
            raise RuntimeError(str(result.get('description') or 'sendPhoto'))
        external_id = str((result.get('result') or {}).get('message_id') or '')
    elif media_url and media_type in ('video',):
        payload = {'chat_id': chat_id, 'video': media_url}
        if text:
            payload['caption'] = text
            payload['parse_mode'] = 'HTML'
        if reply_markup:
            payload['reply_markup'] = reply_markup
        result = tg.send_request('sendVideo', payload)
        if not result.get('ok'):
            raise RuntimeError(str(result.get('description') or 'sendVideo'))
        external_id = str((result.get('result') or {}).get('message_id') or '')
    else:
        if not text:
            raise RuntimeError('Пустой пост: нет текста и медиа')
        message_id = tg.send_message(
            chat_id,
            text,
            {'reply_markup': reply_markup} if reply_markup else None,
        )
        if message_id is None:
            raise RuntimeError('sendMessage не прошёл')
        external_id = str(message_id)

    client.patch(
        'pub_post_targets',
        {
            'status': 'published',
            'external_post_id': external_id,
            'error': '',
            'published_at': iso_now(),
            'updated_at': iso_now(),
        },
        filters={'id': f'eq.{target_id}'},
    )
    logger.info('[publish] %s: опубликовано (msg=%s)', target_id, external_id)
