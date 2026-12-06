# ============================================================================
# handlers.py — handleMessage / handleCallbackQuery / handleCommand
#               contact / location / showFileId
#
# Порты из apps_script/БОТ_готовый.gs:
#   MessageHandler.handleMessage    :5882
#   handleCallbackQuery             :4583
#   MessageHandler.handleCommand    :6228
#   handleContact / handleLocation  :6142/:6181
#   showFileId                      :6056
# ============================================================================

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Optional

import config
import functions
import input_format
import keyboards
import multichat
import payments
import send_block
import steps
import subscription
import users
from keyboards import extract_callback_params
from steps import StepManager
from storage import BotContext

logger = logging.getLogger(__name__)


def _int_or_0(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(str(value))
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# showFileId (:6056) — показ file_id присланного юзером медиа
# ---------------------------------------------------------------------------

def show_file_id(ctx: BotContext, message: dict) -> None:
    try:
        chat_id = message['chat']['id']

        display_value = ''

        if message.get('photo'):
            photo = message['photo'][-1]
            file_id = photo.get('file_id', '')
            display_value = (f'<b>✅ Фото получено!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('video'):
            file_id = message['video'].get('file_id', '')
            display_value = (f'<b>✅ Видео получено!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('audio'):
            file_id = message['audio'].get('file_id', '')
            display_value = (f'<b>✅ Аудио получено!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('document'):
            file_id = message['document'].get('file_id', '')
            display_value = (f'<b>✅ Документ получен!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('voice'):
            file_id = message['voice'].get('file_id', '')
            display_value = (f'<b>✅ Голосовое сообщение получено!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('sticker'):
            file_id = message['sticker'].get('file_id', '')
            display_value = (f'<b>✅ Стикер получен!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('animation'):
            file_id = message['animation'].get('file_id', '')
            display_value = (f'<b>✅ GIF получен!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('video_note'):
            file_id = message['video_note'].get('file_id', '')
            display_value = (f'<b>✅ Видеосообщение получено!</b>\n\n'
                             f'<b>File ID:</b> <code>{file_id}</code>')
        elif message.get('dice'):
            dice = message['dice']
            dice_emoji = dice.get('emoji', '🎲')
            dice_value = dice.get('value', 0)

            if dice_emoji == '🎰':
                symbols = steps.get_slot_symbols(dice_value)
                if steps.are_all_symbols_same(symbols):
                    combo_number = steps.get_same_symbol_number(symbols)
                    display_value = (
                        f'<b>✅ Dice ({dice_emoji}) получен!</b>\n\n'
                        f'<b>Результат:</b> {symbols} (комбинация #{combo_number})\n'
                        f'<b>Значение:</b> {dice_value}')
                else:
                    display_value = (
                        f'<b>✅ Dice ({dice_emoji}) получен!</b>\n\n'
                        f'<b>Результат:</b> {symbols} (разные символы)\n'
                        f'<b>Значение:</b> {dice_value}')
            else:
                display_value = (
                    f'<b>✅ Dice ({dice_emoji}) получен!</b>\n\n'
                    f'<b>Значение:</b> {dice_value}')
        else:
            return

        ctx.tg.send_message(chat_id, display_value)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# input-шаг: валидация формата + сохранение любого ответа (input_format.py)
# ---------------------------------------------------------------------------

# Выбранные варианты multi-ввода: (funnel, user, step) → set индексов.
_multi_sel: dict[tuple, set[int]] = {}

# Буфер медиа-альбомов: media_group_id → {items, timer, step…}.
_album_buf: dict[str, dict] = {}


def _flush_album(group_id: str) -> None:
    """Таймер альбома: сохранить накопленные файлы и увести дальше."""
    entry = _album_buf.pop(group_id, None)
    if not entry:
        return
    try:
        ctx = entry['ctx']
        if users.get_user_state(ctx, entry['user_id']) != entry['step']:
            return  # пользователь уже ушёл — не трогаем
        step = StepManager.get_step_data(ctx, entry['step'])
        if not step or step.type != 'input':
            return
        if len(entry['items']) == 1:
            value = json.dumps(entry['items'][0], ensure_ascii=False,
                               separators=(',', ':'))
        else:
            value = json.dumps({'type': entry['kind'], 'items': entry['items']},
                               ensure_ascii=False, separators=(',', ':'))
        _finish_input(ctx, entry['chat_id'], entry['user_id'],
                      entry['step'], step, value)
    except Exception as error:  # noqa: BLE001
        logger.error('[flush_album] %s', error)


def _buffer_album(ctx: BotContext, chat_id, user_id: Any, current_step: int,
                  group_id: str, kind: str, item: dict) -> None:
    """Альбом: собираем файлы ~2 с после последнего, затем сохраняем."""
    key = f'{ctx.funnel_id}:{group_id}'
    entry = _album_buf.get(key)
    if entry is None:
        entry = {'ctx': ctx, 'chat_id': chat_id, 'user_id': user_id,
                 'step': current_step, 'kind': kind, 'items': [],
                 'timer': None}
        _album_buf[key] = entry
    entry['items'].append(item)
    if entry['timer']:
        entry['timer'].cancel()
    timer = threading.Timer(2.0, _flush_album, args=(key,))
    timer.daemon = True
    entry['timer'] = timer
    timer.start()


def _finish_input(ctx: BotContext, chat_id, user_id: Any, current_step: int,
                  step, value: str) -> None:
    """Сохранить ответ и увести пользователя дальше."""
    key = str(step.type_value or '').strip()
    if key:
        users.save_user_input_response(ctx, user_id, key, value)
    # Секция «Отправить»: форма заполнена — теги уже сохранены.
    send_block.run_step_send(ctx, chat_id, user_id, step)
    next_step = StepManager.get_next_step(ctx, current_step)
    if next_step > 0:
        users.set_user_state(ctx, user_id, next_step)
        steps.send_step_message(ctx, chat_id, next_step, user_id)
    else:
        steps.complete_funnel(ctx, user_id, chat_id)


def _reject_input(ctx: BotContext, chat_id, fmt: str, custom: str,
                  received: str) -> bool:
    ctx.tg.send_message(
        chat_id,
        f'<b>⚠️ {input_format.input_error_message(fmt, custom, received)}</b>')
    return True


def _ai_hist_load(ctx: BotContext, user_id: Any) -> list:
    """История диалога шага ИИ из data.ai_history (JSON-список)."""
    try:
        raw = users.get_user_tag(ctx, user_id, 'ai_history')
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str) and raw.strip():
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
    except Exception:  # noqa: BLE001
        pass
    return []


def _ai_hist_save(ctx: BotContext, user_id: Any, history: list) -> None:
    """Сохранить историю (последние 20 реплик) в data.ai_history."""
    try:
        users.save_user_input_response(
            ctx, user_id, 'ai_history',
            json.dumps(history[-20:], ensure_ascii=False))
    except Exception as error:  # noqa: BLE001
        logger.error('[ai_history] %s', error)


def _handle_ai_chat(ctx: BotContext, chat_id, user_id: Any, step,
                    text: str) -> None:
    """Режим chat: реплика юзера → ответ ИИ (system = промпт шага)."""
    ctx.tg.send_chat_action(chat_id, 'typing')
    history = _ai_hist_load(ctx, user_id)
    try:
        reply = steps._ai_chat_reply(step.text, history, text)
    except Exception as error:  # noqa: BLE001
        logger.error('[ai_chat] %s', error)
        reply = '⚠️ ИИ временно недоступен. Попробуйте позже.'
    history.append({'role': 'user', 'content': text})
    history.append({'role': 'assistant', 'content': reply})
    _ai_hist_save(ctx, user_id, history)
    if reply:
        ctx.tg.send_message(chat_id, reply)


def _handle_ai_photo(ctx: BotContext, chat_id, user_id: Any, step,
                     photo: dict) -> None:
    """Режим photo: скачать снимок → vision → ответ по фото."""
    import base64
    ctx.tg.send_chat_action(chat_id, 'typing')
    file_id = str(photo.get('file_id') or '')
    image_url = ''
    try:
        info = ctx.tg.get_file(file_id) if file_id else None
        file_path = str((info or {}).get('file_path') or '')
        if file_path:
            raw = ctx.tg.download_file(file_path)
            if raw:
                b64 = base64.b64encode(raw).decode('ascii')
                mime = 'image/png' if file_path.lower().endswith('.png') \
                    else 'image/jpeg'
                image_url = f'data:{mime};base64,{b64}'
        if not image_url:
            # Фолбэк: file_id не подойдёт vision — просим повторить.
            ctx.tg.send_message(
                chat_id,
                '⚠️ Не удалось получить фото. Отправьте снимок ещё раз.')
            return
        reply = steps._ai_photo_describe(step.text, image_url)
    except Exception as error:  # noqa: BLE001
        logger.error('[ai_photo] %s', error)
        reply = '⚠️ ИИ не смог описать фото. Попробуйте другой снимок.'
    if reply:
        ctx.tg.send_message(chat_id, reply)


def _handle_input(ctx: BotContext, chat_id, user_id: Any, current_step: int,
                  step, message: dict, text: str) -> bool:
    """input-шаг: медиа/опрос/контакт/гео/текст с валидацией. True — обработано."""
    fmt = step.input_format
    options = step.input_options
    custom = step.input_error

    # Медиа (photo в Telegram — список размеров, берём последний).
    for media_key, kind in input_format.MEDIA_MESSAGE_KEYS.items():
        media = message.get(media_key)
        if isinstance(media, list):
            media = media[-1] if media else None
        if isinstance(media, dict) and media:
            if fmt in input_format.MEDIA_FORMATS:
                if fmt != kind:
                    return _reject_input(ctx, chat_id, fmt, custom, kind)
                item = json.loads(input_format.save_value_for_media(kind, media))
                group_id = str(message.get('media_group_id') or '')
                if group_id and fmt in ('photo', 'video'):
                    # Альбом: накапливаем и сохраняем после паузы.
                    _buffer_album(ctx, chat_id, user_id, current_step,
                                  group_id, kind, item)
                    return True
                _finish_input(ctx, chat_id, user_id, current_step, step,
                              json.dumps(item, ensure_ascii=False,
                                         separators=(',', ':')))
                return True
            if fmt == 'text':
                return False  # легаси: show_file_id, как раньше
            return _reject_input(ctx, chat_id, fmt, custom, kind)

    # Опрос пользователя.
    poll = message.get('poll')
    if isinstance(poll, dict) and poll:
        if fmt == 'poll':
            _finish_input(ctx, chat_id, user_id, current_step, step,
                          input_format.save_value_for_poll(poll))
            return True
        if fmt == 'text':
            return False
        return _reject_input(ctx, chat_id, fmt, custom, 'poll')

    # Контакт.
    contact = message.get('contact')
    if isinstance(contact, dict) and contact:
        if fmt in ('contact', 'text'):
            _finish_input(ctx, chat_id, user_id, current_step, step,
                          json.dumps({
                              'phone_number': contact.get('phone_number') or '',
                              'first_name': contact.get('first_name') or '',
                              'last_name': contact.get('last_name') or '',
                              'user_id': contact.get('user_id') or '',
                          }, ensure_ascii=False, separators=(',', ':')))
            return True
        return _reject_input(ctx, chat_id, fmt, custom, 'contact')

    # Геолокация.
    location = message.get('location')
    if isinstance(location, dict) and location:
        if fmt in ('location', 'text'):
            _finish_input(ctx, chat_id, user_id, current_step, step,
                          json.dumps({
                              'latitude': location.get('latitude') or 0,
                              'longitude': location.get('longitude') or 0,
                          }, ensure_ascii=False, separators=(',', ':')))
            return True
        return _reject_input(ctx, chat_id, fmt, custom, 'location')

    # Текст.
    if text and text.strip():
        error = input_format.validate_input_value(
            fmt, text.strip(), options, custom)
        if error:
            ctx.tg.send_message(chat_id, f'<b>⚠️ {error}</b>')
            return True
        _finish_input(ctx, chat_id, user_id, current_step, step, text.strip())
        return True

    return False


def _handle_multi_select(ctx: BotContext, chat_id, message_id, user_id: Any,
                         current_step: int, data: str, query_id) -> None:
    """msel_*: переключение вариантов и подтверждение (format == 'multi')."""
    try:
        step = StepManager.get_step_data(ctx, current_step)
        if not step or step.type != 'input' \
                or step.input_format != 'multi' or not step.input_options:
            ctx.tg.answer_callback_query(query_id)
            return
        options = step.input_options
        key = (str(ctx.funnel_id), str(user_id), current_step)
        selected = _multi_sel.setdefault(key, set())

        if data == 'msel_done':
            if not selected:
                ctx.tg.answer_callback_query(
                    query_id,
                    input_format.input_error_message('multi', step.input_error),
                    True)
                return
            value = ', '.join(options[i] for i in sorted(selected)
                              if 0 <= i < len(options))
            _multi_sel.pop(key, None)
            if message_id:
                ctx.tg.edit_message_reply_markup(
                    chat_id, message_id, {'inline_keyboard': []})
            ctx.tg.answer_callback_query(query_id)
            _finish_input(ctx, chat_id, user_id, current_step, step, value)
            return

        try:
            index = int(data[len('msel_'):])
        except ValueError:
            index = -1
        if 0 <= index < len(options):
            if index in selected:
                selected.discard(index)
            else:
                selected.add(index)
            if message_id:
                ctx.tg.edit_message_reply_markup(
                    chat_id, message_id,
                    input_format.build_multi_keyboard(options, selected))
        ctx.tg.answer_callback_query(query_id)
    except Exception as error:  # noqa: BLE001
        logger.error('[handle_multi_select] %s', error)
        try:
            ctx.tg.answer_callback_query(query_id)
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# contact / location (:6142 / :6181)
# ---------------------------------------------------------------------------

def handle_contact(ctx: BotContext, chat_id, user_id: Any, contact: dict) -> None:
    current_step = users.get_user_state(ctx, user_id)
    step = StepManager.get_step_data(ctx, current_step)
    if not step:
        return

    if step.type != 'input':
        return

    type_value = step.type_value
    if type_value and str(type_value).strip() != '':
        contact_data = json.dumps({
            'phone_number': contact.get('phone_number') or '',
            'first_name': contact.get('first_name') or '',
            'last_name': contact.get('last_name') or '',
            'user_id': contact.get('user_id') or '',
        }, ensure_ascii=False, separators=(',', ':'))
        users.save_user_input_response(ctx, user_id, str(type_value).strip(),
                                       contact_data)

    send_block.run_step_send(ctx, chat_id, user_id, step)
    next_step = StepManager.get_next_step(ctx, current_step)
    if next_step > 0:
        users.set_user_state(ctx, user_id, next_step)
        steps.send_step_message(ctx, chat_id, next_step, user_id)
    else:
        steps.complete_funnel(ctx, user_id, chat_id)


def handle_location(ctx: BotContext, chat_id, user_id: Any,
                    location: dict) -> None:
    current_step = users.get_user_state(ctx, user_id)
    step = StepManager.get_step_data(ctx, current_step)
    if not step:
        return

    if step.type != 'input':
        return

    type_value = step.type_value
    if type_value and str(type_value).strip() != '':
        location_data = json.dumps({
            'latitude': location.get('latitude') or 0,
            'longitude': location.get('longitude') or 0,
        }, ensure_ascii=False, separators=(',', ':'))
        users.save_user_input_response(ctx, user_id, str(type_value).strip(),
                                       location_data)

    send_block.run_step_send(ctx, chat_id, user_id, step)
    next_step = StepManager.get_next_step(ctx, current_step)
    if next_step > 0:
        users.set_user_state(ctx, user_id, next_step)
        steps.send_step_message(ctx, chat_id, next_step, user_id)
    else:
        steps.complete_funnel(ctx, user_id, chat_id)


# ---------------------------------------------------------------------------
# handleCommand (:6228)
# ---------------------------------------------------------------------------

def handle_command(ctx: BotContext, chat_id, user_id: Any, command: str) -> None:
    cmd = command.lower()

    if cmd.startswith('/start'):
        referral_link: Optional[str] = None
        # Метка источника: '/start src_ads1' → referral_source;
        # креатив: '/start src_ads1--video1' → + referral_creative.
        source_code, creative_code = \
            users.ReferralManager.extract_source_codes_from_start_command(
                command)
        source_data = {}
        if source_code:
            source_data['referral_source'] = source_code
        if creative_code:
            source_data['referral_creative'] = creative_code

        if ctx.config.get('referral', True):
            referrer_id = users.ReferralManager.extract_referrer_id_from_start_command(
                command)
            if referrer_id:
                referrer_info = users.get_user_info(ctx, referrer_id)
                if referrer_info and referrer_info.get('referral_link'):
                    referral_link = referrer_info['referral_link']
                else:
                    referral_link = users.ReferralManager.generate_referral_link(
                        ctx, referrer_id)

        users.upsert_user(ctx, {'id': user_id}, 1, source_data, referral_link)
        users.set_user_state(ctx, user_id, 1)
        steps.send_step_message(ctx, chat_id, 1, user_id)
        return

    if cmd == '/restart':
        users.set_user_state(ctx, user_id, 1)
        steps.send_step_message(ctx, chat_id, 1, user_id)
    elif cmd == '/back':
        current_step = users.get_user_state(ctx, user_id)
        if current_step > 1:
            users.set_user_state(ctx, user_id, current_step - 1)
            steps.send_step_message(ctx, chat_id, current_step - 1, user_id)
        else:
            ctx.tg.send_message(chat_id, '❌ You are already on the first step')
    elif cmd == '/next':
        current_step = users.get_user_state(ctx, user_id)
        next_step = StepManager.get_next_step(ctx, current_step)
        if next_step > 0:
            send_block.run_step_send(
                ctx, chat_id, user_id,
                StepManager.get_step_data(ctx, current_step))
            users.set_user_state(ctx, user_id, next_step)
            steps.send_step_message(ctx, chat_id, next_step, user_id)
        else:
            ctx.tg.send_message(chat_id, '❌ Next step is not available')
    else:
        ctx.tg.send_message(
            chat_id,
            '<b>❌ Unknown command.</b>\n\n'
            '<b>Available commands:</b>\n'
            '/start, /restart, /back, /next')


# ---------------------------------------------------------------------------
# handleMessage (:5882)
# ---------------------------------------------------------------------------

def _handle_web_app_data(ctx: BotContext, chat_id, user_id: Any,
                         current_step: int, web_app_data: dict) -> None:
    """Mini App вызвал sendData() — данные формы (input/ webapp) или переход
    на шаг одноимённой web app-кнопки."""
    try:
        button_text = str(web_app_data.get('button_text') or '').strip()

        # Формат webapp: данные Mini App — ответ input-шага.
        step = StepManager.get_step_data(ctx, current_step)
        if step and step.type == 'input' and step.input_format == 'webapp':
            payload = str(web_app_data.get('data') or '')
            _finish_input(ctx, chat_id, user_id, current_step, step,
                          payload if payload else '{}')
            return

        keyboard_data = StepManager.get_inline_keyboard_for_step(
            ctx, current_step)
        if not keyboard_data or not keyboard_data.get('parsedData'):
            return
        for row in keyboard_data['parsedData']['buttons']:
            for button in row:
                if button.get('type') != 'web app':
                    continue
                if str(button.get('text') or '').strip() != button_text:
                    continue
                target = _int_or_0(button.get('step'))
                if target > 0 and target != current_step:
                    delay = _int_or_0(button.get('delay'))
                    send_block.run_step_send(
                        ctx, chat_id, user_id,
                        StepManager.get_step_data(ctx, current_step))
                    if delay > 0:
                        timer = threading.Timer(
                            delay, _delayed_goto,
                            args=(ctx, chat_id, None, current_step, target,
                                  user_id, 'step by step'))
                        timer.daemon = True
                        timer.start()
                    else:
                        users.set_user_state(ctx, user_id, target)
                        steps.send_step_message(ctx, chat_id, target, user_id)
                return
    except Exception as error:  # noqa: BLE001
        logger.error('[handle_web_app_data] %s', error)


def handle_message(ctx: BotContext, message: dict) -> None:
    try:
        chat_id = message['chat']['id']
        text = message.get('text') or ''
        user = message.get('from') or {}
        user_id = user.get('id')

        if not ctx.token or not ctx.funnel_id:
            ctx.tg.send_message(chat_id, '<b>❌ Бот не найден или не настроен</b>')
            return

        if message['chat'].get('type') != 'private':
            if text and text.startswith('/'):
                ctx.tg.send_message(
                    chat_id,
                    '<b>🤖 Бот для личных сообщений</b>\n\n'
                    f'Напишите мне в личку: @{users.get_bot_username(ctx)}',
                    {'reply_to_message_id': message.get('message_id')})
            return

        # Мультичат: любое личное сообщение — в mc_* (до логики воронки).
        multichat.capture_inbound(ctx.storage, ctx, message)

        # Успешная оплата счёта (шаг «Оплата»): запись + следующий шаг.
        # Раньше остальной обработки: у successful_payment нет текста.
        if message.get('successful_payment'):
            payments.handle_successful_payment(ctx, message)
            return

        current_step = users.get_user_state(ctx, user_id)

        referral_link: Optional[str] = None
        # Метка источника: '/start src_ads1' → referral_source;
        # креатив: '/start src_ads1--video1' → + referral_creative.
        source_code, creative_code = \
            users.ReferralManager.extract_source_codes_from_start_command(
                text)
        source_data = {}
        if source_code:
            source_data['referral_source'] = source_code
        if creative_code:
            source_data['referral_creative'] = creative_code
        if text.startswith('/start') and ctx.config.get('referral', True):
            referrer_id = users.ReferralManager.extract_referrer_id_from_start_command(
                text)
            if referrer_id:
                referrer_info = users.ReferralManager.find_referrer_by_id(
                    ctx, referrer_id)
                if referrer_info and referrer_info.get('referral_link'):
                    referral_link = referrer_info['referral_link']

        users.upsert_user(ctx, user, current_step, source_data, referral_link)

        if text.startswith('/start'):
            users.set_user_state(ctx, user_id, 1)
            steps.send_step_message(ctx, chat_id, 1, user_id)
            return

        # Web App вызвал sendData() → переход на шаг кнопки, если задан.
        web_app_data = message.get('web_app_data')
        if web_app_data:
            _handle_web_app_data(ctx, chat_id, user_id, current_step,
                                 web_app_data)
            return

        step = StepManager.get_step_data(ctx, current_step)

        if step and step.type == 'input':
            if _handle_input(ctx, chat_id, user_id, current_step, step,
                             message, text):
                return

        # Сопоставление текста с reply-кнопками текущего шага
        keyboard_data = StepManager.get_keyboard_for_step(ctx, current_step)
        if keyboard_data and keyboard_data.get('parsedData'):
            button_found = False
            for row in keyboard_data['parsedData']['buttons']:
                for button in row:
                    if button.get('text') == text:
                        button_found = True
                        if button.get('type') == 'command' and button.get('command'):
                            command = button['command']
                            if command == 'next':
                                next_step = StepManager.get_next_step(ctx, current_step)
                                # Кнопка «Далее» = шаг пройден (в т.ч. конец
                                # воронки в else-ветке).
                                send_block.run_step_send(
                                    ctx, chat_id, user_id,
                                    StepManager.get_step_data(ctx, current_step))
                                if next_step > 0:
                                    users.set_user_state(ctx, user_id, next_step)
                                    steps.send_step_message(ctx, chat_id, next_step,
                                                            user_id)
                                else:
                                    steps.complete_funnel(ctx, user_id, chat_id)
                            elif command == 'back' and current_step > 1:
                                users.set_user_state(ctx, user_id, current_step - 1)
                                steps.send_step_message(ctx, chat_id,
                                                        current_step - 1, user_id)
                            elif command in ('restart', 'start'):
                                users.set_user_state(ctx, user_id, 1)
                                steps.send_step_message(ctx, chat_id, 1, user_id)
                            else:
                                result = functions.execute_function(
                                    ctx, command, user_id, chat_id)
                                if result.get('message'):
                                    ctx.tg.send_message(chat_id, result['message'])
                                # Шаг: из ветки condition иначе из поля кнопки.
                                target = _int_or_0(result.get('step')) \
                                    or _int_or_0(button.get('step'))
                                if target > 0 and target != current_step:
                                    send_block.run_step_send(
                                        ctx, chat_id, user_id,
                                        StepManager.get_step_data(
                                            ctx, current_step))
                                    users.set_user_state(ctx, user_id, target)
                                    steps.send_step_message(
                                        ctx, chat_id, target, user_id)
                        break
                if button_found:
                    break

            if button_found:
                return

        # Шаг ИИ (после кнопок, чтобы «Далее» и т.п. работали):
        # chat — ответ на текст; photo — анализ присланного снимка.
        if step and step.type == 'ai':
            mode = step.ai_mode or 'text'
            if mode == 'photo':
                photo = message.get('photo')
                if isinstance(photo, list):
                    photo = photo[-1] if photo else None
                if isinstance(photo, dict) and photo:
                    _handle_ai_photo(ctx, chat_id, user_id, step, photo)
                    return
                if text.strip() and not text.startswith('/'):
                    ctx.tg.send_message(
                        chat_id,
                        '📷 Отправьте фото сообщением — ИИ ответит по снимку.')
                    return
            if mode == 'chat' and text.strip() and not text.startswith('/'):
                _handle_ai_chat(ctx, chat_id, user_id, step, text)
                return

        if any(message.get(kind) for kind in (
                'photo', 'video', 'document', 'audio', 'voice', 'video_note',
                'animation', 'sticker')):
            show_file_id(ctx, message)
            return

        if message.get('contact'):
            handle_contact(ctx, chat_id, user_id, message['contact'])
            return

        if message.get('location'):
            handle_location(ctx, chat_id, user_id, message['location'])
            return

        if text.startswith('/'):
            handle_command(ctx, chat_id, user_id, text)
            return

        if current_step > 0:
            if step:
                if step.type != 'input' and text.strip() != '':
                    fixed_response = functions.get_system_info_message(ctx)
                    if fixed_response and ctx.config.get('systemmessages', True):
                        processed = users.replace_tags_in_text(
                            ctx, fixed_response, user_id)
                        ctx.tg.send_message(chat_id, f'<b>{processed}</b>')
        else:
            final_response = functions.get_system_final_message(ctx)
            if final_response and ctx.config.get('systemmessages', True):
                processed = users.replace_tags_in_text(ctx, final_response, user_id)
                ctx.tg.send_message(chat_id, f'<b>{processed}</b>')
    except Exception as error:  # noqa: BLE001
        logger.error('[handleMessage] %s', error)


# ---------------------------------------------------------------------------
# handleCallbackQuery (:4583)
# ---------------------------------------------------------------------------

def _button_method(keyboard_data: Optional[dict], row: int, col: int) -> str:
    if keyboard_data and keyboard_data.get('parsedData'):
        buttons = keyboard_data['parsedData'].get('buttons') or []
        if row < len(buttons) and col < len(buttons[row]):
            return buttons[row][col].get('method') or 'step by step'
    return 'step by step'


def _button_delay(keyboard_data: Optional[dict], row: int, col: int) -> int:
    """Задержка кнопки (сек) перед переходом; 0 — без задержки."""
    if keyboard_data and keyboard_data.get('parsedData'):
        buttons = keyboard_data['parsedData'].get('buttons') or []
        if row < len(buttons) and col < len(buttons[row]):
            return _int_or_0(buttons[row][col].get('delay'))
    return 0


def _button_purchase(keyboard_data: Optional[dict], row: int,
                     col: int) -> tuple[Any, int]:
    """Цена и целевой шаг кнопки purchase из parsedData; (None, 0) — нет."""
    if keyboard_data and keyboard_data.get('parsedData'):
        buttons = keyboard_data['parsedData'].get('buttons') or []
        if row < len(buttons) and col < len(buttons[row]):
            button = buttons[row][col]
            return button.get('value'), _int_or_0(button.get('step'))
    return None, 0


def _delayed_goto(ctx: BotContext, chat_id, message_id: Optional[int],
                  from_step: int, target: int, user_id: Any,
                  method: str) -> None:
    """Переход после задержки кнопки: только если пользователь не ушёл
    с исходного шага (пока ждали, он мог нажать другую кнопку)."""
    try:
        if users.get_user_state(ctx, user_id) != from_step:
            return
        users.set_user_state(ctx, user_id, target)
        if method == 'update step' and message_id:
            steps.update_step_message(ctx, chat_id, message_id,
                                      target, user_id)
        else:
            steps.send_step_message(ctx, chat_id, target, user_id)
    except Exception as error:  # noqa: BLE001
        logger.error('[delayed_goto] %s', error)


def handle_callback_query(ctx: BotContext, callback_query: dict) -> None:
    try:
        query_id = callback_query.get('id')
        user_id = (callback_query.get('from') or {}).get('id')
        message = callback_query.get('message') or {}
        chat_id = (message.get('chat') or {}).get('id')
        message_id = message.get('message_id')
        data = callback_query.get('data')

        if not data or not chat_id:
            ctx.tg.answer_callback_query(query_id)
            return

        current_step = users.get_user_state(ctx, user_id)
        callback_processed = False

        # -- msel_*: множественный выбор input-шага --------------------------
        if data.startswith('msel_'):
            _handle_multi_select(ctx, chat_id, message_id, user_id,
                                 current_step, data, query_id)
            return

        # -- check_sub_*: проверка подписки на канал -------------------------
        if data.startswith(config.CALLBACK_PREFIXES['check_sub']):
            params = extract_callback_params(data)
            check_step_number = _int_or_0(params.get('check'))
            row = _int_or_0(params.get('row'))
            col = _int_or_0(params.get('col'))
            action = params.get('action') or 'keep'
            channel = params.get('channel') or ''

            if not channel or channel.strip() == '':
                ctx.tg.answer_callback_query(query_id,
                                             '❌ Ошибка: канал не указан', True)
                return

            keyboard_data = StepManager.get_inline_keyboard_for_step(
                ctx, current_step)
            if not keyboard_data:
                ctx.tg.answer_callback_query(query_id,
                                             '❌ Ошибка: данные не найдены', True)
                return

            subscription_message = (keyboard_data.get('subscriptionMessage')
                                    or '✅ Отлично! Вы подписаны.')
            no_subscription_message = (
                keyboard_data.get('noSubscriptionMessage')
                or '❌ Подпишитесь на канал и нажмите кнопку снова.')

            is_subscribed = subscription.check_subscription(
                ctx.tg, user_id, channel)

            if is_subscribed:
                # Всплывает поп-ап с текстом из формы («Сообщение при
                # успешной подписке»); сообщений в чат не шлём.
                # Лимит Telegram на alert — 200 символов.
                alert_text = subscription_message
                if len(alert_text) > 200:
                    alert_text = alert_text[:197] + '…'
                ctx.tg.answer_callback_query(query_id, alert_text, True)

                if check_step_number > 0 and check_step_number != current_step:
                    send_block.run_step_send(
                        ctx, chat_id, user_id,
                        StepManager.get_step_data(ctx, current_step))
                    users.set_user_state(ctx, user_id, check_step_number)
                    method = _button_method(keyboard_data, row, col)
                    if method == 'update step':
                        steps.update_step_message(ctx, chat_id, message_id,
                                                  check_step_number, user_id)
                    else:
                        steps.send_step_message(ctx, chat_id, check_step_number,
                                                user_id)
                elif check_step_number == 0:
                    keyboards.process_button_action(
                        ctx.tg, keyboard_data, chat_id, message_id,
                        action, row, col)

                callback_processed = True
            else:
                # Тот же поп-ап с текстом из формы («Сообщение при
                # отсутствии подписки»); сообщений в чат не шлём.
                alert_text = no_subscription_message.replace(
                    '{channel}', channel)
                if len(alert_text) > 200:
                    alert_text = alert_text[:197] + '…'
                ctx.tg.answer_callback_query(query_id, alert_text, True)
                callback_processed = True
            return

        # -- buy_*: покупка по кнопке (проверка баланса + списание) ---------
        if data.startswith(config.CALLBACK_PREFIXES['buy']):
            params = extract_callback_params(data)
            row = _int_or_0(params.get('row'))
            col = _int_or_0(params.get('col'))
            action = params.get('action') or 'keep'

            keyboard_data = StepManager.get_inline_keyboard_for_step(
                ctx, current_step)
            price, target_step = _button_purchase(keyboard_data, row, col)
            if price is None:
                ctx.tg.answer_callback_query(query_id,
                                             '❌ Ошибка: цена не найдена', True)
                return

            purchase_texts = (keyboard_data or {}).get('purchaseButtons') or {}
            button_texts = purchase_texts.get(f'{row}_{col}') or {}
            result = functions.execute_purchase(
                ctx, user_id, price,
                str(button_texts.get('ok') or ''),
                str(button_texts.get('fail') or ''))

            message_text = str(result.get('message') or '')
            # Поп-ап как у check_sub_*: текст из формы покупки, в чат не шлём.
            # Лимит Telegram на alert — 200 символов.
            alert_text = message_text
            if len(alert_text) > 200:
                alert_text = alert_text[:197] + '…'
            if result.get('success'):
                ctx.tg.answer_callback_query(
                    query_id, alert_text or '✅ Оплачено!', True)
                keyboards.process_button_action(ctx.tg, keyboard_data,
                                                chat_id, message_id,
                                                action, row, col)
                if target_step > 0 and target_step != current_step:
                    method = _button_method(keyboard_data, row, col)
                    send_block.run_step_send(
                        ctx, chat_id, user_id,
                        StepManager.get_step_data(ctx, current_step))
                    users.set_user_state(ctx, user_id, target_step)
                    if method == 'update step' and message_id:
                        steps.update_step_message(ctx, chat_id, message_id,
                                                  target_step, user_id)
                    else:
                        steps.send_step_message(ctx, chat_id, target_step,
                                                user_id)
            else:
                ctx.tg.answer_callback_query(
                    query_id, alert_text or '❌ Покупка не прошла', True)
            callback_processed = True
            return

        # -- adv_*: открытие двери адвент-календаря ------------------------
        if data.startswith(config.CALLBACK_PREFIXES['adv']):
            day = _int_or_0(extract_callback_params(data).get('day'))
            step = StepManager.get_step_data(ctx, current_step)
            if not step or step.type != 'advent':
                ctx.tg.answer_callback_query(query_id)
                return

            result = steps.open_advent_door(ctx, step, user_id, day)
            popup = str(result.get('popup') or '')
            if not popup:
                # Неверный номер двери — подтверждаем callback без текста.
                ctx.tg.answer_callback_query(query_id)
                callback_processed = True
                return

            # Поп-ап как у check_sub_*: в чат не шлём.
            # Лимит Telegram на alert — 200 символов.
            if len(popup) > 200:
                popup = popup[:197] + '…'
            ctx.tg.answer_callback_query(query_id, popup, True)

            if result.get('opened') and message_id:
                steps.update_step_message(ctx, chat_id, message_id,
                                          current_step, user_id)
            callback_processed = True
            return

        # -- step_*: переход на шаг ----------------------------------------
        if data.startswith(config.CALLBACK_PREFIXES['step']):
            params = extract_callback_params(data)
            button_step_number = _int_or_0(params.get('step'))
            row = _int_or_0(params.get('row'))
            col = _int_or_0(params.get('col'))
            action = params.get('action') or 'keep'

            keyboard_data = StepManager.get_inline_keyboard_for_step(
                ctx, current_step)
            keyboards.process_button_action(ctx.tg, keyboard_data, chat_id,
                                            message_id, action, row, col)

            if button_step_number > 0 and button_step_number != current_step:
                method = _button_method(keyboard_data, row, col)
                send_block.run_step_send(
                    ctx, chat_id, user_id,
                    StepManager.get_step_data(ctx, current_step))
                users.set_user_state(ctx, user_id, button_step_number)
                if method == 'update step':
                    steps.update_step_message(ctx, chat_id, message_id,
                                              button_step_number, user_id)
                else:
                    steps.send_step_message(ctx, chat_id, button_step_number,
                                            user_id)

            ctx.tg.answer_callback_query(query_id)
            callback_processed = True

        # -- cmd_*: команды и функции ---------------------------------------
        elif data.startswith(config.CALLBACK_PREFIXES['cmd']):
            params = extract_callback_params(data)
            command = params.get('cmd') or ''
            row = _int_or_0(params.get('row'))
            col = _int_or_0(params.get('col'))
            action = params.get('action') or 'keep'

            keyboard_data = StepManager.get_inline_keyboard_for_step(
                ctx, current_step)
            keyboards.process_button_action(ctx.tg, keyboard_data, chat_id,
                                            message_id, action, row, col)

            if command == 'next':
                next_step = StepManager.get_next_step(ctx, current_step)
                # Инлайн «Далее» = шаг пройден (в т.ч. конец воронки).
                send_block.run_step_send(
                    ctx, chat_id, user_id,
                    StepManager.get_step_data(ctx, current_step))
                if next_step > 0:
                    users.set_user_state(ctx, user_id, next_step)
                    steps.send_step_message(ctx, chat_id, next_step, user_id)
                else:
                    steps.complete_funnel(ctx, user_id, chat_id)
            elif command == 'back' and current_step > 1:
                users.set_user_state(ctx, user_id, current_step - 1)
                steps.send_step_message(ctx, chat_id, current_step - 1, user_id)
            elif command in ('restart', 'start'):
                users.set_user_state(ctx, user_id, 1)
                steps.send_step_message(ctx, chat_id, 1, user_id)
            else:
                ctx.tg.answer_callback_query(query_id, '⏳ Выполняется...', False)
                result = functions.execute_function(ctx, command, user_id, chat_id)
                if result.get('message'):
                    ctx.tg.send_message(chat_id, result['message'])
                # Шаг: ветка condition приоритетнее, иначе поле кнопки Command.
                target_step = _int_or_0(result.get('step')) \
                    or _int_or_0(params.get('step'))
                if target_step > 0 and target_step != current_step:
                    method = _button_method(keyboard_data, row, col)
                    delay = _button_delay(keyboard_data, row, col)
                    send_block.run_step_send(
                        ctx, chat_id, user_id,
                        StepManager.get_step_data(ctx, current_step))
                    if delay > 0:
                        timer = threading.Timer(
                            delay, _delayed_goto,
                            args=(ctx, chat_id, message_id, current_step,
                                  target_step, user_id, method))
                        timer.daemon = True
                        timer.start()
                    else:
                        users.set_user_state(ctx, user_id, target_step)
                        if method == 'update step' and message_id:
                            steps.update_step_message(ctx, chat_id, message_id,
                                                      target_step, user_id)
                        else:
                            steps.send_step_message(ctx, chat_id, target_step,
                                                    user_id)

            ctx.tg.answer_callback_query(query_id)
            callback_processed = True

        if not callback_processed:
            ctx.tg.answer_callback_query(query_id)

    except Exception as error:  # noqa: BLE001
        logger.error('[handleCallbackQuery] %s', error)
        try:
            if callback_query and callback_query.get('id'):
                ctx.tg.answer_callback_query(callback_query['id'])
        except Exception:  # noqa: BLE001
            pass
