# ============================================================================
# multichat.py — Мультичат: входящие в mc_*, исходящие из приложения
#
# Вход: handle_message бота → capture_inbound (диалог + сообщение).
# Исход: воркер берёт mc_messages status=pending → отправляет в Telegram
#        токеном канала (mc_channels) → sent | failed.
# ИИ: диалог status=ai → воркер сам отвечает (ai-proxy, section=chat);
#        метка [[MANAGER]] → перевод на живого оператора (status=open).
#
# Связка канала: mc_channels.external_id = bot_id (extract_bot_id_from_token)
# или token совпадает. Если канала нет — создаём автоматически (telegram).
# ============================================================================

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

import requests

import config
from storage import Storage, extract_bot_id_from_token
from telegram_api import TelegramAPI

logger = logging.getLogger(__name__)

# Fallback-опрос: основной путь — wake() сразу после записи в mc_*.
POLL_SECONDS = 0.5
_wake = threading.Event()
# Диалоги, по которым ИИ уже запущен (защита от двойного старта).
_ai_inflight: set[str] = set()
_ai_lock = threading.Lock()

# Метка в ответе LLM: ИИ понял, что нужен живой менеджер.
_MANAGER_TAG = '[[MANAGER]]'


def wake() -> None:
    """Разбудить воркер сразу (без ожидания POLL_SECONDS)."""
    _wake.set()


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
        # /start и кнопка «Старт» — служебный вход, в чат оператора не пишем.
        low = text.lower()
        if low == 'старт' or low == 'start' or low.startswith('/start'):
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

        msg_id = _new_id('mm_')
        client.upsert('mc_messages', [{
            'id': msg_id,
            'dialog_id': dialog_id,
            'text': text[:4000],
            'from_me': False,
            'status': 'received',
            'external_id': str(message.get('message_id') or ''),
            'error': '',
            'created_at': _iso_now(),
        }])

        # Статус: new остаётся new; ai/open/closed — не трогаем
        # (иначе сломаем режим автоответа ИИ).
        cur = str(dialog.get('status') or '')
        new_status = 'new' if cur == 'new' else (cur or 'open')
        client.patch(
            'mc_dialogs',
            {
                'preview': text[:200],
                'unread': int(dialog.get('unread') or 0) + 1,
                'status': new_status,
                'updated_at': _iso_now(),
            },
            filters={'id': f'eq.{dialog_id}'},
        )
        # Сразу будим воркер + мгновенный ИИ, если диалог в режиме ai.
        wake()
        if new_status == 'ai':
            _spawn_ai(client, dialog, {
                'id': msg_id,
                'dialog_id': dialog_id,
                'text': text[:4000],
            })
    except Exception as error:  # noqa: BLE001
        logger.warning('[multichat] inbound: %s', error)


def _spawn_ai(client: Any, dialog: dict, inbound: dict) -> None:
    """Запустить ответ ИИ в отдельном потоке (не блокирует отправку)."""
    dialog_id = str(dialog.get('id') or '')
    if not dialog_id:
        return
    with _ai_lock:
        if dialog_id in _ai_inflight:
            return
        _ai_inflight.add(dialog_id)

    def _run() -> None:
        try:
            _ai_reply_one(client, dialog, inbound)
        except Exception as error:  # noqa: BLE001
            logger.warning('[multichat] ai thread: %s', error)
        finally:
            with _ai_lock:
                _ai_inflight.discard(dialog_id)
            wake()

    threading.Thread(target=_run, name=f'mc-ai-{dialog_id}',
                     daemon=True).start()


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
    logger.info('[multichat] воркер запущен (wake + опрос %.1f сек)',
                POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[multichat] ошибка цикла: %s', error)
        # Ждём wake() или короткий fallback-таймаут.
        _wake.wait(POLL_SECONDS)
        _wake.clear()


def _tick(storage: Storage) -> None:
    client = storage.client
    # 1) Исходящие — приоритет, не ждут ИИ.
    rows = client.select(
        'mc_messages',
        filters={'status': 'eq.pending', 'from_me': 'eq.true'},
        order='created_at.asc',
        page_size=20,
    )
    for row in rows:
        _send_one(client, row)

    # 2) ИИ — claim + отдельный поток, чтобы LLM не блокировал отправку.
    try:
        _ai_tick(client)
    except Exception as error:  # noqa: BLE001
        logger.warning('[multichat] ai tick: %s', error)


def _ai_tick(client: Any) -> None:
    dialogs = client.select(
        'mc_dialogs',
        filters={'status': 'eq.ai'},
        page_size=20,
    )
    for dialog in dialogs:
        dialog_id = str(dialog.get('id') or '')
        if not dialog_id:
            continue
        with _ai_lock:
            if dialog_id in _ai_inflight:
                continue
        # Последнее сообщение диалога.
        latest = client.select_one(
            'mc_messages',
            filters={'dialog_id': f'eq.{dialog_id}'},
            order='created_at.desc',
        )
        if not latest:
            continue
        if latest.get('from_me') in (True, 'true'):
            continue  # уже ответили
        # Только свежее входящее; ai_busy/ai_done/ai_error не трогаем.
        if str(latest.get('status') or '') != 'received':
            continue
        _spawn_ai(client, dialog, latest)


def _ai_history(client: Any, dialog_id: str, limit: int = 30) -> list[dict]:
    rows = client.select(
        'mc_messages',
        filters={'dialog_id': f'eq.{dialog_id}'},
        order='created_at.desc',
        page_size=limit,
    )
    rows.reverse()
    out: list[dict] = []
    for m in rows:
        text = str(m.get('text') or '').strip()
        if not text:
            continue
        role = 'assistant' if m.get('from_me') in (True, 'true') else 'user'
        out.append({'role': role, 'content': text})
    return out


def _call_ai_proxy(messages: list[dict], system: str = '') -> str:
    """Вызов edge-функции ai-proxy (section=chat). Возвращает текст ответа.

    system — промпт конкретного диалога (mc_dialogs.ai_prompt);
    пусто → общий промпт из настроек ИИ чата.
    """
    url = config.SUPABASE_URL.rstrip('/') + '/functions/v1/ai-proxy'
    headers = {
        'apikey': config.SUPABASE_SERVICE_KEY,
        'Authorization': f'Bearer {config.SUPABASE_SERVICE_KEY}',
        'Content-Type': 'application/json',
    }
    body: dict = {'section': 'chat', 'messages': messages}
    if system.strip():
        body['system'] = system.strip()
    resp = requests.post(
        url,
        json=body,
        headers=headers,
        timeout=90,
    )
    data = resp.json() if resp.content else {}
    if resp.status_code >= 400 or data.get('error'):
        raise RuntimeError(str(data.get('error') or f'HTTP {resp.status_code}'))
    choices = data.get('choices') or []
    if not choices:
        raise RuntimeError('Пустой ответ ИИ')
    first = choices[0]
    msg = first.get('message') or {}
    content = msg.get('content') or first.get('text') or ''
    return str(content).strip()


def _ai_reply_one(client: Any, dialog: dict, inbound: dict) -> None:
    """Сгенерировать ответ ИИ и вставить pending-сообщение (или перевод)."""
    msg_id = str(inbound.get('id') or '')
    dialog_id = str(dialog.get('id') or '')
    if not msg_id or not dialog_id:
        return

    # Claim: received → ai_busy (защита от двойного ответа).
    claimed = client.patch(
        'mc_messages',
        {'status': 'ai_busy', 'updated_at': _iso_now()},
        filters={'id': f'eq.{msg_id}', 'status': 'eq.received'},
    )
    if not claimed:
        return

    try:
        history = _ai_history(client, dialog_id)
        if not history:
            raise RuntimeError('Пустая история')
        # Промпт группы источников: mc_channels.ai_prompt_id → mc_ai_prompts;
        # пусто → общий section=chat из настроек.
        channel_id = str(dialog.get('channel_id') or '')
        channel_prompt = ''
        if channel_id:
            channel = client.select_one(
                'mc_channels',
                filters={'id': f'eq.{channel_id}'},
            )
            if channel:
                prompt_id = str(channel.get('ai_prompt_id') or '').strip()
                if prompt_id:
                    prof = client.select_one(
                        'mc_ai_prompts',
                        filters={'id': f'eq.{prompt_id}'},
                    )
                    if prof:
                        channel_prompt = str(prof.get('prompt') or '')
        messages = [
            {
                'role': 'system',
                'content':
                    'Ты — оператор поддержки в мессенджере. '
                    'Отвечай на языке собеседника, коротко и по делу.',
            },
            *history,
        ]
        reply = _call_ai_proxy(messages, system=channel_prompt)
        if not reply:
            raise RuntimeError('Пустой ответ ИИ')

        handoff = reply.startswith(_MANAGER_TAG)
        if handoff:
            reply = reply[len(_MANAGER_TAG):].strip()

        now = _iso_now()
        # Ответ клиенту — pending → существующая отправка воркером.
        if reply:
            pending_id = _new_id('mm_')
            client.upsert('mc_messages', [{
                'id': pending_id,
                'dialog_id': dialog_id,
                'text': reply[:4000],
                'from_me': True,
                'status': 'pending',
                'external_id': '',
                'error': '',
                'created_at': now,
            }])
            client.patch(
                'mc_dialogs',
                {'preview': reply[:200], 'updated_at': now},
                filters={'id': f'eq.{dialog_id}'},
            )
            # Отправить сразу, не ждать следующего тика воркера.
            try:
                pending = client.select_one(
                    'mc_messages',
                    filters={'id': f'eq.{pending_id}'},
                )
                if pending:
                    _send_one(client, pending)
            except Exception as send_error:  # noqa: BLE001
                logger.warning('[multichat] ai send: %s', send_error)
                wake()

        if handoff:
            # ИИ понял, что нужен живой → снимаем автоответ.
            client.patch(
                'mc_dialogs',
                {'status': 'open', 'updated_at': now},
                filters={'id': f'eq.{dialog_id}'},
            )
            logger.info('[multichat] %s: перевод на менеджера', dialog_id)

        client.patch(
            'mc_messages',
            {'status': 'ai_done', 'error': '', 'updated_at': now},
            filters={'id': f'eq.{msg_id}'},
        )
        logger.info('[multichat] ai reply dialog=%s', dialog_id)
    except Exception as error:  # noqa: BLE001
        logger.warning('[multichat] ai %s: %s', msg_id, error)
        client.patch(
            'mc_messages',
            {
                'status': 'ai_error',
                'error': str(error)[:500],
                'updated_at': _iso_now(),
            },
            filters={'id': f'eq.{msg_id}'},
        )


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
        raw = tg.send_request('sendMessage', {
            'chat_id': chat,
            'text': text,
            'parse_mode': 'HTML',
        })
        if not raw.get('ok'):
            desc = str(raw.get('description') or raw.get('error')
                      or raw or 'unknown')
            raise RuntimeError(f'Telegram: {desc}')
        result = ((raw.get('result') or {}).get('message_id'))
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
        wake()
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
        wake()
