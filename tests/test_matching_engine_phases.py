import datetime

import pytest

from finlog.matching.engine import ReconciliationEngine
from finlog.models.transaction import CreditCardTransaction, FinanceLogTransaction


def _card(tx_id, date, amount, merchant="アマゾン JP マーケットプレイス", cardholder="TARO YAMADA"):
    return CreditCardTransaction(
        transaction_id=tx_id,
        card_name="Amex Proper",
        date=date,
        amount=amount,
        payee_merchant=merchant,
        cardholder=cardholder,
    )


def _zaim(tx_id, date, amount, account="Amex Proper Unpaid", payee="Amazon"):
    return FinanceLogTransaction(
        transaction_id=tx_id,
        platform="Zaim",
        type="expense",
        date=date,
        year=date.strftime("%Y"),
        month=date.strftime("%Y-%m"),
        account=account,
        amount=amount,
        payee_payer=payee,
    )


D = datetime.date


@pytest.mark.parametrize("days_apart", [8, 11, 14])
def test_one_to_one_matches_up_to_the_full_window(days_apart):
    card = _card("AMEX-00001", D(2026, 12, 15), 2556)
    zaim = _zaim("ZAIM-00001", D(2026, 12, 15) - datetime.timedelta(days=days_apart), 2556)

    result = ReconciliationEngine(match_window_days=14).reconcile([card], [zaim])

    assert [(p.card_tx.transaction_id, p.zaim_tx.transaction_id) for p in result.matched_pairs] == [
        ("AMEX-00001", "ZAIM-00001")
    ]


def test_one_to_one_rejects_dates_outside_the_window():
    card = _card("AMEX-00001", D(2026, 12, 15), 2556)
    zaim = _zaim("ZAIM-00001", D(2026, 11, 30), 2556)  # 15 days before

    result = ReconciliationEngine(match_window_days=14).reconcile([card], [zaim])

    assert result.matched_pairs == []
    assert [c.transaction_id for c in result.unmatched_card_txs] == ["AMEX-00001"]


def test_default_window_is_fourteen_days():
    card = _card("AMEX-00001", D(2026, 12, 12), 8955)
    zaim = _zaim("ZAIM-00001", D(2026, 12, 1), 8955)  # 11 days before

    result = ReconciliationEngine().reconcile([card], [zaim])

    assert len(result.matched_pairs) == 1


def test_one_to_one_assigns_closest_pairs_first_regardless_of_card_order():
    # The first card is one day from z1 and two days from z2. The second card is
    # on the same day as z1, so z1 belongs to it.
    cards = [
        _card("AMEX-00001", D(2026, 12, 15), 999),
        _card("AMEX-00002", D(2026, 12, 14), 999),
    ]
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 14), 999),
        _zaim("ZAIM-00002", D(2026, 12, 17), 999),
    ]

    result = ReconciliationEngine(match_window_days=14).reconcile(cards, zaims)

    pairs = {p.card_tx.transaction_id: p.zaim_tx.transaction_id for p in result.matched_pairs}
    assert pairs == {"AMEX-00001": "ZAIM-00002", "AMEX-00002": "ZAIM-00001"}
