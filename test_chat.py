# ============================================================================
# test_chat.py — чат «Чат-бот»: входящие и воркер исходящих (chat.py)
#
# Запуск:  python -m pytest test_chat.py
# ============================================================================

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import chat


# ---------------------------------------------------------------------------
# Фейки
# ---------------------------------------------------------------------------

def _match(row: dict, filters: dict) -> bool:
    for key, raw in (filters or {}).items():
        op, _, value = str(raw).partition('.')
        if op == 'eq' and str(row.get(key)) != value:
            return False
    return True


class FakeClient:
    def __init__(self, messages=None, funnels=None):
        self.messages = [dict(m) for m in (messages or [])]
        self.funnels = [dict(f) for f in (funnels or [])]
        self.patches = []

    def upsert(self, table, rows):
        assert table == 'chat_messages'
        for row in rows:
            self.messages.append(dict(row))

    def select(self, table, columns='*', filters=None, order=None,
               page_size=1000):
        if table == 'chat_messages':
            out = [dict(m) for m in self.messages
                   if _match(m, filters or {})]
            if order and 'desc' in str(order):
                out.reverse()
            return out[:page_size]
        if table == 'funnels':
            return [dict(f) for f in self.funnels]
        return []

    def patch(self, table, values, filters):
        self.patches.append((table, dict(values), dict(filters)))
        if table != 'chat_messages':
            return 1
        for row in self.messages:
            if _match(row, filters):
                row.update(values)
                return 1
        return 0


class FakeTelegram:
    """TelegramAPI-подмена: scripted-ответы + запись отправленного."""

    results: list = []
    sent: list = []

    def __init__(self, token):
        self.token = token

    def send_request(self, method, payload=None, files=None):
        type(self).sent.append((self.token, method, payload or {}))
        if type(self).results:
            return type(self).results.pop(0)
        return {'ok': True, 'result': {'message_id': 1}}


def _ctx(client, chat_cfg=None) -> SimpleNamespace:
    storage = SimpleNamespace(
        client=client,
        get_chat_cfg=lambda funnel_id: dict(chat_cfg or {}),
    )
    return SimpleNamespace(funnel_id='f1', storage=storage)


def _use_fake_telegram():
    original = chat.TelegramAPI
    chat.TelegramAPI = FakeTelegram
    FakeTelegram.results = []
    FakeTelegram.sent = []
    return original


# ---------------------------------------------------------------------------
# Входящие
# ---------------------------------------------------------------------------

def test_log_incoming_writes_row():
    client = FakeClient()
    chat.log_incoming(_ctx(client), 42, '  Здравствуйте!  ')
    row = client.messages[0]
    assert row['funnel_id'] == 'f1'
    assert row['user_id'] == '42'
    assert row['direction'] == 'in'
    assert row['status'] == 'sent'
    assert row['text'] == 'Здравствуйте!'
    assert row['id']


def test_log_incoming_skips_empty():
    client = FakeClient()
    chat.log_incoming(_ctx(client), 42, '   ')
    chat.log_incoming(_ctx(client), None, 'текст')
    assert client.messages == []


def test_log_incoming_swallows_client_error():
    class Broken:
        def upsert(self, table, rows):
            raise RuntimeError('down')

    ctx = SimpleNamespace(funnel_id='f1', storage=SimpleNamespace(client=Broken()))
    chat.log_incoming(ctx, 42, 'текст')  # не должно упасть


# ---------------------------------------------------------------------------
# Автоответы (funnel.data.chat)
# ---------------------------------------------------------------------------

_OFFLINE_CFG = {
    'enabled': True,
    'offlineEnabled': True,
    'offlineText': 'Мы закрыты, ответим утром',
    'hoursStart': '09:00',
    'hoursEnd': '18:00',
}


def test_auto_greeting_on_first_message():
    client = FakeClient()
    ctx = _ctx(client, chat_cfg={'enabled': True, 'greeting': 'Привет!'})
    chat.log_incoming(ctx, 42, 'Алло')

    assert len(client.messages) == 2, 'входящее + автоответ'
    incoming, auto = client.messages
    assert incoming['direction'] == 'in'
    assert auto['direction'] == 'out'
    assert auto['status'] == 'pending'
    assert auto['auto'] is True
    assert auto['text'] == 'Привет!'


def test_auto_greeting_only_on_first_message():
    client = FakeClient(messages=[
        {'id': 'm0', 'funnel_id': 'f1', 'user_id': '42',
         'direction': 'in', 'text': 'старое'},
    ])
    ctx = _ctx(client, chat_cfg={'enabled': True, 'greeting': 'Привет!'})
    chat.log_incoming(ctx, 42, 'Ещё раз')

    assert len(client.messages) == 2
    assert client.messages[-1]['direction'] == 'in', 'приветствие только один раз'


def test_auto_disabled_no_reply():
    client = FakeClient()
    ctx = _ctx(client, chat_cfg={'enabled': False, 'greeting': 'Привет!'})
    chat.log_incoming(ctx, 42, 'Алло')

    assert len(client.messages) == 1


def test_offline_reply_outside_hours():
    client = FakeClient()
    ctx = _ctx(client, chat_cfg=_OFFLINE_CFG)
    original_now = chat._now
    chat._now = lambda: datetime(2026, 1, 5, 23, 30)  # ночью, вне 09–18
    try:
        chat.log_incoming(ctx, 42, 'Алло')
    finally:
        chat._now = original_now

    assert len(client.messages) == 2
    auto = client.messages[-1]
    assert auto['direction'] == 'out'
    assert auto['text'] == 'Мы закрыты, ответим утром'
    assert auto['auto'] is True
    assert auto['status'] == 'pending'


def test_offline_not_repeated_after_our_reply():
    client = FakeClient(messages=[
        {'id': 'm0', 'funnel_id': 'f1', 'user_id': '42',
         'direction': 'in', 'text': '1'},
        {'id': 'm1', 'funnel_id': 'f1', 'user_id': '42',
         'direction': 'out', 'text': '2'},
    ])
    ctx = _ctx(client, chat_cfg=_OFFLINE_CFG)
    original_now = chat._now
    chat._now = lambda: datetime(2026, 1, 5, 23, 30)
    try:
        chat.log_incoming(ctx, 42, '3')
    finally:
        chat._now = original_now

    assert len(client.messages) == 3, 'мы отвечали последними — без авто'
    assert client.messages[-1]['direction'] == 'in'


def test_no_offline_reply_inside_hours():
    client = FakeClient(messages=[
        {'id': 'm0', 'funnel_id': 'f1', 'user_id': '42',
         'direction': 'in', 'text': 'старое'},
    ])
    ctx = _ctx(client, chat_cfg=_OFFLINE_CFG)
    original_now = chat._now
    chat._now = lambda: datetime(2026, 1, 5, 12, 0)  # рабочее время
    try:
        chat.log_incoming(ctx, 42, 'вопрос')
    finally:
        chat._now = original_now

    assert len(client.messages) == 2
    assert client.messages[-1]['direction'] == 'in'


def test_outside_hours_rules():
    day = {'hoursStart': '09:00', 'hoursEnd': '18:00'}
    assert chat._outside_hours(day, datetime(2026, 1, 5, 8, 59)) is True
    assert chat._outside_hours(day, datetime(2026, 1, 5, 9, 0)) is False
    assert chat._outside_hours(day, datetime(2026, 1, 5, 17, 59)) is False
    assert chat._outside_hours(day, datetime(2026, 1, 5, 18, 0)) is True

    # Окно через полночь.
    night = {'hoursStart': '22:00', 'hoursEnd': '09:00'}
    assert chat._outside_hours(night, datetime(2026, 1, 5, 23, 0)) is False
    assert chat._outside_hours(night, datetime(2026, 1, 5, 5, 0)) is False
    assert chat._outside_hours(night, datetime(2026, 1, 5, 12, 0)) is True

    # Часы не заданы — «вне часов» нет.
    assert chat._outside_hours({}, datetime(2026, 1, 5, 3, 0)) is False
    assert chat._outside_hours(
        {'hoursStart': '09:00', 'hoursEnd': '09:00'},
        datetime(2026, 1, 5, 3, 0)) is False


# ---------------------------------------------------------------------------
# Воркер исходящих
# ---------------------------------------------------------------------------

def test_tick_sends_pending_and_marks_sent():
    client = FakeClient(
        messages=[{'id': 'm1', 'funnel_id': 'f1', 'user_id': '42',
                   'text': 'Ответ оператора', 'status': 'pending'}],
        funnels=[{'id': 'f1', 'token': 'TOK1'}],
    )
    original = _use_fake_telegram()
    try:
        chat._tick(SimpleNamespace(client=client))
    finally:
        chat.TelegramAPI = original

    assert client.messages[0]['status'] == 'sent'
    token, method, payload = FakeTelegram.sent[0]
    assert token == 'TOK1'
    assert method == 'sendMessage'
    assert payload['text'] == 'Ответ оператора'
    assert payload['chat_id'] == '42'


def test_tick_403_marks_blocked_and_failed():
    client = FakeClient(
        messages=[{'id': 'm1', 'funnel_id': 'f1', 'user_id': '42',
                   'text': 'Ответ', 'status': 'pending'}],
        funnels=[{'id': 'f1', 'token': 'TOK1'}],
    )
    original = _use_fake_telegram()
    FakeTelegram.results = [{'ok': False, 'error_code': 403,
                             'description': 'Forbidden: bot was blocked'}]
    try:
        chat._tick(SimpleNamespace(client=client))
    finally:
        chat.TelegramAPI = original

    assert client.messages[0]['status'] == 'failed'
    blocked = [p for p in client.patches if p[0] == 'funnel_users']
    assert blocked and blocked[0][1] == {'blocked': True}


def test_tick_without_token_fails():
    client = FakeClient(
        messages=[{'id': 'm1', 'funnel_id': 'f1', 'user_id': '42',
                   'text': 'Ответ', 'status': 'pending'}],
        funnels=[],
    )
    chat._tick(SimpleNamespace(client=client))
    assert client.messages[0]['status'] == 'failed'


def test_tick_skips_rows_claimed_by_other_worker():
    client = FakeClient(
        messages=[{'id': 'm1', 'funnel_id': 'f1', 'user_id': '42',
                   'text': 'Ответ', 'status': 'sending'}],
        funnels=[{'id': 'f1', 'token': 'TOK1'}],
    )
    original = _use_fake_telegram()
    try:
        chat._tick(SimpleNamespace(client=client))
    finally:
        chat.TelegramAPI = original

    assert FakeTelegram.sent == [], 'sending-строку не трогаем'
    assert client.messages[0]['status'] == 'sending'


def test_tick_nothing_pending():
    client = FakeClient()
    original = _use_fake_telegram()
    try:
        chat._tick(SimpleNamespace(client=client))
    finally:
        chat.TelegramAPI = original
    assert FakeTelegram.sent == []
