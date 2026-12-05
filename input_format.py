# ============================================================================
# input_format.py — форматы ввода input-шагов: значения, валидация, клавиатуры.
#
# Зеркало lib/bot/input_formats.dart. Формат хранится в data шага:
#   input_format  — ключ формата ('' / 'text' = старое поведение);
#   input_options — варианты для choice/multi (через запятую/перенос строки);
#   input_error   — своё сообщение об ошибке валидации (опционально).
# ============================================================================

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlparse

FORMAT_LABELS: dict[str, str] = {
    'text': 'Текст',
    'number': 'Число',
    'email': 'Email',
    'phone': 'Телефон',
    'url': 'Ссылка',
    'date': 'Дата',
    'choice': 'Выбор (кнопки)',
    'multi': 'Несколько вариантов',
    'photo': 'Фото',
    'document': 'Документ',
    'voice': 'Голосовое',
    'audio': 'Аудио',
    'video': 'Видео',
    'video_note': 'Кружок',
    'sticker': 'Стикер',
    'animation': 'GIF',
    'contact': 'Контакт',
    'location': 'Геолокация',
    'poll': 'Опрос',
    'webapp': 'Данные Mini App',
}

MEDIA_FORMATS = {'photo', 'document', 'voice', 'audio', 'video',
                 'video_note', 'sticker', 'animation'}

CHOICE_FORMATS = {'choice', 'multi'}

# Ключи медиа в message Bot API → формат ввода.
MEDIA_MESSAGE_KEYS: dict[str, str] = {
    'photo': 'photo',
    'document': 'document',
    'voice': 'voice',
    'audio': 'audio',
    'video': 'video',
    'video_note': 'video_note',
    'sticker': 'sticker',
    'animation': 'animation',
}


def normalize_input_format(raw: Any) -> str:
    """Пусто/неизвестно → 'text' (старое поведение воронок)."""
    value = str(raw or '').strip().lower()
    return value if value in FORMAT_LABELS else 'text'


def parse_input_options(raw: Any) -> list[str]:
    """Варианты ответа: строки через запятую и/или переводы строк."""
    return [p.strip() for p in re.split(r'[\n,]', str(raw or ''))
            if p.strip()]


def input_error_message(fmt: str, custom: Optional[str] = None,
                        received: Optional[str] = None) -> str:
    if custom and str(custom).strip():
        return str(custom).strip()
    # Прислали объект не того типа — подсказываем ожидаемый формат.
    if received and received != fmt and (
            received in MEDIA_FORMATS
            or received in ('contact', 'location', 'poll')):
        return f'Ожидается {FORMAT_LABELS.get(fmt, fmt).lower()}'
    errors = {
        'text': 'Некорректный ввод',
        'number': 'Ожидается число',
        'email': 'Некорректный email',
        'phone': 'Некорректный номер телефона',
        'url': 'Некорректная ссылка',
        'date': 'Дата в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД',
        'choice': 'Выберите один из вариантов кнопкой',
        'multi': 'Отмечайте варианты кнопками',
        'contact': 'Нажмите кнопку отправки контакта',
        'location': 'Нажмите кнопку отправки геолокации',
        'poll': 'Отправьте свой опрос кнопкой ниже',
        'webapp': 'Откройте форму и отправьте данные',
    }
    if fmt in MEDIA_FORMATS:
        return f'Ожидается {FORMAT_LABELS.get(fmt, fmt).lower()}'
    return errors.get(fmt, 'Некорректный ввод')


def validate_input_value(fmt: str, text: str,
                         options: Optional[list[str]] = None,
                         custom_error: Optional[str] = None) -> Optional[str]:
    """None — ок; строка — текст ошибки валидации."""
    value = str(text or '').strip()
    options = options or []

    def err(f: str) -> str:
        return input_error_message(f, custom_error)

    if fmt == 'text':
        return None if value else err('text')
    if fmt == 'number':
        normalized = value.replace(' ', '').replace(',', '.')
        try:
            float(normalized)
            return None if normalized else err('number')
        except ValueError:
            return err('number')
    if fmt == 'email':
        return None if re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value) \
            else err('email')
    if fmt == 'phone':
        digits = re.sub(r'[^\d+]', '', value)
        return None if re.fullmatch(r'\+?\d{10,15}', digits) else err('phone')
    if fmt == 'url':
        try:
            parsed = urlparse(value)
            return None if parsed.scheme in ('http', 'https') and parsed.netloc \
                else err('url')
        except Exception:  # noqa: BLE001
            return err('url')
    if fmt == 'date':
        return None if _is_valid_date(value) else err('date')
    if fmt == 'choice':
        if not options:
            return None if value else err('choice')
        lowered = value.lower()
        return None if any(o.lower() == lowered for o in options) \
            else err('choice')
    if fmt == 'multi':
        return err('multi')
    if fmt in MEDIA_FORMATS or fmt in ('contact', 'location', 'poll', 'webapp'):
        return err(fmt)
    return None if value else err('text')


def _is_valid_date(value: str) -> bool:
    for pattern, order in ((r'^(\d{1,2})\.(\d{1,2})\.(\d{4})$', 'dmy'),
                           (r'^(\d{4})-(\d{1,2})-(\d{1,2})$', 'ymd')):
        m = re.match(pattern, value.strip())
        if not m:
            continue
        a, b, c = (int(g) for g in m.groups())
        try:
            if order == 'dmy':
                datetime(c, b, a)
            else:
                datetime(a, b, c)
            return True
        except ValueError:
            return False
    return False


def reply_markup(fmt: str, options: list[str]) -> Optional[dict]:
    """Авто-reply-клавиатура формата ввода (None — клавиатура не нужна)."""
    if fmt == 'choice' and options:
        return {'keyboard': [[{'text': o}] for o in options],
                'resize_keyboard': True}
    if fmt == 'contact':
        return {'keyboard': [[{'text': '📱 Отправить контакт',
                               'request_contact': True}]],
                'resize_keyboard': True}
    if fmt == 'location':
        return {'keyboard': [[{'text': '📍 Отправить геолокацию',
                               'request_location': True}]],
                'resize_keyboard': True}
    if fmt == 'poll':
        return {'keyboard': [[{'text': '📊 Отправить опрос',
                               'request_poll': {'type': 'regular'}}]],
                'resize_keyboard': True}
    return None


def build_multi_keyboard(options: list[str],
                         selected: set[int]) -> dict:
    """Inline-клавиатура множественного выбора: msel_<i> + msel_done."""
    rows = [[{'text': f"{'✅' if i in selected else '☑️'} {opt}",
              'callback_data': f'msel_{i}'}]
            for i, opt in enumerate(options)]
    rows.append([{'text': '✅ Готово', 'callback_data': 'msel_done'}])
    return {'inline_keyboard': rows}


def save_value_for_media(media_type: str, media: dict) -> str:
    """Медиа-ответ → JSON-строка для колонки пользователя."""
    payload: dict[str, Any] = {
        'type': media_type,
        'file_id': media.get('file_id') or '',
        'file_unique_id': media.get('file_unique_id') or '',
    }
    for key in ('file_name', 'mime_type', 'duration', 'width', 'height'):
        if media.get(key) is not None:
            payload[key] = media[key]
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))


def parse_stored_media(raw: Any) -> list[dict]:
    """Сохранённый медиа-ответ (JSON-строка) → список items с file_id.

    Один файл: {type, file_id, …}; альбом: {type, items: [{type, file_id}, …]}.
    Не медиа / битый JSON → [].
    """
    if not isinstance(raw, str):
        return []
    text = raw.strip()
    if not text.startswith('{'):
        return []
    try:
        payload = json.loads(text)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    items: list[dict] = []
    if isinstance(payload.get('items'), list):
        for entry in payload['items']:
            if isinstance(entry, dict) and entry.get('file_id'):
                item = dict(entry)
                item.setdefault('type', payload.get('type') or '')
                items.append(item)
    elif payload.get('file_id'):
        item = dict(payload)
        item.setdefault('type', '')
        items.append(item)
    return [i for i in items if i.get('type') in MEDIA_FORMATS]


def media_label(items: list[dict]) -> str:
    """Человеческая подпись для текста уведомления вместо JSON/file_id."""
    if not items:
        return ''
    if len(items) == 1:
        name = str(items[0].get('file_name') or '').strip()
        if name:
            return name
        kind = str(items[0].get('type') or '')
        return FORMAT_LABELS.get(kind, kind).lower()
    return f'{len(items)} файлов'


def save_value_for_poll(poll: dict) -> str:
    """Опрос пользователя → JSON-строка {question, options}."""
    options = [o.get('text') or ''
               for o in ((poll.get('options') or {}).get('options') or [])]
    payload = {
        'question': poll.get('question') or '',
        'options': options,
        'is_anonymous': bool(poll.get('is_anonymous', True)),
        'type': poll.get('type') or 'regular',
    }
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
