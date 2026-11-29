# ============================================================================
# test_dogrev.py — догрев: конфиг funnels.data.dogrev, тихие часы, цепочка
# шагов, сканер (старт / идемпотентность / доталкивание после рестарта /
# стоп по возврату / лимит касаний) и хук авто-перехода.
#
# Запуск:  python3 test_dogrev.py   (из папки bot git/)
# ============================================================================

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dogrev  # noqa: E402
from dogrev import (  # noqa: E402
    KEY_LAST_SENT, KEY_STARTED, KEY_TOUCHES,
    allow_auto_advance, chain_steps, is_quiet, parse_config, scan_funnel,
    step_flag,
)
from step_model import build_step  # noqa: E402


# ---------------------------------------------------------------------------
# Фейки
# ---------------------------------------------------------------------------

def iso_ago(seconds: float) -> str:
    return (datetime.now() - timedelta(seconds=seconds)).isoformat(
        timespec='seconds')


class FakeTG:
    def __init__(self):
        self.messages: list[tuple] = []

    def send_message(self, chat_id, text, options=None):
        self.messages.append((chat_id, text))
        return len(self.messages)


class FakeClient:
    """select('funnel_users') по памяти storage.users."""

    def __init__(self, storage):
        self._storage = storage

    def select(self, table, columns='*', filters=None, order=None,
               page_size=1000):
        funnel_eq = None
        step_gt = None
        if filters:
            for key, value in filters.items():
                if key == 'funnel_id':
                    funnel_eq = str(value).replace('eq.', '', 1)
                elif key == 'current_step' and str(value).startswith('gt.'):
                    step_gt = int(str(value).replace('gt.', '', 1))
        out = []
        for row in self._storage.users.values():
            if funnel_eq is not None and str(row.get('funnel_id')) != funnel_eq:
                continue
            if step_gt is not None and int(row.get('current_step') or 0) <= step_gt:
                continue
            out.append({
                'funnel_id': row.get('funnel_id'),
                'user_id': row.get('user_id'),
                'current_step': row.get('current_step'),
                'data': dict(row.get('data') or {}),
            })
        return out


class FakeStorage:
    def __init__(self, funnel_id='f1', dogrev_raw=None, steps=None):
        self.funnel_id = funnel_id
        self.dogrev_raw = dogrev_raw
        self.steps = steps or {}
        self.users: dict[str, dict] = {}
        self.client = FakeClient(self)

    def get_dogrev_raw(self, funnel_id):
        return self.dogrev_raw

    def get_step(self, funnel_id, number):
        if funnel_id != self.funnel_id:
            return None
        return self.steps.get(number)

    def get_user(self, funnel_id, user_id):
        return self.users.get(str(user_id))

    def save_user_row(self, funnel_id, user_id, current_step, data):
        self.users[str(user_id)] = {
            'funnel_id': funnel_id,
            'user_id': str(user_id),
            'current_step': int(current_step),
            'data': dict(data),
        }


class FakeCtx:
    def __init__(self, storage: FakeStorage):
        self.funnel_id = storage.funnel_id
        self.storage = storage
        self.config = {'savestepprogress': True, 'typing': False,
                       'systemmessages': True}
        self.tg = FakeTG()


def make_step(number, *, auto=False, next_step=None, delay=0.0, text=None):
    """Step в том же виде, в каком его строит storage при загрузке воронки."""
    data = {
        'step': number,
        'type': 'text',
        'content': text or f'Сообщение {number}',
        'scroll': 'auto' if auto else '',
        'next_step': '' if next_step is None else str(next_step),
        'delay': str(delay),
    }
    return build_step(data, number, 'f1')


DOGREV_ON = {
    'enabled': True,
    'startStep': 5,
    'stuckMinutes': 30,
    'quietStart': '',   # тихие часы выключены (детерминизм тестов)
    'quietEnd': '',
    'maxTouches': 3,
}


def default_storage(steps=None, cfg=None):
    if steps is None:
        steps = {
            1: make_step(1),
            2: make_step(2),
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True, next_step=7, delay=3600),
            7: make_step(7, auto=True),
        }
    storage = FakeStorage(dogrev_raw=dict(DOGREV_ON if cfg is None else cfg),
                          steps=steps)
    return storage


def add_user(storage, user_id, current_step, data):
    storage.users[str(user_id)] = {
        'funnel_id': storage.funnel_id,
        'user_id': str(user_id),
        'current_step': current_step,
        'data': dict(data),
    }


class SyncRun:
    """_run_in_thread: действие выполняется синхронно, вызовы записываются."""

    def __init__(self):
        self.calls: list[tuple] = []

    def __call__(self, funnel_id, user_id, action):
        self.calls.append((funnel_id, str(user_id)))
        action()
        return True


# ---------------------------------------------------------------------------
# Конфиг и тихие часы
# ---------------------------------------------------------------------------

class TestParseConfig(unittest.TestCase):
    def test_from_map(self):
        cfg = parse_config(DOGREV_ON)
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.start_step, 5)
        self.assertEqual(cfg.stuck_minutes, 30)
        self.assertEqual(cfg.max_touches, 3)

    def test_from_json_string(self):
        import json
        cfg = parse_config(json.dumps({'enabled': True, 'startStep': 7}))
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.start_step, 7)

    def test_empty_gives_defaults(self):
        cfg = parse_config(None)
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.stuck_step, 0)
        self.assertEqual(cfg.start_step, 1)
        self.assertEqual(cfg.stuck_minutes, 60)
        self.assertEqual(cfg.max_touches, 3)

    def test_stuck_step(self):
        self.assertEqual(parse_config({'stuckStep': 4}).stuck_step, 4)
        self.assertEqual(parse_config({'stuckStep': '-2'}).stuck_step, 0)

    def test_garbage_values_fall_back(self):
        cfg = parse_config({'startStep': 'abc', 'stuckMinutes': None,
                            'maxTouches': 'x'})
        self.assertEqual(cfg.start_step, 1)
        self.assertEqual(cfg.stuck_minutes, 60)
        self.assertEqual(cfg.max_touches, 3)

    def test_string_enabled(self):
        self.assertTrue(parse_config({'enabled': 'true'}).enabled)


class TestQuietHours(unittest.TestCase):
    @staticmethod
    def at(h, m):
        return datetime(2025, 6, 10, h, m)

    def test_wrap_window_23_09(self):
        cfg = parse_config({'quietStart': '23:00', 'quietEnd': '09:00'})
        self.assertTrue(is_quiet(cfg, self.at(23, 30)))
        self.assertTrue(is_quiet(cfg, self.at(23, 0)))
        self.assertTrue(is_quiet(cfg, self.at(0, 0)))
        self.assertTrue(is_quiet(cfg, self.at(8, 59)))
        self.assertFalse(is_quiet(cfg, self.at(9, 0)))
        self.assertFalse(is_quiet(cfg, self.at(12, 0)))
        self.assertFalse(is_quiet(cfg, self.at(22, 59)))

    def test_day_window(self):
        cfg = parse_config({'quietStart': '13:00', 'quietEnd': '14:00'})
        self.assertTrue(is_quiet(cfg, self.at(13, 0)))
        self.assertTrue(is_quiet(cfg, self.at(13, 59)))
        self.assertFalse(is_quiet(cfg, self.at(14, 0)))
        self.assertFalse(is_quiet(cfg, self.at(12, 59)))

    def test_empty_and_equal_disable(self):
        self.assertFalse(is_quiet(parse_config({'quietStart': '',
                                                'quietEnd': ''})))
        self.assertFalse(is_quiet(parse_config({'quietStart': '23:00',
                                                'quietEnd': '23:00'})))
        self.assertFalse(is_quiet(parse_config({'quietStart': 'бла',
                                                'quietEnd': '23:00'})))


# ---------------------------------------------------------------------------
# Цепочка шагов
# ---------------------------------------------------------------------------

class TestChainSteps(unittest.TestCase):
    def test_walks_auto_links(self):
        storage = default_storage()
        self.assertEqual(chain_steps(storage, 'f1', 5), [5, 6, 7])

    def test_stops_without_auto(self):
        steps = {
            5: make_step(5),  # без auto — цепочка только из первого шага
        }
        storage = default_storage(steps=steps)
        self.assertEqual(chain_steps(storage, 'f1', 5), [5])

    def test_cycle_guard(self):
        steps = {
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True, next_step=5),
        }
        storage = default_storage(steps=steps)
        self.assertEqual(chain_steps(storage, 'f1', 5), [5, 6])

    def test_missing_start_step(self):
        storage = default_storage(steps={2: make_step(2)})
        self.assertEqual(chain_steps(storage, 'f1', 5), [])


# ---------------------------------------------------------------------------
# Хук авто-перехода (шаги → send_step_message)
# ---------------------------------------------------------------------------

class TestAllowAutoAdvance(unittest.TestCase):
    def _ctx(self, user_data, cfg=None):
        storage = default_storage(cfg=cfg)
        add_user(storage, 111, 5, user_data)
        return FakeCtx(storage)

    def test_plain_user_unaffected_and_unmarked(self):
        ctx = self._ctx({'coins': 1})
        saved = len(ctx.storage.users['111']['data'])
        self.assertTrue(allow_auto_advance(ctx, 111, 5, 6))
        self.assertEqual(len(ctx.storage.users['111']['data']), saved)

    def test_dogrev_marks_next_step_before_send(self):
        ctx = self._ctx({KEY_STARTED: 1, KEY_TOUCHES: 1})
        self.assertTrue(allow_auto_advance(ctx, 111, 5, 6))
        data = ctx.storage.users['111']['data']
        self.assertEqual(data[step_flag(6)], 1)
        self.assertEqual(data[KEY_TOUCHES], 2)
        self.assertIn(KEY_LAST_SENT, data)
        self.assertEqual(ctx.storage.users['111']['current_step'], 6)

    def test_limit_blocks(self):
        ctx = self._ctx({KEY_STARTED: 1, KEY_TOUCHES: 3})
        self.assertFalse(allow_auto_advance(ctx, 111, 5, 6))
        self.assertNotIn(step_flag(6), ctx.storage.users['111']['data'])

    def test_quiet_blocks(self):
        ctx = self._ctx({KEY_STARTED: 1, KEY_TOUCHES: 1})
        with mock.patch('dogrev.is_quiet', return_value=True):
            self.assertFalse(allow_auto_advance(ctx, 111, 5, 6))
        self.assertNotIn(step_flag(6), ctx.storage.users['111']['data'])

    def test_enabled_flag_ignored_when_chain_exists(self):
        # Новая логика: «шаги в добивании есть → оно есть»: поле enabled
        # в боте не проверяется, активность дают сами шаги цепочки.
        cfg = dict(DOGREV_ON, enabled=False)
        ctx = self._ctx({KEY_STARTED: 1, KEY_TOUCHES: 1}, cfg=cfg)
        self.assertTrue(allow_auto_advance(ctx, 111, 5, 6))
        self.assertEqual(ctx.storage.users['111']['data'][step_flag(6)], 1)

    def test_step_outside_chain_unaffected(self):
        ctx = self._ctx({KEY_STARTED: 1, KEY_TOUCHES: 3})
        # Шаг 1 — не из цепочки [5, 6, 7]: обычный авто-переход воронки.
        self.assertTrue(allow_auto_advance(ctx, 111, 1, 2))
        self.assertNotIn(step_flag(2), ctx.storage.users['111']['data'])


# ---------------------------------------------------------------------------
# Сканер
# ---------------------------------------------------------------------------

class TestScannerStart(unittest.TestCase):
    def test_stuck_user_gets_chain(self):
        storage = default_storage()
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        ctx = FakeCtx(storage)
        run = SyncRun()
        with mock.patch('dogrev._run_in_thread', run), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)

        # Поставлен на первый шаг цепочки, метка и счётчик проставлены.
        row = storage.users['111']
        self.assertEqual(row['current_step'], 5)
        data = row['data']
        self.assertEqual(data[KEY_STARTED], 1)
        self.assertEqual(data[step_flag(5)], 1)
        self.assertEqual(data[KEY_TOUCHES], 1)
        self.assertIn(KEY_LAST_SENT, data)
        # Отправка первого шага запущена.
        send.assert_called_once_with(ctx, '111', 5)

    def test_fresh_user_not_started(self):
        storage = default_storage()
        add_user(storage, 111, 2, {'last_updated': iso_ago(10)})
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertNotIn(KEY_STARTED, storage.users['111']['data'])

    def test_user_in_dogrev_range_not_restarted(self):
        storage = default_storage()
        add_user(storage, 111, 6, {'last_updated': iso_ago(3600)})
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertNotIn(KEY_STARTED, storage.users['111']['data'])

    def test_quiet_blocks_start(self):
        storage = default_storage()
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        with mock.patch('dogrev.is_quiet', return_value=True), \
                mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertNotIn(KEY_STARTED, storage.users['111']['data'])

    def test_enabled_flag_does_not_block_scan(self):
        # enabled=false при наличии шагов — цепочка всё равно стартует.
        storage = default_storage(cfg=dict(DOGREV_ON, enabled=False))
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_called_once()
        self.assertEqual(storage.users['111']['data'][KEY_STARTED], 1)

    def test_start_step_missing_no_crash(self):
        storage = default_storage(steps={2: make_step(2)})
        add_user(storage, 111, 1, {'last_updated': iso_ago(3600)})
        with mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()

    def test_never_started_user_skipped(self):
        # current_step=0 (не нажимал /start) — бот первым не пишет.
        storage = default_storage()
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()


class TestScannerStuckStep(unittest.TestCase):
    """stuckStep — триггер: цепочка стартует только с этого стоп-шага."""

    @staticmethod
    def _storage(stuck_step):
        steps = {
            1: make_step(1),
            2: make_step(2),
            3: make_step(3),
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True, next_step=7),
            7: make_step(7, auto=True),
        }
        return default_storage(
            steps=steps, cfg=dict(DOGREV_ON, stuckStep=stuck_step))

    def test_only_exact_step_starts(self):
        storage = self._storage(3)
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})  # не он
        add_user(storage, 222, 3, {'last_updated': iso_ago(3600)})  # он
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)
        send.assert_called_once_with(ctx, '222', 5)
        self.assertEqual(storage.users['111']['current_step'], 2)
        self.assertNotIn(KEY_STARTED, storage.users['111']['data'])
        self.assertEqual(storage.users['222']['current_step'], 5)
        self.assertEqual(storage.users['222']['data'][KEY_STARTED], 1)

    def test_zero_means_any_step_before_start(self):
        storage = self._storage(0)
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_called_once()
        self.assertEqual(storage.users['111']['data'][KEY_STARTED], 1)


# ---------------------------------------------------------------------------
# Несколько связок: разные стоп-шаги → свои цепочки
# ---------------------------------------------------------------------------

MULTI_CFG = {
    'enabled': True,
    'stuckMinutes': 30,
    'quietStart': '',
    'quietEnd': '',
    'maxTouches': 3,
    'chains': [
        {'stuckStep': 2, 'startStep': 5},
        {'stuckStep': 3, 'startStep': 9},
    ],
}


def multi_storage(cfg=None):
    steps = {
        1: make_step(1),
        2: make_step(2),
        3: make_step(3),
        4: make_step(4),
        5: make_step(5, auto=True, next_step=6),
        6: make_step(6, auto=True, next_step=7),
        7: make_step(7, auto=True),
        9: make_step(9, auto=True, next_step=10),
        10: make_step(10, auto=True, next_step=11),
        11: make_step(11, auto=True),
    }
    return default_storage(steps=steps, cfg=dict(MULTI_CFG if cfg is None
                                                 else cfg))


class TestParseChains(unittest.TestCase):
    def test_chains_list(self):
        # Старый вид элементов (stuckStep) → (from, to, start).
        cfg = parse_config(MULTI_CFG)
        self.assertEqual(cfg.chains, [(2, 2, [(5, 0)]), (3, 3, [(9, 0)])])

    def test_range_rule(self):
        # Новый вид: условие-диапазон «с 1 по 6 → цепочка с 7».
        cfg = parse_config({'chains': [
            {'fromStep': 1, 'toStep': 6, 'startStep': 7},
        ]})
        self.assertEqual(cfg.chains, [(1, 6, [(7, 0)])])

    def test_range_to_below_from_is_normalized(self):
        cfg = parse_config({'chains': [
            {'fromStep': 5, 'toStep': 2, 'startStep': 8},
        ]})
        self.assertEqual(cfg.chains, [(5, 5, [(8, 0)])])

    def test_legacy_single_fallback(self):
        cfg = parse_config({'enabled': True, 'stuckStep': 4, 'startStep': 7})
        self.assertEqual(cfg.chains, [(4, 4, [(7, 0)])])

    def test_garbage_rules_skipped(self):
        cfg = parse_config({'chains': [
            {'stuckStep': 2, 'startStep': 0},   # нет шага начала
            'мусор',
            {'stuckStep': 1, 'startStep': 8},
        ]})
        self.assertEqual(cfg.chains, [(1, 1, [(8, 0)])])


class TestRangeTrigger(unittest.TestCase):
    """Условие-диапазон: «завис на шагах 1..3 → цепочка с 5»."""

    @staticmethod
    def _storage():
        steps = {
            1: make_step(1), 2: make_step(2), 3: make_step(3),
            4: make_step(4),
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True),
        }
        cfg = dict(DOGREV_ON, chains=[
            {'fromStep': 1, 'toStep': 3, 'startStep': 5},
        ])
        return default_storage(steps=steps, cfg=cfg)

    def test_only_steps_in_range_start(self):
        storage = self._storage()
        for uid, step in ((111, 1), (222, 3), (333, 4)):
            add_user(storage, uid, step, {'last_updated': iso_ago(3600)})
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)
        started = {str(c[0][1]) for c in send.call_args_list}
        self.assertEqual(started, {'111', '222'})  # шаг 4 — вне диапазона
        self.assertEqual(storage.users['111']['data']['dogrev_start'], 5)
        self.assertNotIn('dogrev_sent', storage.users['333']['data'])


class TestMultiChains(unittest.TestCase):
    def test_each_stuck_step_starts_own_chain(self):
        storage = multi_storage()
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        add_user(storage, 222, 3, {'last_updated': iso_ago(3600)})
        add_user(storage, 333, 4, {'last_updated': iso_ago(3600)})  # мимо
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)

        started = {str(c[0][1]) for c in send.call_args_list}
        self.assertEqual(started, {'111', '222'})
        # Каждый стартовал «свою» цепочку и метка начала записана.
        self.assertEqual(storage.users['111']['data']['dogrev_start'], 5)
        self.assertEqual(storage.users['222']['data']['dogrev_start'], 9)
        self.assertNotIn('dogrev_sent',
                         storage.users['333']['data'])

    def test_catchup_uses_saved_start(self):
        # Юзер стартовал по связке 3→9: доталкивание идёт по цепочке 9…,
        # даже если текущий шаг не входит в первую цепочку.
        storage = multi_storage()
        add_user(storage, 111, 9, {
            'dogrev_sent': 1, 'dogrev_start': 9, 'dogrev_touches': 1,
            'dogrev_last_sent': iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)
        send.assert_called_once_with(ctx, '111', 10)
        self.assertEqual(storage.users['111']['current_step'], 10)
        self.assertEqual(storage.users['111']['data']['dogrev_touches'], 2)

    def test_catchup_without_marker_matches_by_step(self):
        # Старые данные (без dogrev_start): цепочка находится по шагу.
        storage = multi_storage()
        add_user(storage, 111, 6, {
            'dogrev_sent': 1, 'dogrev_touches': 2,
            'dogrev_last_sent': iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_called_once()
        self.assertEqual(send.call_args[0][2], 7)


class TestScannerIdempotency(unittest.TestCase):
    def test_second_cycle_does_not_restart(self):
        # У шага 5 большая задержка: второй цикл не дублирует старт.
        storage = default_storage(steps={
            1: make_step(1),
            2: make_step(2),
            5: make_step(5, auto=True, next_step=6, delay=3600),
            6: make_step(6, auto=True, next_step=7, delay=3600),
            7: make_step(7, auto=True),
        })
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step'):
            scan_funnel(ctx)   # первый цикл: старт
            sends = storage.users['111']['data'][KEY_TOUCHES]
            scan_funnel(ctx)   # второй цикл: ничего
        self.assertEqual(storage.users['111']['data'][KEY_TOUCHES], sends)
        self.assertEqual(storage.users['111']['current_step'], 5)

    def test_not_overdue_wait_for_delay(self):
        # Юзер на шаге 6 (delay=3600), отправка была 10 секунд назад.
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(10), 'last_updated': iso_ago(10),
        })
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()


class TestScannerCatchUp(unittest.TestCase):
    def test_overdue_step_pushed_after_restart(self):
        # Рестарт: цепочка была на шаге 6, delay=3600 прошёл, таймер мёртв.
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        ctx = FakeCtx(storage)
        run = SyncRun()
        with mock.patch('dogrev._run_in_thread', run), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)

        send.assert_called_once_with(ctx, '111', 7)
        data = storage.users['111']['data']
        self.assertEqual(storage.users['111']['current_step'], 7)
        self.assertEqual(data[step_flag(7)], 1)
        self.assertEqual(data[KEY_TOUCHES], 3)

    def test_second_cycle_after_catchup_no_duplicate(self):
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)
            sends = storage.users['111']['data'][KEY_TOUCHES]
            scan_funnel(ctx)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(storage.users['111']['data'][KEY_TOUCHES], sends)

    def test_returned_user_not_pushed(self):
        # last_updated свежее нашей отправки — юзер снова активен сам.
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(1),
        })
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertEqual(storage.users['111']['current_step'], 6)

    def test_user_left_chain_not_touched(self):
        # Другой current_step (не из цепочки) — уже запущенную не трогаем.
        storage = default_storage()
        add_user(storage, 111, 2, {
            KEY_STARTED: 1, KEY_TOUCHES: 1,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertEqual(storage.users['111']['current_step'], 2)

    def test_limit_reached_no_push(self):
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 3,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()

    def test_quiet_waits_next_cycle(self):
        storage = default_storage()
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(4000), 'last_updated': iso_ago(4000),
        })
        with mock.patch('dogrev.is_quiet', return_value=True), \
                mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(FakeCtx(storage))
        send.assert_not_called()
        self.assertEqual(storage.users['111']['current_step'], 6)

    def test_two_day_delay(self):
        """Большая задержка (delay = 2 дня в секундах): раньше срока не
        досылает, после срока — досылает (в т.ч. после рестарта бота)."""
        two_days = 172800
        storage = default_storage(steps={
            5: make_step(5, auto=True, next_step=6, delay=two_days),
            6: make_step(6, auto=True, next_step=7, delay=two_days),
            7: make_step(7, auto=True),
        })
        add_user(storage, 111, 6, {
            KEY_STARTED: 1, KEY_TOUCHES: 2,
            KEY_LAST_SENT: iso_ago(two_days - 3600),   # сутки из двух — рано
            'last_updated': iso_ago(two_days - 3600),
        })
        ctx = FakeCtx(storage)
        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._send_step') as send:
            scan_funnel(ctx)
            send.assert_not_called()
            self.assertEqual(storage.users['111']['current_step'], 6)

            # Пауза прошла (прошло 2 дня + минута) — шаг уходит.
            stamp = iso_ago(two_days + 60)
            storage.users['111']['data'][KEY_LAST_SENT] = stamp
            storage.users['111']['data']['last_updated'] = stamp
            scan_funnel(ctx)
            send.assert_called_once_with(ctx, '111', 7)
        self.assertEqual(storage.users['111']['current_step'], 7)


# ---------------------------------------------------------------------------
# Интеграция: send_step_message гоняет цепочку (auto + delay)
# ---------------------------------------------------------------------------

class TestChainThroughSendStepMessage(unittest.TestCase):
    def test_start_sends_whole_chain(self):
        """Критерий 3: цепочка из 3+ сообщений уходит через send_step_message."""
        storage = default_storage(steps={
            1: make_step(1),
            2: make_step(2),
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True, next_step=7),
            7: make_step(7, auto=True),   # auto без next — конец цепочки
        })
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        ctx = FakeCtx(storage)

        with mock.patch('dogrev._run_in_thread', SyncRun()):
            scan_funnel(ctx)

        texts = [text for _chat, text in ctx.tg.messages]
        self.assertEqual(texts, ['Сообщение 5', 'Сообщение 6', 'Сообщение 7'])
        data = storage.users['111']['data']
        self.assertEqual(storage.users['111']['current_step'], 7)
        self.assertEqual(data[KEY_TOUCHES], 3)
        self.assertEqual(data[step_flag(7)], 1)

    def test_quiet_mid_chain_defers_rest_to_scanner(self):
        """Тихие часы внутри цепочки: остаток ждёт цикл сканера."""
        storage = default_storage(steps={
            5: make_step(5, auto=True, next_step=6),
            6: make_step(6, auto=True, next_step=7),
            7: make_step(7, auto=True),
        })
        add_user(storage, 111, 2, {'last_updated': iso_ago(3600)})
        ctx = FakeCtx(storage)

        # После первого сообщения «наступили» тихие часы.
        original = dogrev._mark_touch
        state = {'quiet': False}

        def mark(*args, **kwargs):
            if state['quiet']:
                return False
            result = original(*args, **kwargs)
            state['quiet'] = True
            return result

        with mock.patch('dogrev._run_in_thread', SyncRun()), \
                mock.patch('dogrev._mark_touch', side_effect=mark):
            scan_funnel(ctx)

            texts = [text for _chat, text in ctx.tg.messages]
            self.assertEqual(texts, ['Сообщение 5'])
            # Следующий цикл (без quiet) доталкивает шаг 6, но не дальше.
            state['quiet'] = False
            scan_funnel(ctx)
            texts = [text for _chat, text in ctx.tg.messages]
            self.assertEqual(texts, ['Сообщение 5', 'Сообщение 6'])


# ---------------------------------------------------------------------------
# _run_in_thread: защита от параллельной цепочки одного юзера
# ---------------------------------------------------------------------------

class TestRunInThread(unittest.TestCase):
    def setUp(self):
        with dogrev._active_lock:
            dogrev._active.clear()

    def test_second_call_rejected_while_active(self):
        entered = threading.Event()
        release = threading.Event()

        def action():
            entered.set()
            release.wait(3)

        self.assertTrue(dogrev._run_in_thread('f1', 1, action))
        self.assertTrue(entered.wait(3))
        self.assertFalse(dogrev._run_in_thread('f1', 1, lambda: None))
        release.set()
        for _ in range(100):
            with dogrev._active_lock:
                if ('f1', '1') not in dogrev._active:
                    break
            time.sleep(0.01)
        with dogrev._active_lock:
            self.assertNotIn(('f1', '1'), dogrev._active)

    def test_key_released_on_error(self):
        def boom():
            raise RuntimeError('сбой отправки')

        self.assertTrue(dogrev._run_in_thread('f1', 2, boom))
        for _ in range(100):
            with dogrev._active_lock:
                if ('f1', '2') not in dogrev._active:
                    break
            time.sleep(0.01)
        with dogrev._active_lock:
            self.assertNotIn(('f1', '2'), dogrev._active)


if __name__ == '__main__':
    unittest.main()
