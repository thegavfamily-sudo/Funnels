# ============================================================================
# multichat.py — Мультичат: входящие в mc_*, исходящие из приложения
#
# Вход: handle_message бота → capture_inbound (диалог + сообщение).
# Исход: воркер берёт mc_messages status=pending → отправляет в Telegram
#        токеном канала (mc_channels) → sent | failed.
#
# Связка канала: mc_channels.external_id = bot_id (extract_bot_id_from_token)
# или token совпадает. Если канала нет — создаём автоматически (telegram).
# ============================================================================

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from storage import Storage, extract_bot_id_from_token
from telegram_api import TelegramAPI

logger = logging.getLogger(__name__)

POLL_SECONDS = 3.0


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    import random
    import string
    alphabet = string.ascii_lowercase + string.digits
    return prefix + ''.join(random.choice(alphabet) for _ in range(12))


# ---------------------------------------------------------------------------
# Входящие (из handle_message)
# ---------------------------------------------------------------------------

def capture_inbound(storage: Storage, ctx: Any, message: dict) -> None:
    """Сохранить входящее сообщение пользователя в mc_dialogs/mc_messages.

    Вызывается из handlers.handle_message до логики воронки — любое
    личное сообщение попадает в Мультичат. Ошибки не роняют бота.
    """
    try:
        if not storage or not getattr(storage, 'client', None):
            return
        chat = message.get('chat') or {}
        if chat.get('type') != 'private':
            return
        text = str(message.get('text') or '').strip()
        if not text:
            return
        # Команды бота тоже пишем — оператор видит контекст.
        user = message.get('from') or {}
        chat_id = str(chat.get('id') or '')
        if not chat_id:
            return

        client = storage.client
        token = str(getattr(ctx, 'token', '') or '')
        bot_id = extract_bot_id_from_token(token) or str(
            getattr(ctx, 'bot_id', '') or '')

        channel = _ensure_channel(client, bot_id=bot_id, token=token,
                                  funnel_id=str(getattr(ctx, 'funnel_id', '') or ''))
        channel_id = str(channel.get('id') or '')

        name_parts = [
            str(user.get('first_name') or '').strip(),
            str(user.get('last_name') or '').strip(),
        ]
        name = ' '.join(p for p in name_parts if p).strip()
        if not name:
            name = str(user.get('username') or '') or f'ID {user.get("id", "")}'

        dialog = _ensure_dialog(
            client,
            channel_id=channel_id,
            chat_id=chat_id,
            name=name,
        )
        dialog_id = str(dialog.get('id') or '')

        client.upsert('mc_messages', [{
            'id': _new_id('mm_'),
            'dialog_id': dialog_id,
            'text': text[:4000],
            'from_me': False,
            'status': 'received',
            'external_id': str(message.get('message_id') or ''),
            'error': '',
            'created_at': _iso_now(),
        }])

        client.patch(
            'mc_dialogs',
            {
                'preview': text[:200],
                'unread': int(dialog.get('unread') or 0) + 1,
                'status': 'new' if str(dialog.get('status') or '') == 'new'
                          else str(dialog.get('status') or 'open'),
                'updated_at': _iso_now(),
            },
            filters={'id': f'eq.{dialog_id}'},
        )
    except Exception as error:  # noqa: BLE001
        logger.warning('[multichat] inbound: %s', error)


def _ensure_channel(client: Any, *, bot_id: str, token: str,
                    funnel_id: str) -> Optional[dict]:
    if bot_id:
        rows = client.select(
            'mc_channels',
            filters={'external_id': f'eq.{bot_id}'},
            page_size=1,
        )
        if rows:
            ch = rows[0]
            # Дополняем токен, если раньше создали без него.
            if token and not str(ch.get('token') or ''):
                client.patch('mc_channels', {'token': token},
                             filters={'id': f"eq.{ch['id']}"})
            return ch
    if token:
        rows = client.select(
            'mc_channels',
            filters={'token': f'eq.{token}'},
            page_size=1,
        )
        if rows:
            return rows[0]
    # Автосоздание канала для этого бота.
    channel_id = _new_id('mc_')
    name = f'Бот {bot_id or funnel_id or channel_id}'
    client.upsert('mc_channels', [{
        'id': channel_id,
        'kind': 'telegram',
        'name': name,
        'token': token,
        'external_id': bot_id,
        'status': 'active',
        'position': 0,
    }])
    return {
        'id': channel_id,
        'kind': 'telegram',
        'name': name,
        'token': token,
        'external_id': bot_id,
        'status': 'active',
    }


def _ensure_dialog(client: Any, *, channel_id: str, chat_id: str,
                   name: str) -> Optional[dict]:
    rows = client.select(
        'mc_dialogs',
        filters={
            'channel_id': f'eq.{channel_id}',
            'external_chat_id': f'eq.{chat_id}',
        },
        page_size=1,
    )
    if rows:
        return rows[0]
    dialog_id = _new_id('md_')
    client.upsert('mc_dialogs', [{
        'id': dialog_id,
        'channel_id': channel_id,
        'external_chat_id': chat_id,
        'name': name,
        'preview': '',
        'status': 'new',
        'unread': 0,
    }])
    return {
        'id': dialog_id,
        'channel_id': channel_id,
        'external_chat_id': chat_id,
        'name': name,
        'preview': '',
        'status': 'new',
        'unread': 0,
    }


# ---------------------------------------------------------------------------
# Исходящие (воркер)
# ---------------------------------------------------------------------------

def run_worker(storage: Storage) -> None:
    logger.info('[multichat] воркер запущен (опрос каждые %.0f сек)',
                POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[multichat] ошибка цикла: %s', error)
        time.sleep(POLL_SECONDS)


def _tick(storage: Storage) -> None:
    client = storage.client
    rows = client.select(
        'mc_messages',
        filters={'status': 'eq.pending', 'from_me': 'eq.true'},
        order='created_at.asc',
        page_size=20,
    )
    for row in rows:
        _send_one(client, row)


def _send_one(client: Any, row: dict) -> None:
    msg_id = str(row.get('id') or '')
    dialog_id = str(row.get('dialog_id') or '')
    text = str(row.get('text') or '').strip()
    if not text or not dialog_id:
        return

    # Claim: pending → sending (защита от двойной отправки).
    claimed = client.patch(
        'mc_messages',
        {'status': 'sending', 'updated_at': _iso_now()},
        filters={'id': f'eq.{msg_id}', 'status': 'eq.pending'},
    )
    if not claimed:
        return

    try:
        dialog = client.select_one(
            'mc_dialogs', filters={'id': f'eq.{dialog_id}'})
        if not dialog:
            raise RuntimeError(f'Диалог {dialog_id} не найден')
        channel = client.select_one(
            'mc_channels',
            filters={'id': f"eq.{dialog.get('channel_id') or ''}"})
        if not channel:
            raise RuntimeError('Канал не найден')
        token = str(channel.get('token') or '').strip()
        chat_id = str(dialog.get('external_chat_id') or '').strip()
        if not token or not chat_id:
            raise RuntimeError('Нет токена или chat_id')

        # chat_id обычно числовой.
        chat: Any = int(chat_id) if chat_id.lstrip('-').isdigit() else chat_id
        tg = TelegramAPI(token)
        result = tg.send_message(chat, text)
        if result is None:
            raise RuntimeError('sendMessage не прошёл')

        client.patch(
            'mc_messages',
            {
                'status': 'sent',
                'external_id': str(result),
                'error': '',
                'updated_at': _iso_now(),
            },
            filters={'id': f'eq.{msg_id}'},
        )
        client.patch(
            'mc_dialogs',
            {'preview': text[:200], 'updated_at': _iso_now()},
            filters={'id': f'eq.{dialog_id}'},
        )
        logger.info('[multichat] %s: отправлено', msg_id)
    except Exception as error:  # noqa: BLE001
        logger.warning('[multichat] %s: %s', msg_id, error)
        client.patch(
            'mc_messages',
            {
                'status': 'failed',
                'error': str(error)[:500],
                'updated_at': _iso_now(),
            },
            filters={'id': f'eq.{msg_id}'},
        )
