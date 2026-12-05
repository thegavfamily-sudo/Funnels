# ============================================================================
# send_block.py — секция «Отправить» шага воронки
#
# Настройки — плоские ключи send_* в data шага (их пишет редактор шага).
# Две фазы: простые шаги — при ПОКАЗЕ (steps.send_step_message /
# update_step_message, on_show=True), input/dice/poll/quiz — после ответа
# (точки вызова handlers.py/steps.py). Повторный проход отправляет ещё раз —
# намеренно, без дедупликации; сделка в CRM и так не дублируется (id
# детерминированный, upsert).
#
# Назначения (можно комбинировать):
#   Telegram выбранным получателям — send_tg + send_notify (CSV): шаблон
#       с {тегами} заполнившего шаг уходит admin:<account_id> /
#       staff:<staff_id> / chat_id / @username (резолв в
#       _resolve_notify_target); отправка каждому по одному, сбой одного
#       (403) не роняет остальных;
#       КЛИЕНТУ / подписчику воронки НЕ отправляем — ни при каком режиме;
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
import re
from typing import Any

import requests

import input_format
import users
from storage import BotContext

logger = logging.getLogger(__name__)

_API_TIMEOUT = 10

# Тип медиа → (метод Bot API, поле payload). file_id уходит как есть.
_MEDIA_SEND: dict[str, tuple[str, str]] = {
    'photo': ('sendPhoto', 'photo'),
    'document': ('sendDocument', 'document'),
    'video': ('sendVideo', 'video'),
    'audio': ('sendAudio', 'audio'),
    'voice': ('sendVoice', 'voice'),
    'video_note': ('sendVideoNote', 'video_note'),
    'animation': ('sendAnimation', 'animation'),
    'sticker': ('sendSticker', 'sticker'),
}


def run_step_send(ctx: BotContext, chat_id, user_id: Any, step,
                  on_show: bool = False) -> None:
    """Отправить назначения секции «Отправить» для шага.

    Две фазы, чтобы уведомление уходило с ЛЮБОГО шага и без дублей:
      on_show=True  — шаг показан (send_step_message/update_step_message);
                      шлём всё, кроме input/dice/poll/quiz (им нужен
                      ответ пользователя, теги ещё не собраны);
      on_show=False — выход с шага (переход/ответ); простым шагам
                      здесь нечего слать — они уже отправлены при показе.
    chat_id — текущий чат пользователя; в Telegram НЕ используется:
    клиенту/подписчику блок не отправляет (только send_notify).
    """
    if step is None:
        return
    completes_input = step.type in ('input', 'dice', 'poll', 'quiz',
                                    'payment')
    if on_show == completes_input:
        return
    if step.send_tg and str(step.send_tg_text or '').strip():
        msr = str(getattr(step, 'send_messenger', 'tg') or 'tg').strip().lower()
        try:
            if msr == 'max':
                _send_max(ctx, user_id, step)
            elif msr == 'vk':
                _send_vk(ctx, user_id, step)
            else:
                _send_telegram(ctx, user_id, step)
        except Exception as error:  # noqa: BLE001
            logger.error('[send] %s шаг %s: %s', msr, step.number, error)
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

def _send_telegram(ctx: BotContext, user_id: Any, step) -> None:
    """Шаблон → выбранным получателям (send_notify); клиенту не шлём."""
    text = str(step.send_tg_text or '').strip()
    if not text:
        return
    if step.send_notify:
        _send_notifications(ctx, text, user_id, step, 'tg')


def _send_notifications(ctx: BotContext, text: str, user_id: Any, step,
                        messenger: str = 'tg') -> None:
    """send_notify: {теги} по заполнившему шаг, отправка каждому получателю.

    Сбой одного (403 — не писал боту, нет в группе) не роняет остальных.
    Медиа-ответы (input photo/document/…): в Telegram-уведомление файл
    уходит РЕАЛЬНЫМ (sendPhoto/sendDocument по file_id), в тексте — подпись
    вместо JSON. MAX/VK file_id не принимают — только подпись в тексте.
    """
    media_items: list[dict] = []
    resolved = text
    if user_id:
        # Медиа-теги: в Telegram — файл отдельно, в тексте подпись;
        # в MAX/VK file_id не принимаем — только подпись.
        template, found = _extract_media_tags(ctx, text, user_id)
        resolved = users.replace_tags_in_text(ctx, template, user_id)
        if messenger == 'tg':
            media_items = found
    client = ctx.storage.client
    for token in step.send_notify:
        target = _resolve_notify_target(client, token, messenger)
        if not target:
            logger.warning(
                '[send] уведомление %s: нет Telegram ID (профиль пуст или '
                'сотрудник не указан) — шаг %s', token, step.number)
            continue
        try:
            if messenger == 'tg' and media_items:
                if resolved.strip():
                    ctx.tg.send_message(target, resolved)
                for item in media_items:
                    _send_tg_media(ctx, target, item, step)
            else:
                ctx.tg.send_message(target, resolved)
        except Exception as error:  # noqa: BLE001
            logger.warning('[send] уведомление → %s (шаг %s): %s',
                           target, step.number, error)


def _extract_media_tags(ctx: BotContext, text: str,
                        user_id: Any) -> tuple[str, list[dict]]:
    """Медиа-теги в шаблоне → подпись в тексте + список файлов.

    Тег, чьё значение — JSON из save_value_for_media (или альбом items),
    заменяется на file_name/«фото»; файлы уходят отдельно (sendPhoto и т.п.).
    Остальные теги не трогаем — их позже раскроет replace_tags_in_text.
    """
    try:
        tags = users.get_all_user_tags(ctx, user_id)
    except Exception:  # noqa: BLE001
        return text, []
    result = text
    media_items: list[dict] = []
    for name, value in tags.items():
        pattern = r'\{' + re.escape(str(name)) + r'\}'
        if not re.search(pattern, result, re.IGNORECASE):
            continue
        items = input_format.parse_stored_media(value)
        if not items:
            continue
        media_items.extend(items)
        label = input_format.media_label(items)
        result = re.sub(pattern, lambda _m, l=label: l, result,
                        flags=re.IGNORECASE)
    return result, media_items


def _send_tg_media(ctx: BotContext, target: str, item: dict, step) -> None:
    """Один файл по file_id → получателю; сбой логируется, шаг не падает."""
    kind = str(item.get('type') or '')
    file_id = str(item.get('file_id') or '')
    method_field = _MEDIA_SEND.get(kind)
    if not method_field or not file_id:
        return
    method, field = method_field
    payload: dict[str, Any] = {'chat_id': target, field: file_id}
    result = ctx.tg.send_request(method, payload)
    if not (isinstance(result, dict) and result.get('ok')):
        logger.warning(
            '[send] медиа %s → %s (шаг %s): %s', kind, target, step.number,
            (result or {}).get('description') if isinstance(result, dict)
            else result)


def _resolve_notify_target(client: Any, token: str,
                           messenger: str = 'tg') -> str:
    """Токен send_notify → chat_id для мессенджера ('' — не удалось).

    messenger: 'tg' | 'max' | 'vk' — admin:/staff: резолвятся по
    accounts.data.{telegram_id,max_id,vk_id} / staff_users.{…}.
    """
    token = str(token or '').strip()
    if not token:
        return ''
    id_key = {'max': 'max_id', 'vk': 'vk_id'}.get(messenger, 'telegram_id')
    if token.startswith('admin:'):
        account_id = token[len('admin:'):].strip()
        if not account_id:
            return ''
        row = client.select_one('accounts', columns='id,data',
                                filters={'id': f'eq.{account_id}'})
        data = (row or {}).get('data') or {}
        return str(data.get(id_key) or '').strip()
    if token.startswith('staff:'):
        staff_id = token[len('staff:'):].strip()
        if not staff_id:
            return ''
        row = client.select_one('staff_users',
                                columns=f'id,{id_key},is_active',
                                filters={'id': f'eq.{staff_id}'})
        if not row or not (row.get('is_active', True)
                           in (True, 'true', 'TRUE')):
            return ''
        return str(row.get(id_key) or '').strip()
    return token  # числовой chat_id или @username


# ---------------------------------------------------------------------------
# MAX / ВКонтакте — те же send_tg_text + send_notify (ID/чаты мессенджера)
# ---------------------------------------------------------------------------

def _send_max(ctx: BotContext, user_id: Any, step) -> None:
    """Отправка в MAX: POST botapi.max.ru, токен из config.MAX_TOKEN."""
    text = str(step.send_tg_text or '').strip()
    if not text:
        return
    if not step.send_notify:
        logger.warning('[send] max: получатели не заданы — шаг %s',
                       step.number)
        return
    import config
    if not config.MAX_TOKEN:
        logger.error('[send] max: MAX_TOKEN не задан — шаг %s', step.number)
        return
    resolved = users.replace_tags_in_text(ctx, text, user_id) if user_id \
        else text
    client = ctx.storage.client
    for token in step.send_notify:
        target = _resolve_notify_target(client, token, 'max')
        if not target:
            logger.warning('[send] max: у %s нет MAX ID — шаг %s',
                           token, step.number)
            continue
        try:
            resp = requests.post(
                'https://botapi.max.ru/bot/v1/messages',
                params={'token': config.MAX_TOKEN},
                json={'chatIds': [target], 'text': resolved},
                timeout=_API_TIMEOUT)
            resp.raise_for_status()
        except Exception as error:  # noqa: BLE001
            logger.warning('[send] max → %s (шаг %s): %s',
                           target, step.number, error)


def _send_vk(ctx: BotContext, user_id: Any, step) -> None:
    """Отправка ВК: messages.send, токен из config.VK_TOKEN."""
    text = str(step.send_tg_text or '').strip()
    if not text:
        return
    if not step.send_notify:
        logger.warning('[send] vk: получатели не заданы — шаг %s',
                       step.number)
        return
    import config
    if not config.VK_TOKEN:
        logger.error('[send] vk: VK_TOKEN не задан — шаг %s', step.number)
        return
    resolved = users.replace_tags_in_text(ctx, text, user_id) if user_id \
        else text
    import random
    client = ctx.storage.client
    for token in step.send_notify:
        target = _resolve_notify_target(client, token, 'vk')
        if not target:
            logger.warning('[send] vk: у %s нет ВК ID — шаг %s',
                           token, step.number)
            continue
        try:
            resp = requests.post(
                'https://api.vk.com/method/messages.send',
                data={
                    'access_token': config.VK_TOKEN,
                    'peer_id': target,
                    'message': resolved,
                    'random_id': random.randint(1, 2**31),
                    'v': config.VK_API_VERSION,
                },
                timeout=_API_TIMEOUT)
            body = resp.json()
            if 'error' in body:
                raise RuntimeError(body['error'].get('error_msg', 'vk error'))
        except Exception as error:  # noqa: BLE001
            logger.warning('[send] vk → %s (шаг %s): %s',
                           target, step.number, error)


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
