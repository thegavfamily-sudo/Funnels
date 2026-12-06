# ============================================================================
# telegram_api.py — обёртка над Telegram Bot API поверх requests
#
# Каждый экземпляр привязан к одному токену (один бот = один поток).
# Все методы возвращают данные как в оригинальном TelegramAPI (см. .gs).
# ============================================================================

from __future__ import annotations

import logging
import socket
import threading
from typing import Any, Optional

import requests

import config

logger = logging.getLogger(__name__)

API_BASE = 'https://api.telegram.org'

# Часть IP api.telegram.org может быть недоступна с конкретной сети
# (DNS отдаёт «битый» адрес, connection timeout). Пробуем несколько
# anycast-адресов Telegram; рабочий обычно 149.154.167.220.
_TG_HOST = 'api.telegram.org'
_TG_IPS = (
    '149.154.167.220',
    '149.154.166.110',
    '149.154.167.51',
    '149.154.175.100',
    '91.108.56.100',
)
_getaddrinfo_orig = socket.getaddrinfo
_tg_dns_lock = threading.Lock()
_tg_dns_patched = False


def _tg_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if host == _TG_HOST:
        out: list = []
        for ip in _TG_IPS:
            try:
                out.extend(_getaddrinfo_orig(ip, port, family, type, proto, flags))
            except socket.gaierror:
                continue
        if out:
            return out
    return _getaddrinfo_orig(host, port, family, type, proto, flags)


def _ensure_tg_dns() -> None:
    """Один раз на процесс: getaddrinfo(api.telegram.org) → список IP."""
    global _tg_dns_patched
    if _tg_dns_patched:
        return
    with _tg_dns_lock:
        if _tg_dns_patched:
            return
        socket.getaddrinfo = _tg_getaddrinfo
        _tg_dns_patched = True
        logger.info('Telegram DNS: fallback на IP %s', ', '.join(_TG_IPS))


_ensure_tg_dns()


class TelegramAPI:
    def __init__(self, token: str, timeout: int = 65):
        self.token = token
        self.base_url = f'{API_BASE}/bot{token}'
        self.timeout = timeout
        # Сессия на поток: send_request зовут несколько шардов пула
        # одновременно, а requests.Session не потокобезопасен.
        self._thread_local = threading.local()
        _ensure_tg_dns()

    def _session(self) -> requests.Session:
        session = getattr(self._thread_local, 'session', None)
        if session is None:
            session = requests.Session()
            self._thread_local.session = session
        return session

    # -- low level ----------------------------------------------------------

    def send_request(self, method: str, payload: Optional[dict] = None,
                     files: Optional[dict] = None) -> dict:
        """POST query-метода Bot API; всегда возвращает dict (никогда не бросает)."""
        url = f'{self.base_url}/{method}'
        try:
            if files:
                resp = self._session().post(url, data=payload or {}, files=files,
                                            timeout=self.timeout)
            else:
                resp = self._session().post(url, json=payload or {},
                                            timeout=self.timeout)
            return resp.json()
        except Exception as error:  # noqa: BLE001 — как muteHttpExceptions в оригинале
            return {'ok': False, 'description': str(error)}

    def call(self, method: str, payload: Optional[dict] = None) -> Any:
        """Возвращает result при ok, иначе None."""
        response = self.send_request(method, payload)
        return response.get('result') if response.get('ok') else None

    # -- messages -----------------------------------------------------------

    def send_message(self, chat_id: Any, text: str, options: Optional[dict] = None) -> Optional[int]:
        payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'HTML'}
        if options:
            payload.update(options)
        result = self.send_request('sendMessage', payload)
        return result['result']['message_id'] if result.get('ok') else None

    def send_poll(self, chat_id: Any, question: str, options: list,
                  poll_options: Optional[dict] = None) -> Optional[dict]:
        payload = {'chat_id': chat_id, 'question': question, 'options': options}
        if poll_options:
            payload.update(poll_options)
        result = self.send_request('sendPoll', payload)
        if not result.get('ok'):
            return None
        data = result['result']
        poll = data.get('poll') or {}
        return {'message_id': data['message_id'], 'poll_id': poll.get('id')}

    def send_dice(self, chat_id: Any, emoji: str = '🎲',
                  options_obj: Optional[dict] = None) -> Optional[dict]:
        payload = {'chat_id': chat_id, 'emoji': emoji}
        if options_obj:
            payload.update(options_obj)
        result = self.send_request('sendDice', payload)
        if not result.get('ok'):
            return None
        data = result['result']
        dice = data.get('dice') or {}
        return {'message_id': data['message_id'], 'dice_value': dice.get('value')}

    def send_photo(self, chat_id: Any, photo: Any, caption: str = '',
                   options: Optional[dict] = None) -> Optional[int]:
        payload = {'chat_id': chat_id, 'caption': caption,
                   'parse_mode': 'HTML'}
        if options:
            payload.update(options)
        if isinstance(photo, (bytes, bytearray)):
            # Локально сгенерированная картинка (QR) — multipart-загрузка.
            files = {'photo': ('image.png', bytes(photo), 'image/png')}
            result = self.send_request('sendPhoto', payload, files=files)
        else:
            payload['photo'] = photo
            result = self.send_request('sendPhoto', payload)
        return result['result']['message_id'] if result.get('ok') else None

    def send_document(self, chat_id: Any, document: bytes, filename: str,
                      caption: str = '',
                      options: Optional[dict] = None) -> Optional[int]:
        payload = {'chat_id': chat_id, 'caption': caption,
                   'parse_mode': 'HTML'}
        if options:
            payload.update(options)
        # Локально сгенерированный документ (SVG-QR) — multipart-загрузка.
        files = {'document': (filename, bytes(document), 'image/svg+xml')}
        result = self.send_request('sendDocument', payload, files=files)
        return result['result']['message_id'] if result.get('ok') else None

    def send_media_group(self, chat_id: Any, media: list) -> Optional[list]:
        result = self.send_request('sendMediaGroup', {'chat_id': chat_id, 'media': media})
        return result.get('result') if result.get('ok') else None

    def send_chat_action(self, chat_id: Any, action: str = 'typing') -> bool:
        action_to_send = action if action in config.VALID_CHAT_ACTIONS else 'typing'
        result = self.send_request('sendChatAction',
                                   {'chat_id': chat_id, 'action': action_to_send})
        return bool(result.get('ok'))

    def send_invoice(self, chat_id: Any, title: str, description: str,
                     payload: str, provider_token: str, currency: str,
                     prices: list[dict],
                     start_parameter: str = '') -> Optional[int]:
        """Счёт Telegram Bot Payments; None — API отклонил (лог ниже)."""
        body: dict[str, Any] = {
            'chat_id': chat_id,
            'title': title,
            'description': description,
            'payload': payload,
            'provider_token': provider_token,
            'currency': currency,
            'prices': prices,
        }
        if start_parameter:
            body['start_parameter'] = start_parameter
        result = self.send_request('sendInvoice', body)
        if not result.get('ok'):
            logger.error('sendInvoice failed: %s',
                         result.get('description') or result)
            return None
        return result['result']['message_id']

    def answer_pre_checkout_query(self, query_id: str, ok: bool = True,
                                  error_message: str = '') -> None:
        body: dict[str, Any] = {'pre_checkout_query_id': query_id, 'ok': ok}
        if not ok and error_message:
            body['error_message'] = error_message
        result = self.send_request('answerPrecheckoutQuery', body)
        if not result.get('ok'):
            logger.error('answerPrecheckoutQuery failed: %s',
                         result.get('description') or result)

    # -- edits / service ----------------------------------------------------

    def edit_message_text(self, chat_id: Any, message_id: int, new_text: str,
                          options: Optional[dict] = None) -> bool:
        payload = {'chat_id': chat_id, 'message_id': message_id,
                   'text': new_text, 'parse_mode': 'HTML'}
        if options:
            payload.update(options)
        return bool(self.send_request('editMessageText', payload).get('ok'))

    def edit_message_reply_markup(self, chat_id: Any, message_id: int,
                                  reply_markup: Any = None) -> bool:
        payload: dict[str, Any] = {'chat_id': chat_id, 'message_id': message_id}
        if reply_markup is not None:
            payload['reply_markup'] = reply_markup
        return bool(self.send_request('editMessageReplyMarkup', payload).get('ok'))

    def delete_message(self, chat_id: Any, message_id: int) -> bool:
        return bool(self.send_request(
            'deleteMessage', {'chat_id': chat_id, 'message_id': message_id}).get('ok'))

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None,
                              show_alert: bool = False) -> None:
        payload: dict[str, Any] = {'callback_query_id': callback_query_id}
        if text:
            payload['text'] = text
            payload['show_alert'] = show_alert
        self.send_request('answerCallbackQuery', payload)

    def pin_message(self, chat_id: Any, message_id: int) -> bool:
        return bool(self.send_request(
            'pinChatMessage',
            {'chat_id': chat_id, 'message_id': message_id,
             'disable_notification': True}).get('ok'))

    # -- info ---------------------------------------------------------------

    def get_me(self) -> Optional[dict]:
        result = self.send_request('getMe')
        return result.get('result') if result.get('ok') else None

    def get_chat(self, chat_id: Any) -> Optional[dict]:
        result = self.send_request('getChat', {'chat_id': chat_id})
        return result.get('result') if result.get('ok') else None

    def get_chat_member(self, chat_id: Any, user_id: Any) -> Optional[dict]:
        result = self.send_request('getChatMember',
                                   {'chat_id': chat_id, 'user_id': user_id})
        return result.get('result') if result.get('ok') else None

    def get_file(self, file_id: str) -> Optional[dict]:
        """getFile: {file_id, file_unique_id, file_size, file_path, …}."""
        result = self.send_request('getFile', {'file_id': file_id})
        return result.get('result') if result.get('ok') else None

    def download_file(self, file_path: str) -> Optional[bytes]:
        """Скачать файл по file_path из getFile (относительный путь)."""
        if not file_path:
            return None
        url = f'{API_BASE}/file/bot{self.token}/{file_path}'
        try:
            resp = self._session().get(url, timeout=60)
            if resp.ok:
                return resp.content
            logger.error('download_file failed: %s', resp.status_code)
        except Exception as error:  # noqa: BLE001
            logger.error('download_file error: %s', error)
        return None

    def get_updates(self, offset: Optional[int] = None, timeout: int = 30,
                    limit: int = 100,
                    allowed_updates: Optional[list] = None) -> Optional[list]:
        payload: dict[str, Any] = {'timeout': timeout, 'limit': limit}
        if offset is not None:
            payload['offset'] = offset
        # Явный список: без allowed_updates Telegram не отдаёт chat_member
        # (нужен для отметок отписки от канала — membership.py).
        if allowed_updates is not None:
            payload['allowed_updates'] = allowed_updates
        result = self.send_request('getUpdates', payload)
        return result.get('result') if result.get('ok') else None

    # -- webhook -----------------------------------------------------------

    def set_webhook(self, url: str, secret_token: str = '',
                    allowed_updates: Optional[list] = None) -> bool:
        """Привязать webhook. Telegram шлёт secret в заголовке
        X-Telegram-Bot-Api-Secret-Token."""
        payload: dict[str, Any] = {'url': url, 'drop_pending_updates': False}
        if secret_token:
            payload['secret_token'] = secret_token
        if allowed_updates is not None:
            payload['allowed_updates'] = allowed_updates
        result = self.send_request('setWebhook', payload)
        if not result.get('ok'):
            logger.warning('setWebhook %s: %s', url,
                           result.get('description'))
        return bool(result.get('ok'))

    def delete_webhook(self) -> bool:
        """Снять webhook — иначе getUpdates не работает."""
        result = self.send_request('deleteWebhook',
                                   {'drop_pending_updates': False})
        return bool(result.get('ok'))

    def get_webhook_info(self) -> Optional[dict]:
        """Текущий webhook у Telegram (url, last_error…); None — ошибка."""
        result = self.send_request('getWebhookInfo', {})
        if not result.get('ok'):
            return None
        return result.get('result') or {}
