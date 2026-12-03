# ============================================================================
# send_block.py — секция «Отправить» шага воронки
#
# Настройки — плоские ключи send_* в data шага (их пишет редактор шага).
# Срабатывает при каждом проходе шага: ответ на форму, кнопка, авто-переход
# (точки вызова — handlers.py/steps.py). Повторный проход отправляет ещё раз —
# намеренно, без дедупликации; сделка в CRM и так не дублируется (id
# детерминированный, upsert).
#
# Назначения (можно комбинировать):
#   Telegram текущему чату   — send_tg + send_tg_mode='current';
#   Telegram выбранным людям — send_tg_mode='users' + send_tg_users:
#       строка в broadcasts (status=queued) отправит воркер broadcast.py;
#       message.resolve_tags=True — {теги} резолвятся у каждого получателя;
#   Telegram-уведомления     — send_tg + send_notify (CSV): копия шаблона
#       с {тегами} ЗАПОЛНИВШЕГО ШАГ уходит admin:<account_id> /
#       staff:<staff_id> / chat_id / @username (резолв в _resolve_notify_target);
#       send_tg_mode='none' — клиенту не отправляем, только уведомления;
#   CRM — upsert в crm_deals (deal_{funnel}_{user}: повторный проход
#       обновляет ту же карточку); решение — send_crm_solution,
#       иначе первое solution_ids воронки;
#   API — POST наружу, {теги} подставляются внутри строк JSON-тела.
#
# Каждое назначение в своём try/except: сбой одного не роняет остальные
# и не ломает переход пользователя дальше.
# ============================================================================

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import requests

import users
from storage import BotContext, iso_now

logger = logging.getLogger(__name__)

_API_TIMEOUT = 10


def run_step_send(ctx: BotContext, chat_id, user_id: Any, step) -> None:
    """Отправить назначения секции «Отправить» после прохождения шага."""
    if step is None:
        return
    if step.send_tg and str(step.send_tg_text or '').strip():
        try:
            _send_telegram(ctx, chat_id, user_id, step)
        except Exception as error:  # noqa: BLE001
            logger.error('[send] telegram шаг %s: %s', step.number, error)
    if step.send_crm:
        try:
            _upsert_crm_deal(ctx, user_id, step)
        except Exception as error:  # noqa: BLE001
            logger.error('[send] crm шаг %s: %s', step.number, error)
    if step.send_api and step.send_api_url:
        try:
            _post_api(ctx, user_id, step)
        except Exception as error:  # noqa: BLE001
            logger.error('[send] api шаг %s: %s', step.number, error)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _send_telegram(ctx: BotContext, chat_id, user_id: Any, step) -> None:
    text = str(step.send_tg_text or '').strip()
    if not text:
        return
    if step.send_tg_mode == 'users':
        targets = [uid for uid in step.send_tg_users if uid]
        if targets:
            _enqueue_broadcast(ctx, text, targets, step)
    elif step.send_tg_mode != 'none':
        if user_id and chat_id is not None:
            resolved = users.replace_tags_in_text(ctx, text, user_id)
            ctx.tg.send_message(chat_id, resolved)
    # Копия о клиенте — сотрудникам/админу/чатам (send_notify).
    if step.send_notify:
        _send_notifications(ctx, text, user_id, step)


def _send_notifications(ctx: BotContext, text: str, user_id: Any, step) -> None:
    """send_notify: {теги} по заполнившему шаг, отправка каждому получателю.

    Сбой одного (403 — не писал боту, нет в группе) не роняет остальных.
    """
    resolved = users.replace_tags_in_text(ctx, text, user_id) if user_id \
        else text
    client = ctx.storage.client
    for token in step.send_notify:
        target = _resolve_notify_target(client, token)
        if not target:
            logger.warning(
                '[send] уведомление %s: нет Telegram ID (профиль пуст или '
                'сотрудник не указан) — шаг %s', token, step.number)
            continue
        try:
            ctx.tg.send_message(target, resolved)
        except Exception as error:  # noqa: BLE001
            logger.warning('[send] уведомление → %s (шаг %s): %s',
                           target, step.number, error)


def _resolve_notify_target(client: Any, token: str) -> str:
    """Токен send_notify → chat_id для TelegramAPI ('' — не удалось)."""
    token = str(token or '').strip()
    if not token:
        return ''
    if token.startswith('admin:'):
        account_id = token[len('admin:'):].strip()
        if not account_id:
            return ''
        row = client.select_one('accounts', columns='id,data',
                                filters={'id': f'eq.{account_id}'})
        data = (row or {}).get('data') or {}
        return str(data.get('telegram_id') or '').strip()
    if token.startswith('staff:'):
        staff_id = token[len('staff:'):].strip()
        if not staff_id:
            return ''
        row = client.select_one('staff_users',
                                columns='id,telegram_id,is_active',
                                filters={'id': f'eq.{staff_id}'})
        if not row or not (row.get('is_active', True)
                           in (True, 'true', 'TRUE')):
            return ''
        return str(row.get('telegram_id') or '').strip()
    return token  # числовой chat_id или @username


def _enqueue_broadcast(ctx: BotContext, text: str, targets: list[str],
                       step) -> None:
    """Строка в broadcasts: разошлёт воркер broadcast.py с {тегами} юзеров."""
    row = {
        'id': f'bc_step_{uuid.uuid4().hex[:12]}',
        'funnel_id': ctx.funnel_id,
        'name': f'Шаг {step.number}',
        'message': {'type': 'text', 'text': text, 'resolve_tags': True},
        'status': 'queued',
        'total': 0,
        'sent': 0,
        'failed': 0,
        'target_user_ids': targets,
        'updated_at': iso_now(),
    }
    ctx.storage.client.upsert('broadcasts', [row])


# ---------------------------------------------------------------------------
# CRM — сделка crm_deals
# ---------------------------------------------------------------------------

def _upsert_crm_deal(ctx: BotContext, user_id: Any, step) -> None:
    if not user_id:
        return
    client = ctx.storage.client
    funnel = client.select_one('funnels', columns='id,data',
                               filters={'id': f'eq.{ctx.funnel_id}'})
    data = (funnel or {}).get('data') or {}
    ids = [part.strip()
           for part in str(data.get('solution_ids') or '').split(',')
           if part.strip()]
    # Выбранное в редакторе решение; чужой/пустой id → первое (как раньше).
    solution_id = (step.send_crm_solution or '').strip()
    if solution_id not in ids:
        solution_id = ids[0] if ids else ''
    if not solution_id:
        logger.warning('[send] crm: у воронки %s нет solution_ids — '
                       'сделка не создана', ctx.funnel_id)
        return

    title_tpl = str(step.send_crm_title or '').strip() or '{first_name}'
    title = str(users.replace_tags_in_text(ctx, title_tpl, user_id) or '').strip()
    if not title:
        title = f'Заявка {user_id}'

    user_row = ctx.storage.get_user(ctx.funnel_id, user_id) or {}
    deal_data = dict(user_row.get('data') or {})
    deal_data.update({
        'user_id': str(user_id),
        'funnel_id': ctx.funnel_id,
        'step': step.number,
    })
    # Детерминированный id: повторный проход обновляет карточку, не плодит дубли.
    client.upsert('crm_deals', [{
        'id': f'deal_{ctx.funnel_id}_{user_id}',
        'solution_id': solution_id,
        'stage_id': step.send_crm_stage,
        'title': title,
        'price': 0,
        'position': 0,
        'data': deal_data,
    }])


# ---------------------------------------------------------------------------
# API — POST наружу
# ---------------------------------------------------------------------------

def _post_api(ctx: BotContext, user_id: Any, step) -> None:
    url = str(step.send_api_url or '').strip()
    if not url.lower().startswith(('http://', 'https://')):
        logger.error('[send] api: неверный URL «%s» (шаг %s)',
                     url, step.number)
        return
    body = str(step.send_api_body or '').strip() or '{}'
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    if isinstance(payload, (dict, list)):
        filled = _fill_tags(ctx, payload, user_id)
        resp = requests.post(url, json=filled, timeout=_API_TIMEOUT)
    else:
        # Не JSON — шаблон как есть, отправляем текстом (content-type json).
        text = users.replace_tags_in_text(ctx, body, user_id) if user_id \
            else body
        resp = requests.post(
            url, data=text.encode('utf-8'),
            headers={'Content-Type': 'application/json; charset=utf-8'},
            timeout=_API_TIMEOUT)
    resp.raise_for_status()


def _fill_tags(ctx: BotContext, node: Any, user_id: Any) -> Any:
    """{теги} внутри строк JSON-тела → значения (рекурсивно по дереву)."""
    if isinstance(node, str):
        return users.replace_tags_in_text(ctx, node, user_id) if user_id \
            else node
    if isinstance(node, list):
        return [_fill_tags(ctx, item, user_id) for item in node]
    if isinstance(node, dict):
        return {key: _fill_tags(ctx, value, user_id)
                for key, value in node.items()}
    return node
