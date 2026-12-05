# ============================================================================
# payments.py — шаг «Оплата»: подтверждение счёта и запись платежа
#
# Схема (Telegram Bot Payments + ЮKassa):
#   шаг «Оплата» → sendInvoice (steps.send_payment_message)
#   → pre_checkout_query (сверка суммы) → ответ ok
#   → successful_payment → запись в payments (type=card, status=success)
#   → секция «Отправить» шага + переход на следующий шаг.
# Платежи мини-аппа (edge function) пишутся туда же с type=sbp.
# ============================================================================

from __future__ import annotations

import logging
import uuid
from typing import Any, Optional

import send_block
import steps
import users
from storage import BotContext

logger = logging.getLogger('payments')


def _payload_parts(payload: str) -> Optional[tuple[str, int]]:
    """'pay:<funnel_id>:<step>[:<user>]' → (funnel_id, step); иначе None."""
    parts = str(payload or '').split(':')
    if len(parts) < 3 or parts[0] != 'pay':
        return None
    try:
        return parts[1], int(parts[2])
    except (ValueError, TypeError):
        return None


def handle_pre_checkout(ctx: BotContext, query: dict) -> None:
    """Сверка счёта перед списанием: своя воронка + сумма совпадает."""
    query_id = str(query.get('id') or '')
    parts = _payload_parts(query.get('invoice_payload'))
    ok = False
    error = 'Счёт устарел — запросите новый.'

    if parts and parts[0] == ctx.funnel_id:
        step_number = parts[1]
        step = steps.StepManager.get_step_data(ctx, step_number)
        total = query.get('total_amount')
        currency = str(query.get('currency') or '')
        if step and step.payment and step.payment.amount > 0:
            expected = int(round(step.payment.amount * 100))
            if currency == step.payment.currency and total == expected:
                ok = True
            else:
                error = 'Сумма счёта изменилась — запросите новый счёт.'
        elif step is None:
            error = 'Шаг оплаты не найден в воронке.'

    if not ok:
        logger.warning('[preCheckout] отклонён: payload=%s ok=%s',
                       query.get('invoice_payload'), ok)
    ctx.tg.answer_pre_checkout_query(query_id, ok=ok,
                                     error_message='' if ok else error)


def _record_payment(ctx: BotContext, funnel_step: int, user_id: Any,
                    amount_minor: int, currency: str,
                    charge_id: str) -> None:
    """Строка в payments: id от charge_id → повторная доставка не дублирует."""
    amount = round((amount_minor or 0) / 100.0, 2)
    payment_id = f'tg:{charge_id}' if charge_id else str(uuid.uuid4())
    note = (f'{ctx.funnel_name or ctx.funnel_id} · шаг {funnel_step} · '
            f'Telegram · {currency} {amount:.2f}')
    row = {
        'id': payment_id,
        'account_id': str(ctx.config.get('account_id') or ''),
        'amount': amount,
        'direction': 'in',
        'note': note,
        'created_by': f'tg:{user_id}' if user_id else 'telegram',
        'type': 'card',
        'status': 'success',
        'funnel_id': ctx.funnel_id,
        'user_id': str(user_id or ''),
        'provider': 'telegram_yookassa',
    }
    try:
        ctx.storage.client.upsert('payments', [row])
    except Exception as error:  # noqa: BLE001 — платёж прошёл, не роняем шаг
        logger.error('[payment] не записан платёж %s: %s', payment_id, error)


def handle_successful_payment(ctx: BotContext, message: dict) -> None:
    """successful_payment: запись платежа + переход на следующий шаг."""
    sp = message.get('successful_payment') or {}
    user = message.get('from') or {}
    user_id = user.get('id')
    chat_id = message['chat']['id']

    amount_minor = int(sp.get('total_amount') or 0)
    currency = str(sp.get('currency') or '')
    charge_id = str(sp.get('telegram_payment_charge_id') or '')

    current_step = users.get_user_state(ctx, user_id)
    step = steps.StepManager.get_step_data(ctx, current_step)

    _record_payment(ctx, current_step, user_id, amount_minor, currency,
                    charge_id)
    logger.info('[payment] оплата %s %s/100 (шаг %s, юзер %s)',
                currency, amount_minor, current_step, user_id)

    if step is None or step.type != 'payment':
        return

    # Секция «Отправить»: шаг пройден (как после ответа input/dice/poll).
    send_block.run_step_send(ctx, chat_id, user_id, step)

    # Явный '0' в поле «Следующий шаг» — конец воронки; иначе next или
    # последовательный шаг (StepManager.get_next_step).
    next_step = 0 if step.next == 0 else \
        steps.StepManager.get_next_step(ctx, current_step)
    if next_step > 0:
        users.set_user_state(ctx, user_id, next_step)
        steps.send_step_message(ctx, chat_id, next_step, user_id)
    else:
        steps.complete_funnel(ctx, user_id, chat_id)
