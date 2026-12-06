# ============================================================================
# main.py — точка входа Python-бота
#
# - режимы приёма апдейтов: getUpdates long polling (по умолчанию)
#   или webhook (config.WEBHOOK_URL → webhook.py, POST /tg/{bot_id});
# - реестр ботов и кэши funnels/steps/functions перечитываются из Supabase
#   каждые SYNC_INTERVAL_SECONDS (config.py);
# - маршрутизация апдейтов — порт doPost из apps_script/БОТ_готовый.gs:5359
#   (message / callback_query / poll_answer; плюс my_chat_member/chat_member
#   для отметок блокировок и отписок — membership.py).
#
# Запуск:  python main.py
# ============================================================================

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Optional

import config
import broadcast
import dogrev
import handlers
import membership
import multichat
import payments
import publish_worker
import steps
import webhook
from menu_button import apply_bot_description, apply_menu_settings
from shard_pool import ShardPool
from storage import BotContext, Storage
from supabase_client import SupabaseClient
from telegram_api import TelegramAPI

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
)
logger = logging.getLogger('main')

# Явный список типов апдейтов: без него Telegram chat_member (уход из
# канала → отметка отписки в membership.py) не отдаёт.
ALLOWED_UPDATES = [
    'message', 'callback_query', 'poll_answer',
    'my_chat_member', 'chat_member',
    'pre_checkout_query',
]


# ---------------------------------------------------------------------------
# Маршрутизация апдейтов (doPost :5359)
# ---------------------------------------------------------------------------

def dispatch_poll_answer(ctx: BotContext, poll_answer: dict) -> None:
    """Порт обработки update.poll_answer (:5429): poll → quiz → fallback."""
    poll_id = poll_answer.get('poll_id')
    user_id = (poll_answer.get('user') or {}).get('id')
    option_ids = poll_answer.get('option_ids') or []
    if not poll_id or not option_ids:
        return

    selected_option = option_ids[0]
    storage = ctx.storage

    if poll_id in storage.poll_results:
        storage.poll_results[poll_id]['selectedOption'] = selected_option
        time.sleep(0.5)
        steps.process_poll_result(ctx, poll_id, 'poll')
        return

    if poll_id in storage.quiz_results:
        storage.quiz_results[poll_id]['selectedOption'] = selected_option
        time.sleep(0.5)
        steps.process_poll_result(ctx, poll_id, 'quiz')
        return

    # Фолбэк: поиск необработанного опроса по userId
    for key, value in list(storage.poll_results.items()):
        if value.get('userId') == user_id and not value.get('processed'):
            value['selectedOption'] = selected_option
            time.sleep(0.5)
            steps.process_poll_result(ctx, key, 'poll')
            return
    for key, value in list(storage.quiz_results.items()):
        if value.get('userId') == user_id and not value.get('processed'):
            value['selectedOption'] = selected_option
            time.sleep(0.5)
            steps.process_poll_result(ctx, key, 'quiz')
            return


def dispatch_update(ctx: BotContext, update: dict) -> None:
    # Inactive: воронка читается из таблицы напрямую — обновляем её кэш
    # перед каждым апдейтом, не дожидаясь периодического refresh.
    ctx.storage.refresh_if_direct(ctx.funnel_id)
    if update.get('poll_answer'):
        dispatch_poll_answer(ctx, update['poll_answer'])
        return
    # Состав аудитории: блокировка бота / отписка от канала (membership).
    if update.get('my_chat_member'):
        membership.handle_my_chat_member(ctx, update['my_chat_member'])
        return
    if update.get('chat_member'):
        membership.handle_chat_member(ctx, update['chat_member'])
        return
    if update.get('message'):
        if update['message'].get('dice'):
            return
        handlers.handle_message(ctx, update['message'])
        return
    if update.get('callback_query'):
        handlers.handle_callback_query(ctx, update['callback_query'])
        return
    # Шаг «Оплата»: Telegram спрашивает «можно списать?» — ответ ok/error.
    if update.get('pre_checkout_query'):
        payments.handle_pre_checkout(ctx, update['pre_checkout_query'])
        return
    # inline_query / edited_message / channel_post не обрабатываются


# ---------------------------------------------------------------------------
# Пул обработки апдейтов (шарды по пользователю)
# ---------------------------------------------------------------------------

def update_shard_key(update: dict) -> Any:
    """Ключ шарда = пользователь-инициатор: апдейты одного пользователя
    обрабатываются строго по порядку (гол state-машины шага), разные
    пользователи — параллельно. Для системных апдейтов (chat_member и т.п.)
    берём затронутого юзера, без него — chat_id / update_id."""
    for part in ('message', 'callback_query', 'my_chat_member',
                 'chat_member', 'pre_checkout_query'):
        block = update.get(part)
        if isinstance(block, dict):
            user = block.get('from') or block.get('user')
            if isinstance(user, dict) and user.get('id') is not None:
                return user['id']
            chat = block.get('chat')
            if isinstance(chat, dict) and chat.get('id') is not None:
                return chat['id']
    poll = update.get('poll_answer')
    if isinstance(poll, dict):
        user = poll.get('user') or {}
        if user.get('id') is not None:
            return user['id']
    return update.get('update_id')


# ---------------------------------------------------------------------------
# Поток бота: long polling ИЛИ webhook (config.WEBHOOK_URL)
# ---------------------------------------------------------------------------

class BotWorker:
    def __init__(self, ctx: BotContext):
        self.ctx = ctx
        self._stop_event = threading.Event()
        # Пул шардов: getUpdates остаётся последовательным (offset строго
        # по порядку), обработка уходит в шард пользователя — один
        # тормозящий юзер (sleep шага, анимация, сеть) не блокирует остальных.
        # В webhook-режиме пул принимает апдейты с HTTP-сервера.
        self.pool = ShardPool(f'bot-{ctx.bot_id}', config.UPDATE_POOL_SIZE)
        self.thread = threading.Thread(
            target=self._run, name=f'bot-{ctx.bot_id}', daemon=True)

    def start(self) -> None:
        self.thread.start()
        mode = 'webhook' if config.WEBHOOK_ENABLED else 'polling'
        logger.info('Бот %s запущен (%s, воронка %s)', self.ctx.bot_id,
                    mode, self.ctx.funnel_id)

    def stop(self) -> None:
        self._stop_event.set()

    def join(self, timeout: float = 35.0) -> None:
        self.thread.join(timeout=timeout)
        self.pool.stop(timeout=10.0)

    def submit_update(self, update: dict) -> bool:
        """Поставить апдейт из webhook в пул шардов. False — стоп."""
        if self._stop_event.is_set():
            return False
        self.pool.submit(
            update_shard_key(update),
            lambda u=update: self._dispatch(u),
        )
        return True

    def _run(self) -> None:
        # Синяя кнопка меню и описание профиля — применить при старте потока.
        try:
            apply_menu_settings(self.ctx)
        except Exception as error:  # noqa: BLE001
            logger.error('Бот %s: menu button: %s', self.ctx.bot_id, error)
        try:
            apply_bot_description(self.ctx)
        except Exception as error:  # noqa: BLE001
            logger.error('Бот %s: bot description: %s', self.ctx.bot_id, error)

        # Webhook: Telegram пушит на HTTP-сервер, getUpdates не опрашиваем.
        # (getUpdates и webhook одновременно нельзя — Telegram конфликтует.)
        if config.WEBHOOK_ENABLED:
            self._run_webhook()
            return

        # Polling: сначала снимаем webhook, иначе getUpdates молчит.
        try:
            self.ctx.tg.delete_webhook()
        except Exception as error:  # noqa: BLE001
            logger.error('Бот %s: deleteWebhook: %s', self.ctx.bot_id, error)

        offset: Optional[int] = None
        while not self._stop_event.is_set():
            try:
                updates = self.ctx.tg.get_updates(
                    offset=offset, timeout=config.POLL_TIMEOUT_SECONDS,
                    allowed_updates=ALLOWED_UPDATES)
            except Exception as error:  # noqa: BLE001
                logger.error('Бот %s: getUpdates: %s', self.ctx.bot_id, error)
                time.sleep(3)
                continue

            if updates is None:
                # Ошибка запроса (лог внутри send_request); пауза перед повтором
                time.sleep(3)
                continue

            for update in updates:
                offset = update['update_id'] + 1
                if self._stop_event.is_set():
                    break
                # Offset уже сдвинут — апдейт не переиграем; ошибки логирует
                # пул, очередь бота при этом не встаёт.
                self.pool.submit(
                    update_shard_key(update),
                    lambda u=update: self._dispatch(u))

    def _run_webhook(self) -> None:
        # Регистрация setWebhook: при WEBHOOK_URL ставим сами
        # ({url}/tg/{bot_id}). Без URL — только слушаем (хост уже поставил).
        if config.WEBHOOK_URL:
            base = config.WEBHOOK_URL.rstrip('/')
            url = f'{base}/tg/{self.ctx.bot_id}'
            ok = self.ctx.tg.set_webhook(
                url,
                secret_token=config.WEBHOOK_SECRET,
                allowed_updates=ALLOWED_UPDATES,
            )
            if not ok:
                logger.error('Бот %s: setWebhook не прошёл (%s)',
                             self.ctx.bot_id, url)
            else:
                logger.info('Бот %s: webhook %s', self.ctx.bot_id, url)
        else:
            # Listen-only: проверяем, что Telegram вообще шлёт на нас.
            info = self.ctx.tg.get_webhook_info() or {}
            tg_url = str(info.get('url') or '').strip()
            if not tg_url:
                logger.error(
                    'Бот %s: WEBHOOK_LISTEN=1, но webhook у Telegram НЕ задан '
                    '— сообщения не придут. Задайте WEBHOOK_URL=https://<домен> '
                    'в env и перезапустите (или пропишите webhook в панели хоста).',
                    self.ctx.bot_id)
            elif info.get('last_error_message'):
                logger.error(
                    'Бот %s: webhook error: %s (url=%s)',
                    self.ctx.bot_id, info['last_error_message'], tg_url)
            else:
                logger.info(
                    'Бот %s: webhook-режим, Telegram → %s',
                    self.ctx.bot_id, tg_url)

        while not self._stop_event.is_set():
            time.sleep(0.5)

        # Снимаем webhook только если ставили его сами — при остановке
        # процесса, чтобы не остался мёртвый URL.
        if config.WEBHOOK_URL:
            try:
                self.ctx.tg.delete_webhook()
                logger.info('Бот %s: webhook снят', self.ctx.bot_id)
            except Exception as error:  # noqa: BLE001
                logger.error('Бот %s: deleteWebhook: %s',
                             self.ctx.bot_id, error)

    def _dispatch(self, update: dict) -> None:
        try:
            dispatch_update(self.ctx, update)
        except Exception as error:  # noqa: BLE001
            logger.error('Бот %s: ошибка обработки апдейта: %s',
                         self.ctx.bot_id, error)


# ---------------------------------------------------------------------------
# Реестр ботов
# ---------------------------------------------------------------------------

def _spec_key(info: dict) -> tuple:
    return (info['token'], info['funnel_id'],
            tuple(sorted((info['config'] or {}).items())),
            tuple(sorted((info.get('menu') or {}).items())))


def build_context(storage: Storage, bot_id: str, info: dict) -> BotContext:
    return BotContext(
        bot_id=bot_id,
        token=info['token'],
        funnel_id=info['funnel_id'],
        funnel_name=info.get('funnel_name') or '',
        config=dict(info.get('config') or {}),
        storage=storage,
        tg=TelegramAPI(info['token']),
        menu=dict(info.get('menu') or {}),
    )


def sync_bots(storage: Storage, workers: dict[str, BotWorker]) -> None:
    """Запуск новых ботов / остановка исчезнувших или изменившихся."""
    active = storage.active_funnels

    for bot_id in list(workers.keys()):
        info = active.get(bot_id)
        worker = workers[bot_id]
        if info is None or worker.ctx.spec_key() != _spec_key(info):
            worker.stop()
            worker.join()
            del workers[bot_id]
            logger.info('Бот %s остановлен', bot_id)

    for bot_id, info in active.items():
        if bot_id not in workers:
            ctx = build_context(storage, bot_id, info)
            worker = BotWorker(ctx)
            workers[bot_id] = worker
            worker.start()


# ---------------------------------------------------------------------------
# Точка входа
# ---------------------------------------------------------------------------

def _ensure_webhook_secret() -> str:
    """Секрет вебхука: из config или случайный на процесс."""
    if config.WEBHOOK_SECRET:
        return config.WEBHOOK_SECRET
    import secrets
    return secrets.token_urlsafe(32).replace('-', '').replace('_', '')[:64]


def main() -> None:
    if 'YOUR-PROJECT' in config.SUPABASE_URL or not config.SUPABASE_SERVICE_KEY:
        logger.warning(
            'Supabase не настроен: задайте SUPABASE_URL и SUPABASE_SERVICE_KEY '
            'в .env или переменных окружения.')

    # Только webhook: без WEBHOOK_URL/LISTEN — ошибка, polling не поднимаем.
    if not config.WEBHOOK_ENABLED:
        logger.error(
            'Webhook не настроен. Задайте в env: '
            'WEBHOOK_URL=https://<домен> (регистрация setWebhook) '
            'и/или WEBHOOK_LISTEN=1 (только приём). '
            'Long polling в этом режиме отключён.')
        return

    client = SupabaseClient(config.SUPABASE_URL, config.SUPABASE_SERVICE_KEY)
    storage = Storage(client)
    storage.refresh()

    workers: dict[str, BotWorker] = {}

    # Webhook-режим: HTTP-сервер принимает апдейты Telegram и раздаёт
    # их по пулам ботов. Без WEBHOOK_ENABLED — обычный long polling.
    webhook_server: Optional[webhook.WebhookServer] = None
    if config.WEBHOOK_ENABLED:
        require_secret = bool(config.WEBHOOK_REGISTER and config.WEBHOOK_URL)
        if require_secret:
            config.WEBHOOK_SECRET = _ensure_webhook_secret()

        def _submit(bot_id: str, update: dict, path: str) -> bool:
            # 1) bot_id из пути (/tg/123…)
            if bot_id:
                worker = workers.get(bot_id)
                if worker and worker.submit_update(update):
                    return True
            # 2) токен в пути → сопоставление с активными ботами
            token = webhook.path_token(path)
            if token:
                for worker in workers.values():
                    if worker.ctx.token == token:
                        return worker.submit_update(update)
            # 3) один активный бот — берём его
            if len(workers) == 1:
                return next(iter(workers.values())).submit_update(update)
            # 4) Несколько ботов и путь без bot_id — пробуем по одному
            #    «родному» пути: каждый воркер принимает, если он единственный
            #    с этим bot_id; иначе логируем и не гадаем.
            if len(workers) > 1:
                logger.warning(
                    '[webhook] путь без bot_id при %d ботах path=%s — '
                    'нужен URL вида /tg/{bot_id}', len(workers), path)
            return False

        webhook_server = webhook.WebhookServer(
            config.WEBHOOK_PORT,
            config.WEBHOOK_SECRET if require_secret else '',
            _submit,
            require_secret=require_secret,
        )
        webhook_server.start()
        if config.WEBHOOK_REGISTER and config.WEBHOOK_URL:
            logger.info('Webhook mode: %s/tg/{bot_id}, port %d (register)',
                        config.WEBHOOK_URL, config.WEBHOOK_PORT)
        else:
            logger.info(
                'Webhook listen-only: port %d (хост ставит setWebhook; '
                'WEBHOOK_URL=%s)', config.WEBHOOK_PORT,
                config.WEBHOOK_URL or '—')

    sync_bots(storage, workers)
    logger.info('Синхронизация каждые %d сек; активных ботов: %d',
                config.SYNC_INTERVAL_SECONDS, len(workers))

    # Рассылки: один фоновый поток на весь процесс.
    threading.Thread(target=broadcast.run_worker, args=(storage,),
                     daemon=True, name='broadcast').start()

    # Публикации постов по расписанию (модуль pub_*).
    threading.Thread(target=publish_worker.run_worker, args=(storage,),
                     daemon=True, name='publish').start()

    # Мультичат: отправка ответов из приложения (status=pending).
    threading.Thread(target=multichat.run_worker, args=(storage,),
                     daemon=True, name='multichat').start()

    # Догрев: первый проход сразу после старта (доталкивание после
    # рестарта бота), дальше — раз в DOGREV_SCAN_SECONDS фоном,
    # не блокируя цикл синхронизации.
    dogrev.start_scan(workers)
    next_dogrev_scan = time.monotonic() + config.DOGREV_SCAN_SECONDS
    try:
        while True:
            time.sleep(config.SYNC_INTERVAL_SECONDS)
            storage.refresh()
            sync_bots(storage, workers)
            if time.monotonic() >= next_dogrev_scan:
                dogrev.start_scan(workers)
                next_dogrev_scan = time.monotonic() + config.DOGREV_SCAN_SECONDS
    except KeyboardInterrupt:
        logger.info('Останавливаю боты...')
    finally:
        for worker in workers.values():
            worker.stop()
        for worker in workers.values():
            worker.join()
        if webhook_server:
            webhook_server.stop()


if __name__ == '__main__':
    main()
