# ============================================================================
# membership.py — состав аудитории: блокировки бота и отписки от канала
#
# - my_chat_member: пользователь заблокировал (kicked) / разблокировал бота
#   → funnel_users.blocked + data.blocked_at (метка времени для графика
#   «Заблокировали бота» в разделе «Статистика»);
# - chat_member: пользователь вышел (left/kicked) / вернулся в канал воронки
#   → funnel_users.data.unsubscribed (+ unsubscribed_at / resubscribed_at).
#
# chat_member Telegram отдаёт только при явном allowed_updates в getUpdates
# (main.py) и только если бот — админ канала. Апдейт приходит каждому
# боту-админу, поэтому фильтруем: пишем только свою воронку и только тот
# канал, что стоит в её шагах (поле channel у inline-клавиатуры).
# ============================================================================

from __future__ import annotations

import logging
from typing import Any, Optional

from storage import BotContext, iso_now

logger = logging.getLogger('membership')

# Статусы my_chat_member: kicked — пользователь заблокировал бота;
# member/administrator/creator — бот у него снова можно писать.
_BOT_BLOCKED_STATUSES = {'kicked'}
_BOT_OK_STATUSES = {'creator', 'administrator', 'member'}

# Статусы chat_member для человека в канале: left/kicked — ушёл.
_USER_LEFT_STATUSES = {'left', 'kicked'}
_USER_JOINED_STATUSES = {'creator', 'administrator', 'member'}


def funnel_channels(ctx: BotContext) -> set[str]:
    """Каналы, на которые проверяет подписку эта воронка (поле channel)."""
    channels: set[str] = set()
    prefix = f'{ctx.funnel_id}_'
    for key, step in ctx.storage.steps_cache.items():
        if not key.startswith(prefix):
            continue
        kb = step.inline_keyboard or {}
        channel = str(kb.get('channel') or '').strip()
        if channel:
            channels.add(channel)
    return channels


def chat_is_funnel_channel(chat: dict, channels: set[str]) -> bool:
    """chat_member-апдейт о канале — из канала этой воронки?"""
    if not channels or not chat:
        return False
    chat_id = str(chat.get('id') or '')
    username = str(chat.get('username') or '').strip().lstrip('@').lower()
    for channel in channels:
        if chat_id and channel == chat_id:
            return True
        if channel.startswith('@') and username and channel[1:].lower() == username:
            return True
    return False


def _patch_user(ctx: BotContext, user_id: Any, values: dict,
                data_updates: Optional[dict] = None) -> None:
    """Патч funnel_users (колонки + data) с обновлением кэша строки."""
    client = ctx.storage.client
    filters = {'funnel_id': f'eq.{ctx.funnel_id}', 'user_id': f'eq.{user_id}'}
    try:
        row = client.select_one('funnel_users', filters=filters)
    except Exception as error:  # noqa: BLE001
        logger.error('[membership] чтение %s/%s: %s',
                     ctx.funnel_id, user_id, error)
        return
    if not row:
        # Строки нет в этой воронке — пользователя здесь нет, нечего метить.
        return

    payload: dict[str, Any] = dict(values)
    if data_updates:
        data = dict(row.get('data') or {})
        data.update(data_updates)
        payload['data'] = data

    try:
        client.patch('funnel_users', payload, filters=filters)
    except Exception as error:  # noqa: BLE001
        logger.error('[membership] запись %s/%s: %s',
                     ctx.funnel_id, user_id, error)
        return

    row.update(payload)
    ctx.storage.put_user(ctx.funnel_id, user_id, row)


def handle_my_chat_member(ctx: BotContext, update: dict) -> None:
    """Пользователь заблокировал/разблокировал бота (личный чат)."""
    user_id = (update.get('from') or {}).get('id')
    new_status = str((update.get('new_chat_member') or {}).get('status') or '')
    if not user_id or not new_status:
        return

    if new_status in _BOT_BLOCKED_STATUSES:
        _patch_user(ctx, user_id, {'blocked': True},
                    {'blocked_at': iso_now()})
        logger.info('Бот %s: пользователь %s заблокировал бота',
                    ctx.bot_id, user_id)
        return

    if new_status in _BOT_OK_STATUSES:
        row = ctx.storage.get_user(ctx.funnel_id, user_id)
        if not row or not row.get('blocked'):
            return
        _patch_user(ctx, user_id, {'blocked': False})
        logger.info('Бот %s: пользователь %s разблокировал бота',
                    ctx.bot_id, user_id)


def handle_chat_member(ctx: BotContext, update: dict) -> None:
    """Пользователь вышел/вернулся в канал воронки → отметка отписки."""
    chat = update.get('chat') or {}
    user_id = (update.get('user') or {}).get('id')
    new_status = str((update.get('new_chat_member') or {}).get('status') or '')
    if not user_id or not new_status:
        return

    # Апдейт может прийти из канала, не относящегося к этой воронке.
    if not chat_is_funnel_channel(chat, funnel_channels(ctx)):
        return

    if new_status in _USER_LEFT_STATUSES:
        _patch_user(ctx, user_id, {},
                    {'unsubscribed': True, 'unsubscribed_at': iso_now()})
        logger.info('Воронка %s: пользователь %s отписался от канала',
                    ctx.funnel_id, user_id)
        return

    if new_status in _USER_JOINED_STATUSES:
        row = ctx.storage.get_user(ctx.funnel_id, user_id)
        if not row or not (row.get('data') or {}).get('unsubscribed'):
            return
        _patch_user(ctx, user_id, {},
                    {'unsubscribed': False, 'resubscribed_at': iso_now()})
        logger.info('Воронка %s: пользователь %s вернулся в канал',
                    ctx.funnel_id, user_id)
