# ============================================================================
# dogrev.py — догрев (re-engagement): цепочка сообщений для зависших юзеров
#
# Правила — JSON в funnels.data.dogrev (по аналогии с data.scoring):
#   enabled      — тумблер вкл/выкл;
#   chains       — список связок [{fromStep, toStep, startStep}]: «завис
#                  на шагах from..to → отправить цепочку с startStep»
#                  (условие-диапазон: например «с 1 по 6» → цепочка с 7);
#                  fromStep=0 — «любой шаг до начала цепочки»;
#   stuckStep/startStep — одиночная связка (старый формат; если chains нет);
#   stuckMinutes — порог «завис дольше N минут» по data.last_updated (общий);
#   quietStart/quietEnd — тихие часы HH:MM: в запрещённом окне отправка
#                  ждёт следующего цикла сканера;
#   maxTouches   — максимум K сообщений на юзера (0 — без лимита).
#
# Тексты цепочки — обычные шаги воронки с scroll=auto и delay. Отправка —
# steps.send_step_message (теги, клавиатуры, медиа — без дублирования),
# задержка и авто-переход — его же логика; хук allow_auto_advance в
# send_step_message перед каждым догревым сообщением проверяет лимит и
# тихие часы. Доталкивание после рестарта делает сам сканер: в памяти
# таймер send_step_message рестарт не переживает.
#
# Состояние юзера — только в funnel_users.data (новых таблиц и миграций нет):
#   dogrev_sent      — метка «цепочка запущена» (идемпотентность старта);
#   dogrev_start     — шаг начала цепочки, с которой стартовал юзер
#                      (для мульти-связок сканер знает, какую цепочку
#                      доталкивать);
#   dogrev_sent_<n>  — метка «шаг n отправлен»;
#   dogrev_touches   — сколько сообщений отправлено (лимит касаний);
#   dogrev_last_sent — ISO-время последней отправки (паузы и доталкивание).
#
# Сканер — фоновый цикл в main.py (~60 с) по всем активным воронкам.
# ============================================================================

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from typing import Any, Callable, Optional

from storage import BotContext, Storage, iso_now, parse_boolean

logger = logging.getLogger(__name__)

# Ключи data юзера (живут в Supabase — переживают рестарт бота)
KEY_STARTED = 'dogrev_sent'
KEY_START = 'dogrev_start'
KEY_TOUCHES = 'dogrev_touches'
KEY_LAST_SENT = 'dogrev_last_sent'
# Момент последней активности ДО добивания — от него считаем задержки
# запусков («через 15 минут», «через день») даже после первой цепочки.
KEY_STUCK_AT = 'dogrev_stuck_at'

# Защита от зацикливания next_step при обходе цепочки
MAX_CHAIN_STEPS = 100

# last_updated может обновиться на пару секунд позже нашей отправки
# (set_user_state пишет строку после марки) — разница больше порога
# считается активностью самого юзера.
_RETURN_TOLERANCE_SECONDS = 5

# Цепочки, отправляемые прямо сейчас (в памяти процесса). Пока ключ жив,
# сканер не доталкивает шаги этого юзера — таймер send_step_message
# справится сам; после рестарта множество пустое и работает доталкивание.
_active: set[tuple[str, str]] = set()
_active_lock = threading.Lock()

# Один сканер одновременно (посылка цепочки не должна пересечься с новым циклом)
_scan_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Конфиг (funnels.data.dogrev)
# ---------------------------------------------------------------------------

class DogrevConfig:
    """Правила добивания воронки. Хранятся как Map в data, читаются и в
    боте, и в приложении (lib/core/dogrev.dart) — ключи те же.

    chains — условия: (from_step, to_step, launches), где launches —
    список запусков [(start_step, after_minutes)]: юзер, остановившийся
    на шаге из диапазона from..to, получает КАЖДЫЙ запуск своей цепочки
    (start_step) через after_minutes после последней активности (не
    раньше общего порога stuck_minutes). from_step = 0 — «любой шаг до
    начала» (старый одиночный формат)."""

    def __init__(self, enabled: bool = False, stuck_step: int = 0,
                 start_step: int = 1, stuck_minutes: int = 60,
                 quiet_start: str = '23:00', quiet_end: str = '09:00',
                 max_touches: int = 3,
                 chains: Optional[list] = None):
        self.enabled = enabled
        self.stuck_step = stuck_step
        self.start_step = start_step
        self.stuck_minutes = stuck_minutes
        self.quiet_start = quiet_start
        self.quiet_end = quiet_end
        self.max_touches = max_touches
        # Условия (from, to, [(start, after_minutes), …]).
        self.chains: list = list(chains) if chains else [
            (stuck_step, stuck_step, [(start_step, 0)])
        ]


def _rule_int(item: dict, key: str, default: int) -> int:
    try:
        return int(float(item.get(key, default)))
    except (TypeError, ValueError):
        return default


def _parse_launch(item: Any) -> Optional[tuple[int, int]]:
    """Элемент launches → (start_step, after_minutes); None — мусор."""
    if not isinstance(item, dict):
        return None
    start = _rule_int(item, 'startStep', 0)
    if start <= 0:
        return None
    after = max(_rule_int(item, 'afterMinutes', 0), 0)
    return start, after


def _parse_rule(item: Any) -> Optional[tuple[int, int, list]]:
    """Элемент chains → (from_step, to_step, launches[(start, after)]).

    Новый формат: fromStep..toStep + launches (запуски «через N мин»).
    Старый: один startStep/stuckStep → один запуск без доп. задержки.
    None — мусор."""
    if not isinstance(item, dict):
        return None
    if 'fromStep' in item or 'toStep' in item:
        from_step = max(_rule_int(item, 'fromStep', 0), 0)
        to_step = max(_rule_int(item, 'toStep', 0), 0)
        if from_step > 0 and to_step < from_step:
            to_step = from_step
    else:
        stuck = max(_rule_int(item, 'stuckStep', 0), 0)
        from_step = stuck
        to_step = stuck
    launches: list[tuple[int, int]] = []
    if isinstance(item.get('launches'), list):
        for raw in item['launches']:
            launch = _parse_launch(raw)
            if launch:
                launches.append(launch)
    if not launches:
        start = _rule_int(item, 'startStep', 0)
        if start > 0:
            launches = [(start, 0)]
    if not launches:
        return None  # без запусков условию отправлять нечего
    return from_step, to_step, launches


def parse_config(raw: Any) -> DogrevConfig:
    """funnels.data.dogrev (Map или JSON-строка) → конфиг; пусто → дефолт."""
    m: dict = {}
    if isinstance(raw, dict):
        m = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            m = decoded

    def _int(key: str, default: int) -> int:
        try:
            return int(float(m.get(key, default)))
        except (TypeError, ValueError):
            return default

    def _str(key: str, default: str) -> str:
        value = m.get(key, default)
        return str(value).strip() if value is not None else default

    stuck = max(_int('stuckStep', 0), 0)
    start = _int('startStep', 1)

    # Условия: новый список chains; иначе — одиночное из старых полей.
    chains: list = []
    if isinstance(m.get('chains'), list):
        for item in m['chains']:
            rule = _parse_rule(item)
            if rule:
                chains.append(rule)
    if not chains and start > 0:
        chains = [(stuck, stuck, [(start, 0)])]

    return DogrevConfig(
        enabled=parse_boolean(m.get('enabled'), False),
        stuck_step=stuck,
        start_step=start,
        stuck_minutes=max(_int('stuckMinutes', 60), 0),
        quiet_start=_str('quietStart', '23:00'),
        quiet_end=_str('quietEnd', '09:00'),
        max_touches=_int('maxTouches', 3),
        chains=chains,
    )


# ---------------------------------------------------------------------------
# Тихие часы
# ---------------------------------------------------------------------------

def _parse_hhmm(value: Any) -> Optional[tuple[int, int]]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = text.split(':')
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return hour, minute


def is_quiet(cfg: DogrevConfig, now: Optional[datetime] = None) -> bool:
    """True — сейчас в окне quietStart–quietEnd (окно может переходить
    через полночь, например 23:00–09:00). Пустое/некорректное значение
    или равные границы — тихих часов нет."""
    start = _parse_hhmm(cfg.quiet_start)
    end = _parse_hhmm(cfg.quiet_end)
    if start is None or end is None or start == end:
        return False
    now = now or datetime.now()
    minute = now.hour * 60 + now.minute
    start_min = start[0] * 60 + start[1]
    end_min = end[0] * 60 + end[1]
    if start_min < end_min:
        return start_min <= minute < end_min
    return minute >= start_min or minute < end_min


# ---------------------------------------------------------------------------
# Время и флаги data
# ---------------------------------------------------------------------------

def _parse_ts(value: Any) -> Optional[datetime]:
    """ISO (и старый 'YYYY-MM-DD HH:MM:SS') → наивный datetime."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace(' ', 'T')
    if text.endswith(('Z', 'z')):
        text = text[:-1]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _seconds_since(value: Any, now: datetime) -> Optional[float]:
    parsed = _parse_ts(value)
    if parsed is None:
        return None
    return (now - parsed).total_seconds()


def step_flag(step_number: int) -> str:
    """Метка «шаг n отправлен» в data юзера."""
    return f'dogrev_sent_{step_number}'


def _touches(data: dict) -> int:
    try:
        return int(data.get(KEY_TOUCHES) or 0)
    except (TypeError, ValueError):
        return 0


def _stuck(data: dict, cfg: DogrevConfig, now: Optional[datetime] = None) -> bool:
    """Юзер завис дольше порога: last_updated старше stuck_minutes."""
    seconds = _seconds_since(data.get('last_updated'), now or datetime.now())
    return seconds is not None and seconds >= cfg.stuck_minutes * 60


def _overdue(step, data: dict, now: Optional[datetime] = None) -> bool:
    """Пауза delay текущего шага прошла (считаем от последней отправки
    догрева; фолбэк — last_updated)."""
    stamp = data.get(KEY_LAST_SENT) or data.get('last_updated')
    seconds = _seconds_since(stamp, now or datetime.now())
    return seconds is not None and seconds >= float(step.delay or 0)


def _returned(data: dict) -> bool:
    """Юзер снова активен сам: last_updated свежее нашей последней отправки
    (не наши ходы по цепочке). Такого не трогаем — ни запуск, ни доталкивание."""
    sent = _parse_ts(data.get(KEY_LAST_SENT))
    updated = _parse_ts(data.get('last_updated'))
    if sent is None or updated is None:
        return False
    return (updated - sent).total_seconds() > _RETURN_TOLERANCE_SECONDS


# ---------------------------------------------------------------------------
# Цепочка шагов (обычные шаги воронки: scroll=auto + next_step + delay)
# ---------------------------------------------------------------------------

def chain_steps(storage: Storage, funnel_id: str, start_step: int) -> list[int]:
    """Шаги цепочки: start_step и дальше по next, пока шаг auto с next > 0.

    Первый элемент — шаг запуска; далее цепочка растёт только по
    авто-переходам (шаг без auto — конец: дальше ждём юзера)."""
    chain: list[int] = []
    seen: set[int] = set()
    number = start_step
    while number > 0 and number not in seen and len(chain) < MAX_CHAIN_STEPS:
        step = storage.get_step(funnel_id, number)
        if not step:
            break
        chain.append(number)
        seen.add(number)
        target = step.next if step.next is not None else 0
        if step.auto and target > 0:
            number = target
        else:
            break
    return chain


# ---------------------------------------------------------------------------
# Отметка отправки (идемпотентность + лимит + тихие часы)
# ---------------------------------------------------------------------------

def _mark_touch(ctx: BotContext, cfg: DogrevConfig, user_id: Any, data: dict,
                *, flag_step: Optional[int], new_step: int,
                started: bool = False) -> bool:
    """Пометить отправку ДО неё: метки в data, счётчик касаний, время.

    False — отправлять нельзя (лимит касаний или тихие часы): сообщение
    не уходит, повтор цикла сканера вернётся к этому же шагу."""
    if cfg.max_touches > 0 and _touches(data) >= cfg.max_touches:
        return False
    if is_quiet(cfg):
        return False

    merged = dict(data)
    stamp = iso_now()
    merged[KEY_LAST_SENT] = stamp
    merged['last_updated'] = stamp
    if started and KEY_STUCK_AT not in data:
        # Якорь задержек запусков: последняя активность юзера ДО добивания.
        merged[KEY_STUCK_AT] = data.get('last_updated') or stamp
    if flag_step is not None:
        merged[step_flag(flag_step)] = 1
    if started:
        merged[KEY_STARTED] = 1
        # Шаг начала этой цепочки — сканер доталкивает именно её
        # (у воронки может быть несколько связок).
        merged[KEY_START] = new_step
    merged[KEY_TOUCHES] = _touches(data) + 1
    if ctx.config.get('savestepprogress', True):
        merged['completed_at'] = new_step
    ctx.storage.save_user_row(ctx.funnel_id, user_id, new_step, merged)
    return True


def allow_auto_advance(ctx: BotContext, user_id: Any, step_number: int,
                       next_step: int) -> bool:
    """Хук из steps.send_step_message (авто-переход после delay).

    step_number — шаг, с которого идёт переход (только его цепочка
    догрева и гейтится; обычные авто-переходы воронки не меняются).

    Юзеры без метки dogrev_sent проходят всегда. Для догревого: перед
    каждым следующим сообщением проверяем лимит касаний и тихие часы;
    метка и счётчик пишутся до отправки, поэтому рестарт/повтор цикла
    одно сообщение дважды не шлёт (недошедшее доталкивает сканер)."""
    try:
        row = ctx.storage.get_user(ctx.funnel_id, user_id)
        data = row.get('data') if row and isinstance(row.get('data'), dict) else {}
        if not data.get(KEY_STARTED):
            return True
        cfg = parse_config(ctx.storage.get_dogrev_raw(ctx.funnel_id))
        in_chain = any(
            step_number in chain_steps(ctx.storage, ctx.funnel_id, start)
            for _from, _to, launches in cfg.chains
            for start, _after in launches
        )
        if not in_chain:
            # Авто-переход вне цепочек добивания — обычное поведение воронки.
            return True
        # enabled не проверяем: добивание активно, пока у условий есть шаги
        # (решает приложение: шаги есть → оно есть).
        if next_step > 0:
            flag_step, new_step = next_step, next_step
        else:
            # Завершение воронки на конце цепочки — отдельной метки шага нет.
            flag_step, new_step = None, 0
        ok = _mark_touch(ctx, cfg, user_id, data, flag_step=flag_step,
                         new_step=new_step)
        if not ok:
            logger.info('[dogrev] Воронка %s: авто-переход юзера %s отложен '
                        '(лимит/тихие часы)', ctx.funnel_id, user_id)
        return ok
    except Exception as error:  # noqa: BLE001
        # Сбой отметки не должен ронять отправку обычной воронки.
        logger.error('[dogrev] allow_auto_advance: %s', error)
        return True


# ---------------------------------------------------------------------------
# Отправка (отдельный поток: цепочка спит в delay и не блокирует сканер)
# ---------------------------------------------------------------------------

def _run_in_thread(funnel_id: str, user_id: Any,
                   action: Callable[[], None]) -> bool:
    """Запустить отправку шага фоном, пометив юзера активным."""
    key = (funnel_id, str(user_id))
    with _active_lock:
        if key in _active:
            return False
        _active.add(key)

    def _worker() -> None:
        try:
            action()
        except Exception as error:  # noqa: BLE001
            logger.error('[dogrev] Отправка воронка %s юзер %s: %s',
                         funnel_id, user_id, error)
        finally:
            with _active_lock:
                _active.discard(key)

    threading.Thread(target=_worker, daemon=True,
                     name=f'dogrev-{funnel_id}-{user_id}').start()
    return True


def _send_step(ctx: BotContext, user_id: Any, step_number: int) -> None:
    # Ленивый импорт: steps импортирует dogrev на уровне модуля.
    from steps import send_step_message
    # chat_id = user_id: догрев пишет только тем, кто уже нажал /start,
    # то есть общается в личном чате.
    send_step_message(ctx, user_id, step_number, user_id)


def _complete(ctx: BotContext, user_id: Any) -> None:
    from steps import complete_funnel
    complete_funnel(ctx, user_id, user_id)


# ---------------------------------------------------------------------------
# Сканер
# ---------------------------------------------------------------------------

def _launch_due(data: dict, cfg: DogrevConfig, after_minutes: int,
                *, first: bool, now: Optional[datetime] = None) -> bool:
    """Пора ли запускать цепочку: прошло after_minutes после последней
    активности (не раньше общего порога stuck_minutes — для первого
    запуска). Для остальных запусков отсчёт от dogrev_stuck_at (момент
    первой фиксации зависания)."""
    now = now or datetime.now()
    anchor = data.get('last_updated') if first else (
        data.get(KEY_STUCK_AT) or data.get(KEY_LAST_SENT)
        or data.get('last_updated'))
    seconds = _seconds_since(anchor, now)
    if seconds is None:
        return False
    need = float(after_minutes) * 60
    if first:
        need = max(need, float(cfg.stuck_minutes) * 60)
    return seconds >= need


def _start_launch(ctx: BotContext, cfg: DogrevConfig, user_id: Any,
                  data: dict, chain: list[int]) -> bool:
    """Запуск цепочки (первого или последующего запуска условия)."""
    start = chain[0]
    if not _mark_touch(ctx, cfg, user_id, data, flag_step=start,
                       new_step=start, started=True):
        return False
    logger.info('[dogrev] Воронка %s: юзер %s — запускаю цепочку с шага %s',
                ctx.funnel_id, user_id, start)
    _run_in_thread(ctx.funnel_id, user_id,
                   lambda: _send_step(ctx, user_id, start))
    return True


def _maybe_start(ctx: BotContext, cfg: DogrevConfig, user_id: Any,
                 current: int, data: dict, chain: list[int],
                 from_step: int, to_step: int, after_minutes: int,
                 now: datetime) -> bool:
    """Первый запуск: условие-диапазон + задержка after_minutes.

    True — запуск стартовал (дальше другие не пробуем в этом цикле)."""
    if current >= chain[0]:
        # Уже в цепочке/после неё — свои сообщения видел, перезапуск
        # с первого шага слал бы их повторно.
        return False
    if from_step > 0 and not (from_step <= current <= to_step):
        return False
    if _returned(data):
        return False  # свежая активность — стоп по возврату
    if not _launch_due(data, cfg, after_minutes, first=True, now=now):
        return False  # порог/задержка запуска ещё не прошли
    return _start_launch(ctx, cfg, user_id, data, chain)


def _catch_up(ctx: BotContext, cfg: DogrevConfig, user_id: Any,
              current: int, data: dict, chain: list[int]) -> bool:
    """Доталкивание запущенной цепочки: просроченный авто-шаг отправляем
    сразу — таймер в памяти после рестарта бота не сработает.

    True — шаг отправили (поток активен)."""
    if current not in chain:
        # Другой current_step (юзер сам увёл шаг) — уже запущенную не трогаем.
        return False
    step = ctx.storage.get_step(ctx.funnel_id, current)
    if not step or not step.auto:
        return False  # интерактивный шаг: ждём ответа юзера
    if _returned(data):
        return False  # снова активен — стоп по возврату
    if not _overdue(step, data):
        return False  # пауза delay ещё идёт

    if step.next is None:
        return False  # auto без next_step — цепочка закончилась сама
    if step.next == 0:
        if not _mark_touch(ctx, cfg, user_id, data, flag_step=None, new_step=0):
            return False
        logger.info('[dogrev] Воронка %s: юзер %s — догоняю завершение '
                    'цепочки', ctx.funnel_id, user_id)
        return _run_in_thread(ctx.funnel_id, user_id,
                              lambda: _complete(ctx, user_id))

    next_step = step.next
    if not ctx.storage.get_step(ctx.funnel_id, next_step):
        # Цепочка ведёт в несуществующий шаг — не шлём юзеру «шаг не найден».
        return False
    if not _mark_touch(ctx, cfg, user_id, data, flag_step=next_step,
                       new_step=next_step):
        logger.info('[dogrev] Воронка %s: юзер %s — шаг %s отложен '
                    '(лимит/тихие часы)', ctx.funnel_id, user_id, next_step)
        return False
    logger.info('[dogrev] Воронка %s: доталкиваю юзера %s — шаг %s (просрочен)',
                ctx.funnel_id, user_id, next_step)
    return _run_in_thread(ctx.funnel_id, user_id,
                          lambda: _send_step(ctx, user_id, next_step))


def _chain_for_user(storage: Storage, funnel_id: str, data: dict,
                    current: int,
                    rule_chains: list[tuple[int, int, int, int, list[int]]]
                    ) -> Optional[list[int]]:
    """Цепочка, которую доталкиваем у уже запущенного юзера.

    По шагу начала из data.dogrev_start (записан при старте); для старых
    данных без метки — по цепочке, в которую попадает текущий шаг."""
    start = data.get(KEY_START)
    if start is not None:
        try:
            start_int = int(start)
        except (TypeError, ValueError):
            start_int = 0
        if start_int > 0:
            return chain_steps(storage, funnel_id, start_int)
    for _from, _to, _start, _after, chain in rule_chains:
        if current in chain:
            return chain
    return None


def scan_funnel(ctx: BotContext) -> None:
    """Один проход сканера по воронке одного бота."""
    storage = ctx.storage
    cfg = parse_config(storage.get_dogrev_raw(ctx.funnel_id))
    # enabled не проверяем: активность = есть условия с непустыми цепочками.

    # Все запуски условий с существующим шагом начала; цепочки — один раз.
    # (from, to, start, after_minutes, chain)
    rule_chains: list[tuple[int, int, int, int, list[int]]] = []
    for from_step, to_step, launches in cfg.chains:
        for start_step, after_minutes in launches:
            if start_step <= 0:
                continue
            chain = chain_steps(storage, ctx.funnel_id, start_step)
            if chain:
                rule_chains.append(
                    (from_step, to_step, start_step, after_minutes, chain))
    if not rule_chains:
        logger.info('[dogrev] Воронка %s: шаги цепочек не найдены — '
                    'запуски не настроены', ctx.funnel_id)
        return

    try:
        rows = storage.client.select(
            'funnel_users',
            filters={'funnel_id': f'eq.{ctx.funnel_id}',
                     'current_step': 'gt.0'},
        )
    except Exception as error:  # noqa: BLE001
        logger.error('[dogrev] Чтение юзеров воронки %s: %s',
                     ctx.funnel_id, error)
        return

    for row in rows:
        try:
            user_id = row.get('user_id')
            if not user_id:
                continue
            current = int(row.get('current_step') or 0)
            if current <= 0:
                continue  # не начинал / завершил — только взаимодействовавшие
            data = row.get('data') if isinstance(row.get('data'), dict) else {}
            if (ctx.funnel_id, str(user_id)) in _active:
                continue  # цепочка уже идёт в этом процессе — не мешаем
            now = datetime.now()
            if data.get(KEY_STARTED):
                # 1) доталкивание текущей цепочки (после рестарта и т.п.)
                chain = _chain_for_user(storage, ctx.funnel_id, data,
                                        current, rule_chains)
                if chain and _catch_up(ctx, cfg, user_id, current, data,
                                       chain):
                    continue  # шаг отправлен — поток активен
                if (ctx.funnel_id, str(user_id)) in _active:
                    continue
                if chain is None:
                    continue  # текущий шаг вне цепочек — юзер увёл, не трогаем
                # 2) последующие запуски условия («через день» и т.п.):
                #    этот запуск ещё не был (нет метки шага), задержка прошла.
                if _returned(data):
                    continue  # снова активен — стоп по возврату
                for _f, _t, start_step, after_minutes, launch_chain in (
                        rule_chains):
                    if data.get(step_flag(start_step)):
                        continue  # этот запуск уже отправлялся
                    if current >= launch_chain[0]:
                        continue  # не откатываем юзера назад
                    if not _launch_due(data, cfg, after_minutes,
                                       first=False, now=now):
                        continue
                    _start_launch(ctx, cfg, user_id, data, launch_chain)
                    break
            else:
                for from_step, to_step, _start, after_minutes, chain in (
                        rule_chains):
                    if _maybe_start(ctx, cfg, user_id, current, data, chain,
                                    from_step, to_step, after_minutes, now):
                        break
        except Exception as error:  # noqa: BLE001
            logger.error('[dogrev] Воронка %s, юзер %s: %s', ctx.funnel_id,
                         row.get('user_id'), error)


def run_scan(workers: dict) -> None:
    """Сканер по всем активным ботам (workers из main.py: bot_id → worker)."""
    for bot_id, worker in list(workers.items()):
        ctx = getattr(worker, 'ctx', None)
        if ctx is None:
            continue
        try:
            scan_funnel(ctx)
        except Exception as error:  # noqa: BLE001
            logger.error('[dogrev] Бот %s: %s', bot_id, error)


def start_scan(workers: dict) -> None:
    """Фоновый проход сканера; если предыдущий ещё идёт — пропускаем цикл."""
    if not _scan_lock.acquire(blocking=False):
        return

    def _worker() -> None:
        try:
            run_scan(workers)
        finally:
            _scan_lock.release()

    threading.Thread(target=_worker, daemon=True, name='dogrev-scan').start()
