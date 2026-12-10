# ============================================================================
# ai_plan_worker.py — авто-планы ИИ (pub_ai_plans, уровень 3)
#
# Фоновый поток (main.py): включённые планы канала → в нужный день/время
# генерируют пост (ai-proxy) и ставят цель в pub_post_targets —
# publish_worker публикует как обычно.
#
# Дедупликация: last_run = YYYY-MM-DD (день, для которого уже создан пост).
# Действие: text | textWithPhoto | photo (photo — если есть канал-хранилище).
# ============================================================================

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import config
from storage import iso_now

logger = logging.getLogger(__name__)

POLL_SECONDS = 30.0
# За сколько минут до времени плана генерировать (дать publish_worker срок).
LEAD_MINUTES = 2


def run_worker(storage: Any) -> None:
    logger.info('[ai-plan] воркер запущен (опрос %.0f сек)', POLL_SECONDS)
    while True:
        try:
            _tick(storage)
        except Exception as error:  # noqa: BLE001
            logger.error('[ai-plan] ошибка цикла: %s', error)
        time.sleep(POLL_SECONDS)


def _client(storage: Any) -> Any:
    # publish_worker использует storage как клиент Supabase.
    return storage


def _tick(storage: Any) -> None:
    client = _client(storage)
    now = datetime.now(timezone.utc)
    today = now.strftime('%Y-%m-%d')
    # Окно: планы, чьё время (минус lead) уже наступило сегодня.
    now_minutes = now.hour * 60 + now.minute
    weekday = now.isoweekday()  # 1=Пн … 7=Вс

    plans = client.select(
        'pub_ai_plans',
        columns='id,channel_id,enabled,weekdays,time,action,prompt,last_run',
        filters={'enabled': 'eq.true'},
    ) or []

    for plan in plans:
        try:
            _maybe_run(client, plan, today, weekday, now_minutes)
        except Exception as error:  # noqa: BLE001
            logger.error(
                '[ai-plan] план %s: %s',
                plan.get('id'), error,
            )


def _maybe_run(
    client: Any,
    plan: dict,
    today: str,
    weekday: int,
    now_minutes: int,
) -> None:
    if str(plan.get('last_run') or '') == today:
        return

    weekdays_raw = str(plan.get('weekdays') or '1,2,3,4,5,6,7')
    try:
        weekdays = {int(x.strip()) for x in weekdays_raw.split(',') if x.strip()}
    except ValueError:
        weekdays = {1, 2, 3, 4, 5, 6, 7}
    if weekday not in weekdays:
        return

    time_str = str(plan.get('time') or '10:00').strip()
    try:
        hh, mm = time_str.split(':')
        plan_minutes = int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        plan_minutes = 10 * 60

    # Генерируем за LEAD_MINUTES до времени; если опоздали — всё равно
    # сегодня (окно до конца дня), чтобы пост не потеряться.
    due = plan_minutes - LEAD_MINUTES
    if now_minutes < due:
        return

    channel_id = str(plan.get('channel_id') or '')
    prompt = str(plan.get('prompt') or '').strip()
    action = str(plan.get('action') or 'text')
    if not channel_id or not prompt:
        return

    logger.info(
        '[ai-plan] генерация: plan=%s channel=%s action=%s',
        plan.get('id'), channel_id, action,
    )

    body = _ai_text(prompt)
    if not body:
        raise RuntimeError('ИИ не вернул текст')

    media: dict[str, Any] = {'type': 'text'}
    if action in ('textWithPhoto', 'photo'):
        file_id = _ai_photo_file_id(client, channel_id, prompt if action == 'photo' else body)
        if file_id:
            media = {'type': 'photo', 'url': file_id}

    # Время публикации: плановое время сегодня (если уже прошло — через минуту).
    hh, mm = time_str.split(':') if ':' in time_str else ('10', '00')
    publish_at = datetime.now(timezone.utc).replace(
        hour=int(hh), minute=int(mm), second=0, microsecond=0,
    )
    if publish_at <= datetime.now(timezone.utc):
        publish_at = datetime.now(timezone.utc) + timedelta(minutes=1)

    post_rows = client.upsert('pub_posts', [{
        'id': _new_id('ap_'),
        'title': '',
        'body': body,
        'media': media,
        'status': 'ready',
        'updated_at': iso_now(),
    }])
    # upsert возвращает список? supabase_client.upsert → None; берём id иначе.
    post_id = _insert_post(client, body, media)
    if not post_id:
        raise RuntimeError('Не удалось создать пост')

    _insert_target(client, post_id, channel_id, publish_at)

    client.upsert('pub_ai_plans', [{
        'id': plan.get('id'),
        'channel_id': channel_id,
        'enabled': True,
        'weekdays': str(plan.get('weekdays') or '1,2,3,4,5,6,7'),
        'time': time_str,
        'action': action,
        'prompt': prompt,
        'last_run': today,
        'updated_at': iso_now(),
    }])
    logger.info('[ai-plan] готово: post=%s → %s', post_id, publish_at.isoformat())


def _insert_post(client: Any, body: str, media: dict) -> str:
    post_id = _new_id('ap_')
    row = {
        'id': post_id,
        'title': '',
        'body': body,
        'media': media,
        'status': 'ready',
        'updated_at': iso_now(),
    }
    # Supabase REST insert через upsert с on_conflict=id.
    if hasattr(client, 'upsert'):
        client.upsert('pub_posts', [row])
    return post_id


def _insert_target(client: Any, post_id: str, channel_id: str,
                   publish_at: datetime) -> None:
    target = {
        'id': _new_id('at_'),
        'post_id': post_id,
        'channel_id': channel_id,
        'scheduled_at': publish_at.isoformat(),
        'status': 'scheduled',
        'attempts': 0,
        'error': '',
        'external_post_id': '',
        'updated_at': iso_now(),
    }
    client.upsert('pub_post_targets', [target])


def _new_id(prefix: str) -> str:
    import uuid
    return f'{prefix}{uuid.uuid4().hex[:16]}'


def _ai_text(prompt: str) -> str:
    import requests
    url = config.SUPABASE_URL.rstrip('/') + '/functions/v1/ai-proxy'
    headers = {
        'apikey': config.SUPABASE_SERVICE_KEY,
        'Authorization': f'Bearer {config.SUPABASE_SERVICE_KEY}',
        'Content-Type': 'application/json',
    }
    system = (
        'Ты — редактор Telegram-канала. Напиши пост на русском '
        'по промпту пользователя: первая строка цепляет, дальше '
        'короткий читабельный текст без канцелярита и без '
        'хэштегов-мусора. Только текст поста, без кавычек '
        'и без пояснений.'
    )
    body = {
        'section': 'page',
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': prompt},
        ],
    }
    resp = requests.post(url, json=body, headers=headers, timeout=90)
    data = resp.json() if resp.content else {}
    if resp.status_code >= 400 or data.get('error'):
        raise RuntimeError(str(data.get('error') or f'HTTP {resp.status_code}'))
    choices = data.get('choices') or []
    if not choices:
        raise RuntimeError('Пустой ответ ИИ')
    first = choices[0]
    msg = first.get('message') or {}
    return str(msg.get('content') or first.get('text') or '').strip()


def _ai_photo_file_id(client: Any, channel_id: str, image_prompt: str) -> str:
    """Картинка → Telegram file_id. Без хранилища — ''."""
    channel = client.select_one(
        'pub_channels',
        columns='token,storage_handle',
        filters={'id': f'eq.{channel_id}'},
    ) or {}
    token = str(channel.get('token') or '').strip()
    storage = str(channel.get('storage_handle') or '').strip()
    if not token or token == 'demo' or not storage:
        return ''

    import requests
    url = config.SUPABASE_URL.rstrip('/') + '/functions/v1/ai-proxy'
    headers = {
        'apikey': config.SUPABASE_SERVICE_KEY,
        'Authorization': f'Bearer {config.SUPABASE_SERVICE_KEY}',
        'Content-Type': 'application/json',
    }
    body = {
        'section': 'page',
        'action': 'image',
        'prompt': (
            f'Иллюстрация для Telegram-поста. {image_prompt}. '
            'Современный плоский стиль, без текста на картинке.'
        ),
        'size': '1024x1024',
    }
    resp = requests.post(url, json=body, headers=headers, timeout=120)
    data = resp.json() if resp.content else {}
    image_url = str(data.get('image') or '').strip()
    if not image_url.startswith('http'):
        return ''

    img = requests.get(image_url, timeout=120)
    if img.status_code != 200 or not img.content:
        return ''

    # multipart sendPhoto → file_id.
    upload_url = f'https://api.telegram.org/bot{token}/sendPhoto'
    up = requests.post(
        upload_url,
        data={'chat_id': storage, 'caption': 'ai'},
        files={'photo': ('ai_post.jpg', img.content, 'image/jpeg')},
        timeout=120,
    )
    if up.status_code >= 400:
        return ''
    result = (up.json() or {}).get('result') or {}
    return str(result.get('photo', [{}])[0].get('file_id') or '')
