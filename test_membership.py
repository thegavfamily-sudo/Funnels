# ============================================================================
# test_membership.py — блокировки бота и отписки от канала (membership.py)
#
# Запуск:  python -m pytest test_membership.py
# ============================================================================

from __future__ import annotations

from types import SimpleNamespace

import membership
from telegram_api import TelegramAPI


# ---------------------------------------------------------------------------
# Фейки
# ---------------------------------------------------------------------------

def _row_key(filters: dict) -> tuple:
    funnel_id = str(filters.get('funnel_id') or '').replace('eq.', '', 1)
    user_id = str(filters.get('user_id') or '').replace('eq.', '', 1)
    return funnel_id, user_id


class FakeClient:
    """funnel_users в памяти: select_one/patch по (funnel_id, user_id)."""

    def __init__(self, rows: dict):
        self.rows = dict(rows)

    def select_one(self, table, columns='*', filters=None, order=None,
                   page_size=1):
        row = self.rows.get(_row_key(filters or {}))
        return dict(row) if row else None

    def patch(self, table, values: dict, filters: dict) -> int:
        key = _row_key(filters)
        if key not in self.rows:
            return 0
        row = self.rows[key]
        for field, value in values.items():
            if field == 'data':
                row['data'] = dict(value)
            else:
                row[field] = value
        return 1


class FakeStorage:
    def __init__(self, funnel_id='f1', channels=('@mychannel',), rows=None):
        self.funnel_id = funnel_id
        self.client = FakeClient(rows or {})
        # Шаг воронки с inline-клавиатурой и каналом подписки.
        self.steps_cache = {}
        for index, channel in enumerate(channels or (), start=1):
            self.steps_cache[f'{funnel_id}_{index}'] = SimpleNamespace(
                inline_keyboard={'channel': channel})
        self._users: dict = {}

    def get_user(self, funnel_id, user_id):
        key = (funnel_id, str(user_id))
        if key in self._users:
            return self._users[key]
        row = self.client.select_one(
            'funnel_users',
            filters={'funnel_id': f'eq.{funnel_id}', 'user_id': f'eq.{user_id}'},
        )
        self._users[key] = row
        return row

    def put_user(self, funnel_id, user_id, row):
        self._users[(funnel_id, str(user_id))] = row


def make_ctx(rows=None, channels=('@mychannel',)) -> SimpleNamespace:
    storage = FakeStorage(channels=channels, rows=rows)
    return SimpleNamespace(bot_id='bot1', funnel_id='f1', storage=storage)


# ---------------------------------------------------------------------------
# my_chat_member: блокировка / разблокировка бота
# ---------------------------------------------------------------------------

def test_blocked_sets_blocked_and_blocked_at():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'data': {}}}
    ctx = make_ctx(rows=rows)

    membership.handle_my_chat_member(
        ctx, {'from': {'id': 42}, 'new_chat_member': {'status': 'kicked'}})

    row = ctx.storage.client.rows[('f1', '42')]
    assert row['blocked'] is True
    assert row['data'].get('blocked_at'), 'data.blocked_at для графика Отток'


def test_unblocked_clears_blocked_flag():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'blocked': True,
                           'data': {'blocked_at': '2024-01-01T00:00:00'}}}
    ctx = make_ctx(rows=rows)

    membership.handle_my_chat_member(
        ctx, {'from': {'id': 42}, 'new_chat_member': {'status': 'member'}})

    assert ctx.storage.client.rows[('f1', '42')]['blocked'] is False


def test_blocked_unknown_user_creates_no_row():
    ctx = make_ctx(rows={})

    membership.handle_my_chat_member(
        ctx, {'from': {'id': 77}, 'new_chat_member': {'status': 'kicked'}})

    assert ctx.storage.client.rows == {}, 'строка пользователя не появилась'


# ---------------------------------------------------------------------------
# chat_member: отписка / возврат в канал воронки
# ---------------------------------------------------------------------------

def _chat_update(user_id, status, username='mychannel', chat_id=-1001):
    return {
        'chat': {'id': chat_id, 'type': 'channel', 'username': username},
        'user': {'id': user_id},
        'new_chat_member': {'status': status},
    }


def test_leave_channel_marks_unsubscribed():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'data': {}}}
    ctx = make_ctx(rows=rows)

    membership.handle_chat_member(ctx, _chat_update(42, 'left'))

    data = ctx.storage.client.rows[('f1', '42')]['data']
    assert data.get('unsubscribed') is True
    assert data.get('unsubscribed_at'), 'data.unsubscribed_at для графика'


def test_leave_foreign_channel_ignored():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'data': {}}}
    ctx = make_ctx(rows=rows)

    membership.handle_chat_member(ctx, _chat_update(42, 'left',
                                                    username='other_channel'))

    assert 'unsubscribed' not in ctx.storage.client.rows[('f1', '42')]['data']


def test_rejoin_channel_clears_unsubscribed():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1,
                           'data': {'unsubscribed': True,
                                    'unsubscribed_at': '2024-01-01T00:00:00'}}}
    ctx = make_ctx(rows=rows)

    membership.handle_chat_member(ctx, _chat_update(42, 'member'))

    data = ctx.storage.client.rows[('f1', '42')]['data']
    assert data.get('unsubscribed') is False
    assert data.get('resubscribed_at')


def test_leave_channel_matches_numeric_chat_id():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'data': {}}}
    ctx = make_ctx(rows=rows, channels=('-1001',))

    membership.handle_chat_member(ctx, _chat_update(42, 'left', username=None))

    data = ctx.storage.client.rows[('f1', '42')]['data']
    assert data.get('unsubscribed') is True


def test_leave_channel_unknown_user_no_row():
    ctx = make_ctx(rows={})

    membership.handle_chat_member(ctx, _chat_update(77, 'left'))

    assert ctx.storage.client.rows == {}


def test_channel_match_without_channel_config_is_noop():
    rows = {('f1', '42'): {'funnel_id': 'f1', 'user_id': '42',
                           'current_step': 1, 'data': {}}}
    ctx = make_ctx(rows=rows, channels=())

    membership.handle_chat_member(ctx, _chat_update(42, 'left'))

    assert 'unsubscribed' not in ctx.storage.client.rows[('f1', '42')]['data']


# ---------------------------------------------------------------------------
# getUpdates: allowed_updates (иначе Telegram не отдаёт chat_member)
# ---------------------------------------------------------------------------

def test_get_updates_sends_allowed_updates():
    api = TelegramAPI('test-token')
    captured = {}

    def fake_send(method, payload=None, files=None):
        captured['method'] = method
        captured['payload'] = payload or {}
        return {'ok': True, 'result': []}

    api.send_request = fake_send

    api.get_updates(offset=5, timeout=1,
                    allowed_updates=['message', 'chat_member'])

    assert captured['method'] == 'getUpdates'
    assert captured['payload']['offset'] == 5
    assert captured['payload']['allowed_updates'] == ['message', 'chat_member']


def test_get_updates_omits_allowed_updates_by_default():
    api = TelegramAPI('test-token')
    captured = {}

    def fake_send(method, payload=None, files=None):
        captured['payload'] = payload or {}
        return {'ok': True, 'result': []}

    api.send_request = fake_send

    api.get_updates(offset=1, timeout=1)

    assert 'allowed_updates' not in captured['payload']
