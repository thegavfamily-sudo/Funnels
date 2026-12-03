# ============================================================================
# test_send_block.py — секция «Отправить» шага: parse ключей send_* и
# run_step_send (Telegram / broadcasts / crm_deals / API).
#
# Запуск:  python3 test_send_block.py   (из папки bot git/)
# ============================================================================

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import send_block  # noqa: E402
from broadcast import _tag_resolver  # noqa: E402
from step_model import build_step  # noqa: E402
from storage import BotContext  # noqa: E402


# ---------------------------------------------------------------------------
# Фейки
# ---------------------------------------------------------------------------

class _FakeClient:
    def __init__(self):
        self.upserts: dict[str, list[dict]] = {}
        self.funnel = {'id': 'f1', 'data': {'solution_ids': 'sol1,sol2'}}
        self.fail_tables: set[str] = set()
        # Строки произвольных таблиц (accounts/staff_users) для
        # резолва send_notify (admin:… / staff:…).
        self.tables: dict[str, list[dict]] = {}

    def upsert(self, table, rows):
        if table in self.fail_tables:
            raise RuntimeError(f'boom {table}')
        self.upserts.setdefault(table, []).extend(rows)

    def select_one(self, table, columns='*', filters=None, order=None):
        if table == 'funnels':
            return self.funnel
        for row in self.tables.get(table) or []:
            if _matches(row, filters):
                return row
        return None


def _matches(row: dict, filters) -> bool:
    if not filters:
        return True
    for key, expr in filters.items():
        text = str(expr)
        expected = text[3:] if text.startswith('eq.') else text
        if str(row.get(key, '')) != expected:
            return False
    return True


class _FakeStorage:
    def __init__(self):
        self.client = _FakeClient()
        self.functions_rows: list[dict] = []
        self.user = {
            'current_step': 3,
            'data': {'first_name': 'Аня', 'coins': 5},
        }

    def get_user(self, funnel_id, user_id):
        return self.user


class _FakeTg:
    def __init__(self):
        self.sent: list[tuple] = []
        # chat_id, отправка в которые падает (403 и т.п.).
        self.fail_chats: set = set()

    def send_message(self, chat_id, text, options=None):
        if chat_id in self.fail_chats:
            raise RuntimeError('Forbidden: bot was blocked')
        self.sent.append((chat_id, text))
        return 1


def _ctx() -> BotContext:
    storage = _FakeStorage()
    return BotContext(bot_id='f1', token='tok', funnel_id='f1',
                      funnel_name='', config={}, storage=storage,
                      tg=_FakeTg())


def _step(**overrides):
    data = {'type': 'input', 'content': 'hi', **overrides}
    return build_step(data, 3, 'f1')


# ---------------------------------------------------------------------------
# build_step: ключи send_*
# ---------------------------------------------------------------------------

class TestBuildStepSend(unittest.TestCase):
    def test_defaults_are_off(self):
        step = _step()
        self.assertFalse(step.send_tg)
        self.assertEqual(step.send_tg_mode, 'current')
        self.assertEqual(step.send_tg_users, [])
        self.assertFalse(step.send_crm)
        self.assertFalse(step.send_api)

    def test_keys_parsed(self):
        step = _step(
            send_tg='TRUE', send_tg_mode='users',
            send_tg_users='u1, u2',
            send_tg_text='Привет {first_name}',
            send_crm='TRUE', send_crm_stage='st1',
            send_crm_title='{first_name}, заявка',
            send_api='TRUE', send_api_url='https://hooks.example/x',
            send_api_body='{"name": "{first_name}"}')
        self.assertTrue(step.send_tg)
        self.assertEqual(step.send_tg_mode, 'users')
        self.assertEqual(step.send_tg_users, ['u1', 'u2'])
        self.assertTrue(step.send_crm)
        self.assertEqual(step.send_crm_stage, 'st1')
        self.assertTrue(step.send_api)
        self.assertEqual(step.send_api_url, 'https://hooks.example/x')

    def test_users_from_json_list(self):
        step = _step(send_tg_users=['10', '20'])
        self.assertEqual(step.send_tg_users, ['10', '20'])

    def test_notify_and_crm_solution_parsed(self):
        step = _step(
            send_tg_mode='none',
            send_notify='admin:acc1, staff:s1, -100999',
            send_crm_solution='sol2')
        self.assertEqual(step.send_tg_mode, 'none')
        self.assertEqual(step.send_notify,
                         ['admin:acc1', 'staff:s1', '-100999'])
        self.assertEqual(step.send_crm_solution, 'sol2')
        self.assertEqual(_step().send_notify, [])
        self.assertEqual(_step().send_crm_solution, '')


# ---------------------------------------------------------------------------
# run_step_send
# ---------------------------------------------------------------------------

class TestRunStepSend(unittest.TestCase):
    def test_nothing_configured_is_noop(self):
        ctx = _ctx()
        send_block.run_step_send(ctx, 77, 'u1', _step())
        self.assertEqual(ctx.tg.sent, [])
        self.assertEqual(ctx.storage.client.upserts, {})

    def test_none_step_is_noop(self):
        ctx = _ctx()
        send_block.run_step_send(ctx, 77, 'u1', None)
        self.assertEqual(ctx.tg.sent, [])

    def test_current_chat_message_with_tags(self):
        ctx = _ctx()
        step = _step(send_tg='TRUE', send_tg_text='Привет, {first_name}!')
        send_block.run_step_send(ctx, 77, 'u1', step)
        self.assertEqual(ctx.tg.sent, [(77, 'Привет, Аня!')])
        self.assertNotIn('broadcasts', ctx.storage.client.upserts)

    def test_users_mode_enqueues_broadcast(self):
        ctx = _ctx()
        step = _step(send_tg='TRUE', send_tg_mode='users',
                     send_tg_users='u1,u2',
                     send_tg_text='Привет, {first_name}!')
        send_block.run_step_send(ctx, 77, 'u1', step)
        # Прямой отправки нет — строку разошлёт воркер.
        self.assertEqual(ctx.tg.sent, [])
        rows = ctx.storage.client.upserts['broadcasts']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['status'], 'queued')
        self.assertEqual(row['funnel_id'], 'f1')
        self.assertEqual(row['target_user_ids'], ['u1', 'u2'])
        self.assertEqual(row['message']['type'], 'text')
        self.assertTrue(row['message']['resolve_tags'])
        # Шаблон уходит сырым — {теги} резолвит воркер по каждому юзеру.
        self.assertEqual(row['message']['text'], 'Привет, {first_name}!')

    def test_users_mode_without_targets_is_noop(self):
        ctx = _ctx()
        step = _step(send_tg='TRUE', send_tg_mode='users', send_tg_users='')
        send_block.run_step_send(ctx, 77, 'u1', step)
        self.assertEqual(ctx.tg.sent, [])
        self.assertNotIn('broadcasts', ctx.storage.client.upserts)

    def test_crm_deal_upsert(self):
        ctx = _ctx()
        step = _step(send_crm='TRUE', send_crm_stage='st1',
                     send_crm_title='{first_name}: заявка')
        send_block.run_step_send(ctx, 77, 'u1', step)
        rows = ctx.storage.client.upserts['crm_deals']
        deal = rows[0]
        # Детерминированный id — повторный проход не плодит дубли.
        self.assertEqual(deal['id'], 'deal_f1_u1')
        self.assertEqual(deal['solution_id'], 'sol1')
        self.assertEqual(deal['stage_id'], 'st1')
        self.assertEqual(deal['title'], 'Аня: заявка')
        self.assertEqual(deal['data']['first_name'], 'Аня')
        self.assertEqual(deal['data']['user_id'], 'u1')

    def test_crm_title_fallback_when_empty(self):
        ctx = _ctx()
        send_block.run_step_send(ctx, 77, 'u1', _step(send_crm='TRUE'))
        deal = ctx.storage.client.upserts['crm_deals'][0]
        # Шаблон по умолчанию — {first_name}; пусто → «Заявка {id}».
        self.assertEqual(deal['title'], 'Аня')

    def test_crm_skipped_without_solution_ids(self):
        ctx = _ctx()
        ctx.storage.client.funnel = {'id': 'f1', 'data': {}}
        send_block.run_step_send(ctx, 77, 'u1', _step(send_crm='TRUE'))
        self.assertNotIn('crm_deals', ctx.storage.client.upserts)

    @mock.patch.object(send_block.requests, 'post')
    def test_api_json_body_with_tags(self, post):
        post.return_value = mock.Mock(status_code=200)
        ctx = _ctx()
        step = _step(send_api='TRUE', send_api_url='https://hooks.example/x',
                     send_api_body='{"name": "{first_name}", "n": 1}')
        send_block.run_step_send(ctx, 77, 'u1', step)
        post.assert_called_once()
        _, kwargs = post.call_args
        self.assertEqual(kwargs['json'], {'name': 'Аня', 'n': 1})
        self.assertEqual(kwargs['timeout'], 10)

    @mock.patch.object(send_block.requests, 'post')
    def test_api_non_json_body_sent_as_text(self, post):
        post.return_value = mock.Mock(status_code=200)
        ctx = _ctx()
        step = _step(send_api='TRUE', send_api_url='http://hooks.example/x',
                     send_api_body='Привет {first_name}')
        send_block.run_step_send(ctx, 77, 'u1', step)
        _, kwargs = post.call_args
        self.assertEqual(kwargs['data'], 'Привет Аня'.encode('utf-8'))

    @mock.patch.object(send_block.requests, 'post')
    def test_crm_failure_does_not_block_api(self, post):
        post.return_value = mock.Mock(status_code=200)
        ctx = _ctx()
        ctx.storage.client.fail_tables = {'crm_deals'}
        step = _step(send_tg='TRUE', send_tg_text='Ок',
                     send_crm='TRUE',
                     send_api='TRUE', send_api_url='https://hooks.example/x',
                     send_api_body='{}')
        send_block.run_step_send(ctx, 77, 'u1', step)
        # Telegram отправился, crm упал в свой try, api всё равно отработал.
        self.assertEqual(ctx.tg.sent, [(77, 'Ок')])
        post.assert_called_once()

    def test_invalid_api_url_is_skipped(self):
        ctx = _ctx()
        step = _step(send_api='TRUE', send_api_url='ftp://nope',
                     send_api_body='{}')
        send_block.run_step_send(ctx, 77, 'u1', step)  # не должен упасть
        self.assertEqual(ctx.tg.sent, [])


# ---------------------------------------------------------------------------
# send_notify: уведомления админу / сотрудникам / в чаты
# ---------------------------------------------------------------------------

class TestNotify(unittest.TestCase):
    def _seed(self, ctx):
        ctx.storage.client.tables = {
            'accounts': [{'id': 'acc1', 'data': {'telegram_id': '111'}}],
            'staff_users': [
                {'id': 's1', 'telegram_id': '222', 'is_active': True},
                # Без Telegram ID — пропускается.
                {'id': 's2', 'telegram_id': '', 'is_active': True},
                # Отключён — пропускается.
                {'id': 's3', 'telegram_id': '333', 'is_active': False},
            ],
        }

    def test_parse_keys(self):
        step = _step(send_notify='admin:acc1,staff:s1,chat1')
        self.assertEqual(step.send_notify,
                         ['admin:acc1', 'staff:s1', 'chat1'])

    def test_notify_only_mode_skips_current_chat(self):
        ctx = _ctx()
        self._seed(ctx)
        step = _step(send_tg='TRUE', send_tg_mode='none',
                     send_notify='admin:acc1, staff:s1, staff:s2, staff:s3,'
                                 ' -100999, @mychan',
                     send_tg_text='Заявка: {first_name}')
        send_block.run_step_send(ctx, 77, 'u1', step)
        # Клиенту (mode=none) не отправляем; staff:s2/s3 пропущены.
        self.assertEqual(ctx.tg.sent, [
            ('111', 'Заявка: Аня'),
            ('222', 'Заявка: Аня'),
            ('-100999', 'Заявка: Аня'),
            ('@mychan', 'Заявка: Аня'),
        ])

    def test_notify_alongside_current_chat(self):
        ctx = _ctx()
        self._seed(ctx)
        step = _step(send_tg='TRUE', send_notify='admin:acc1',
                     send_tg_text='Привет, {first_name}!')
        send_block.run_step_send(ctx, 77, 'u1', step)
        self.assertEqual(ctx.tg.sent, [
            (77, 'Привет, Аня!'),
            ('111', 'Привет, Аня!'),
        ])

    def test_missing_admin_id_is_skipped_without_error(self):
        ctx = _ctx()
        ctx.storage.client.tables = {
            'accounts': [{'id': 'acc1', 'data': {}}],
        }
        step = _step(send_tg='TRUE', send_tg_mode='none',
                     send_notify='admin:acc1', send_tg_text='Тихо')
        send_block.run_step_send(ctx, 77, 'u1', step)
        self.assertEqual(ctx.tg.sent, [])

    def test_one_failing_target_does_not_block_others(self):
        ctx = _ctx()
        self._seed(ctx)
        ctx.tg.fail_chats = {'111'}
        step = _step(send_tg='TRUE', send_tg_mode='none',
                     send_notify='admin:acc1, staff:s1',
                     send_tg_text='Ок')
        send_block.run_step_send(ctx, 77, 'u1', step)
        self.assertEqual(ctx.tg.sent, [('222', 'Ок')])

    def test_crm_solution_choice_and_fallback(self):
        ctx = _ctx()
        self._seed(ctx)
        send_block.run_step_send(
            ctx, 77, 'u1',
            _step(send_crm='TRUE', send_crm_solution='sol2',
                  send_crm_title='{first_name}'))
        self.assertEqual(
            ctx.storage.client.upserts['crm_deals'][0]['solution_id'], 'sol2')
        # Чужой id решения → первое решение воронки (как раньше).
        ctx2 = _ctx()
        send_block.run_step_send(
            ctx2, 77, 'u1',
            _step(send_crm='TRUE', send_crm_solution='other'))
        self.assertEqual(
            ctx2.storage.client.upserts['crm_deals'][0]['solution_id'],
            'sol1')


# ---------------------------------------------------------------------------
# broadcast._tag_resolver — {теги} для каждого получателя
# ---------------------------------------------------------------------------

class TestBroadcastTagResolver(unittest.TestCase):
    def test_resolves_per_user(self):
        resolver = _tag_resolver(_FakeStorage(), {'f1': 'tok'})
        out = resolver({'type': 'text', 'text': 'Привет, {first_name}!'},
                       'f1', 'u1')
        self.assertEqual(out['text'], 'Привет, Аня!')

    def test_non_tagged_message_untouched_without_resolver_contract(self):
        # Без resolve_tags резолвер не создаётся — здесь просто проверка,
        # что провайдер не ломает poll.
        resolver = _tag_resolver(_FakeStorage(), {'f1': 'tok'})
        out = resolver({'type': 'poll', 'text': '',
                        'poll': {'question': '{first_name}, готовы?',
                                 'answers': ['да', 'нет']}},
                       'f1', 'u1')
        self.assertEqual(out['poll']['question'], 'Аня, готовы?')


if __name__ == '__main__':
    unittest.main()
