# ============================================================================
# config.py — подключение Python-бота к Supabase и Telegram
#
# Секреты НЕ хранятся в git. Читаются из окружения или из .env рядом с файлом.
#
# .env (не коммитить):
#   SUPABASE_URL=https://xxxxxxxx.supabase.co
#   SUPABASE_SERVICE_KEY=sb_secret_...
# ============================================================================

import os
from pathlib import Path


def _load_dotenv() -> None:
    """Минимальный загрузчик .env без внешних зависимостей."""
    env_path = Path(__file__).resolve().parent / '.env'
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv()

# URL проекта Supabase (не секрет): https://xxxxxxxx.supabase.co
SUPABASE_URL = os.environ.get(
    'SUPABASE_URL',
    'https://wbjzxljiwinddowwzxkf.supabase.co',
)

# service_role ключ — только из окружения / .env, не из git
SUPABASE_SERVICE_KEY = os.environ.get('SUPABASE_SERVICE_KEY', '')

# ---------------------------------------------------------------------------
# Настройки бота
# ---------------------------------------------------------------------------

# Как часто перечитывать воронки/шаги из Supabase (секунды).
# Изменения, сделанные в приложении, подхватит бот не позже чем через это время.
SYNC_INTERVAL_SECONDS = 20

# TTL кэшей в памяти (секунды) — аналог 24-часового кэша ScriptProperties.
CACHE_TTL_SECONDS = 24 * 60 * 60

# TTL кэшей подписок и результатов игр (секунды) — как в оригинале (5 минут).
SHORT_CACHE_TTL_SECONDS = 5 * 60

# Timeout long polling для getUpdates (секунды).
POLL_TIMEOUT_SECONDS = 30

# ---------------------------------------------------------------------------
# Webhook Telegram (вместо long polling) — мгновенные входящие
# ---------------------------------------------------------------------------
# Режим A — хост сам ставит webhook (bothost и т.п.):
#   WEBHOOK_LISTEN=1
#   Публичный HTTPS берётся из панели хостинга; наш процесс только
#   слушает :3000 и принимает POST (на любой путь).
#
# Режим B — webhook ставим сами:
#   WEBHOOK_URL=https://bot-….bothost.tech
#   → setWebhook {WEBHOOK_URL}/tg/{bot_id} + слушаем :3000
#
# Можно вместе: WEBHOOK_LISTEN=1 и WEBHOOK_URL=… (тогда регистрация своя).
#
# Для bothost (панель сама выдаёт HTTPS и сама ставит webhook), в env хоста:
#   WEBHOOK_LISTEN=1
WEBHOOK_URL = os.environ.get('WEBHOOK_URL', '').strip().rstrip('/')

# 1/true — слушать HTTP, даже если WEBHOOK_URL пуст (хост уже setWebhook).
WEBHOOK_LISTEN = os.environ.get('WEBHOOK_LISTEN', '').strip().lower() in (
    '1', 'true', 'yes', 'on',
)

# Авто: URL задан → тоже слушаем.
WEBHOOK_ENABLED = bool(WEBHOOK_URL) or WEBHOOK_LISTEN

# Порт HTTP-сервера вебхука. bothost ждёт 3000; можно переопределить
# WEBHOOK_PORT или стандартным для хостинга PORT.
WEBHOOK_PORT = int(
    os.environ.get('WEBHOOK_PORT')
    or os.environ.get('PORT')
    or '3000'
)

# Secret token Telegram (X-Telegram-Bot-Api-Secret-Token).
# Пусто → при режиме B генерируется; при режиме A (хост ставит webhook)
# secret не обязателен — хост может не передавать заголовок.
WEBHOOK_SECRET = os.environ.get('WEBHOOK_SECRET', '').strip()

# Ставить setWebhook самим (нужен WEBHOOK_URL). 0 — только слушать.
WEBHOOK_REGISTER = os.environ.get('WEBHOOK_REGISTER', '').strip().lower() not in (
    '0', 'false', 'no', 'off',
) and bool(WEBHOOK_URL)

# Сколько потоков обрабатывает апдейты бота (шард по пользователю:
# порядок сообщений одного пользователя сохраняется, разные пользователи
# обрабатываются параллельно).
UPDATE_POOL_SIZE = 8

# Сколько потоков пишет историю чата (шард по user_id).
CHAT_POOL_SIZE = 4

# Как часто сканер догрева (dogrev.py) проверяет зависших юзеров (секунды).
DOGREV_SCAN_SECONDS = 60

# ===========================================================================
# Константы бота — порт CONFIG из apps_script/БОТ_готовый.gs
# ===========================================================================

MEDIA_TYPES = {
    'photo', 'video', 'audio', 'document', 'voice', 'video_note',
    'animation', 'media_group', 'sticker', 'poll', 'quiz', 'dice', 'barcode',
}

VALID_CHAT_ACTIONS = {
    'typing', 'upload_photo', 'upload_video', 'upload_audio',
    'upload_document', 'upload_video_note', 'choose_sticker',
    'find_location', 'record_video', 'record_video_note', 'record_voice',
}

KEYBOARD_TYPES = {'text', 'contact', 'location', 'command', 'url', 'poll'}
KEYBOARD_ACTIONS = {'keep', 'hide', 'remove', 'delete'}

DICE_TYPES = {'🎲', '🎯', '🏀', '⚽', '🎳', '🎰'}

SLOT_MAPPING = {1: '🍒🍒🍒', 2: '🍋🍋🍋', 3: '🔔🔔🔔', 4: '7️⃣7️⃣7️⃣'}

SYMBOL_TO_NUMBER = {'🍒🍒🍒': 1, '🍋🍋🍋': 2, '🔔🔔🔔': 3, '7️⃣7️⃣7️⃣': 4}

SAME_SYMBOLS_VALUES = {
    '🍒🍒🍒': [22],
    '🍋🍋🍋': [43],
    '🔔🔔🔔': [1],
    '7️⃣7️⃣7️⃣': [64],
}

EFFECT_TAGS = {'countdown', 'progress', 'spinner', 'blink', 'reveal'}

SYSTEM_MESSAGE_INFO = 'Funnel info message'
SYSTEM_MESSAGE_FINAL = 'Funnel final message'

INLINE_BUTTON_TYPES = {
    'callback', 'url', 'web app', 'switch inline', 'check channel',
    'purchase',
}

INLINE_KEYBOARD_METHODS = {'step by step', 'update step'}

CALLBACK_PREFIXES = {
    'check_sub': 'check_sub_',
    'step': 'step_',
    'cmd': 'cmd_',
    'buy': 'buy_',
    'adv': 'adv_',
}

# Тег баланса для кнопок purchase (списание/проверка).
PURCHASE_TAG = 'coins'

USERS_FIXED_COLUMNS = [
    'Date', 'Funnel name', 'User id', 'Username', 'First name',
    'Completed at', 'Last Updated',
]

REFERRAL_COLUMNS = [
    'Referral link', 'Referral follower', 'Referral source', 'Referral creative',
]

BARCODE_CONFIG = {
    'DEFAULT_SIZE': 300,
    'DEFAULT_MARGIN': 4,
    'DEFAULT_FG_COLOR': '000000',
    'DEFAULT_BG_COLOR': 'ffffff',
    'DEFAULT_LOGO_URL': '',
    'DEFAULT_LOGO_SIZE_RATIO': 0.3,
    'DEFAULT_EC_LEVEL': 'M',
    'DEFAULT_FORMAT': 'png',
}

# Фолбэк-имя бота для реферал-ссылок (как в оригинале).
DEFAULT_BOT_USERNAME = 'Constructortel_bot'

# ---------------------------------------------------------------------------
# Внешние мессенджеры секции «Отправить» (send_messenger = 'max' | 'vk').
# Токены ботов — только из окружения / .env, не из git.
# ---------------------------------------------------------------------------
MAX_TOKEN = os.environ.get('MAX_TOKEN', '')
VK_TOKEN = os.environ.get('VK_TOKEN', '')
VK_API_VERSION = os.environ.get('VK_API_VERSION', '5.199')
