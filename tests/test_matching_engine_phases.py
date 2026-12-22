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


def _credit_entry(result, tx_id):
    return next(e for e in result.credit_view_entries if e["transaction_id"] == tx_id)


def test_bundle_matches_one_order_logged_days_before_the_charge():
    card = _card("AMEX-00001", D(2026, 12, 6), 15785)
    zaims = [
        _zaim(f"ZAIM-0000{i}", D(2026, 12, 4), amount)
        for i, amount in enumerate([1092, 585, 1552, 11016, 1540], start=1)
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Matched (Bundled)"
    assert entry["matched_transaction_id"] == "ZAIM-00001, ZAIM-00002, ZAIM-00003, ZAIM-00004, ZAIM-00005"


def test_bundle_matches_up_to_ten_items():
    amounts = [799, 6458, 1519, 2083, 770, 982, 2990, 6990, 500, 400]
    card = _card("AMEX-00001", D(2026, 12, 12), sum(amounts))
    zaims = [_zaim(f"ZAIM-{i:05d}", D(2026, 12, 11), amount) for i, amount in enumerate(amounts, start=1)]

    result = ReconciliationEngine().reconcile([card], zaims)

    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Matched (Bundled)"
    assert len(result.bundled_matches[0].zaim_txs) == 10


def test_bundle_leaves_unused_items_of_the_same_day_unmatched():
    card = _card("AMEX-00001", D(2026, 12, 3), 4447)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 1), 2496),
        _zaim("ZAIM-00002", D(2026, 12, 1), 1951),
        _zaim("ZAIM-00003", D(2026, 12, 1), 8955),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    assert _credit_entry(result, "AMEX-00001")["matched_transaction_id"] == "ZAIM-00001, ZAIM-00002"
    statuses = {z["transaction_id"]: z["match_status"] for z in result.zaim_view_entries}
    assert statuses["ZAIM-00003"] == "Unmatched"


def test_bundle_does_not_combine_items_from_different_days():
    card = _card("AMEX-00001", D(2026, 12, 5), 3000)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 1), 1000),
        _zaim("ZAIM-00002", D(2026, 12, 2), 2000),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    assert result.bundled_matches == []
    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Unmatched"


def test_bundle_does_not_combine_items_from_different_accounts():
    card = _card("AMEX-00001", D(2026, 12, 5), 3000)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 1), 1000, account="Amex Proper Unpaid"),
        _zaim("ZAIM-00002", D(2026, 12, 1), 2000, account="Amex Proper Paid"),
    ]

    result = ReconciliationEngine(unpaid_only=False).reconcile([card], zaims)

    assert result.bundled_matches == []


def test_bundle_prefers_the_day_closest_to_the_charge():
    card = _card("AMEX-00001", D(2026, 12, 10), 300)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 3), 120),
        _zaim("ZAIM-00002", D(2026, 12, 3), 180),
        _zaim("ZAIM-00003", D(2026, 12, 9), 100),
        _zaim("ZAIM-00004", D(2026, 12, 9), 200),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    assert _credit_entry(result, "AMEX-00001")["matched_transaction_id"] == "ZAIM-00003, ZAIM-00004"


def test_bundle_with_two_different_item_sets_is_flagged_for_review():
    card = _card("AMEX-00001", D(2026, 12, 10), 300)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 9), 100),
        _zaim("ZAIM-00002", D(2026, 12, 9), 200),
        _zaim("ZAIM-00003", D(2026, 12, 9), 120),
        _zaim("ZAIM-00004", D(2026, 12, 9), 180),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Matched (Bundled, review)"
    assert entry["matched_transaction_id"] == "ZAIM-00001, ZAIM-00002"
    statuses = {z["transaction_id"]: z["match_status"] for z in result.zaim_view_entries}
    assert statuses["ZAIM-00001"] == "Matched (Bundled, review)"


def test_bundle_with_same_amounts_swapped_is_not_flagged():
    # Two identical 999 items make two index sets but one set of amounts.
    card = _card("AMEX-00001", D(2026, 11, 23), 2749)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 11, 23), 999),
        _zaim("ZAIM-00002", D(2026, 11, 23), 999),
        _zaim("ZAIM-00003", D(2026, 11, 23), 1750),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Matched (Bundled)"


def test_bundle_ignores_zero_amount_entries():
    card = _card("AMEX-00001", D(2026, 12, 13), 6969)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 13), 4090),
        _zaim("ZAIM-00002", D(2026, 12, 13), 999),
        _zaim("ZAIM-00003", D(2026, 12, 13), 0),
        _zaim("ZAIM-00004", D(2026, 12, 13), 1880),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Matched (Bundled)"
    assert entry["matched_transaction_id"] == "ZAIM-00001, ZAIM-00002, ZAIM-00004"


def test_bundle_picks_the_set_with_the_fewest_items():
    card = _card("AMEX-00001", D(2026, 12, 10), 300)
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 9), 50),
        _zaim("ZAIM-00002", D(2026, 12, 9), 100),
        _zaim("ZAIM-00003", D(2026, 12, 9), 150),
        _zaim("ZAIM-00004", D(2026, 12, 9), 200),
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Matched (Bundled, review)"
    assert entry["matched_transaction_id"] == "ZAIM-00002, ZAIM-00004"


def test_bundle_goes_to_the_charge_closest_to_the_order_date():
    # Both charges fit the 12/01 order. The first card is 12 days from it and
    # the second card only 1 day, so the second card gets it.
    cards = [
        _card("AMEX-00001", D(2026, 12, 13), 300),
        _card("AMEX-00002", D(2026, 12, 2), 300),
    ]
    zaims = [
        _zaim("ZAIM-00001", D(2026, 12, 1), 100),
        _zaim("ZAIM-00002", D(2026, 12, 1), 200),
    ]

    result = ReconciliationEngine().reconcile(cards, zaims)

    assert [b.card_tx.transaction_id for b in result.bundled_matches] == ["AMEX-00002"]
    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Unmatched"


def _fee_card(tx_id, date, amount, merchant, cardholder="TARO YAMADA", process_date=D(2026, 12, 21)):
    card = _card(tx_id, date, amount, merchant=merchant, cardholder=cardholder)
    card.process_date = process_date
    return card


def _fee_cards():
    return [
        _fee_card("AMEX-00001", D(2026, 12, 21), 1000, "基本カード月会費"),
        _fee_card("AMEX-00002", D(2026, 12, 21), 150, "消費税"),
        # Family fee: used on 11/22 but processed with the others on 12/21.
        _fee_card("AMEX-00003", D(2026, 11, 22), 500, "家族カード月会費", cardholder="HANAKO YAMADA"),
    ]


def test_fee_rows_processed_together_match_one_zaim_fee_entry(monkeypatch):
    from finlog.matching import engine

    monkeypatch.setattr(engine, "FAMILY_CARDHOLDERS", frozenset({"HANAKO YAMADA"}))
    zaim = _zaim("ZAIM-00001", D(2026, 12, 21), 1650, payee="American Express")
    zaim.subcategory = "会費"

    result = ReconciliationEngine().reconcile(_fee_cards(), [zaim])

    for tx_id in ("AMEX-00001", "AMEX-00002", "AMEX-00003"):
        entry = _credit_entry(result, tx_id)
        assert entry["match_status"] == "Matched (Fee bundle)"
        assert entry["matched_transaction_id"] == "ZAIM-00001"
    zaim_entry = result.zaim_view_entries[0]
    assert zaim_entry["match_status"] == "Matched (Fee bundle)"
    assert zaim_entry["matched_transaction_id"] == "AMEX-00001, AMEX-00002, AMEX-00003"
    assert result.unmatched_card_txs == []


def test_fee_rows_stay_unmatched_when_no_zaim_entry_has_their_total():
    zaim = _zaim("ZAIM-00001", D(2026, 12, 21), 1150, payee="American Express")

    result = ReconciliationEngine().reconcile(_fee_cards(), [zaim])

    assert result.fee_bundle_matches == []
    assert len(result.unmatched_card_txs) == 3


def test_fee_bundle_prefers_a_zaim_entry_marked_as_a_fee():
    cards = _fee_cards()[:2]
    other = _zaim("ZAIM-00001", D(2026, 12, 21), 1150, payee="Store")
    fee = _zaim("ZAIM-00002", D(2026, 12, 18), 1150, payee="American Express")
    fee.tag_raw = "American Express Green 年会費 #ryosuke"

    result = ReconciliationEngine().reconcile(cards, [other, fee])

    assert [m.zaim_tx.transaction_id for m in result.fee_bundle_matches] == ["ZAIM-00002"]


def test_fee_bundle_does_not_take_purchases():
    cards = [
        _fee_card("AMEX-00001", D(2026, 12, 21), 1000, "アマゾン JP マーケットプレイス"),
        _fee_card("AMEX-00002", D(2026, 12, 21), 150, "消費税"),
    ]
    zaim = _zaim("ZAIM-00001", D(2026, 12, 21), 1150, payee="American Express")

    result = ReconciliationEngine().reconcile(cards, [zaim])

    assert result.fee_bundle_matches == []


def test_fallback_suggests_an_entry_logged_on_another_account(monkeypatch):
    from finlog.matching import engine

    monkeypatch.setattr(engine, "FAMILY_CARDHOLDERS", frozenset({"HANAKO YAMADA"}))
    card = _card("AMEX-00001", D(2026, 12, 21), 1579, cardholder="HANAKO YAMADA")
    zaim = _zaim("ZAIM-00001", D(2026, 12, 21), 1579, account="Yuri ANA VISA Platinum Unpaid")

    result = ReconciliationEngine().reconcile([card], [zaim])

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Candidate (other account)"
    assert entry["matched_transaction_id"] == "ZAIM-00001 (Yuri ANA VISA Platinum Unpaid)"
    assert result.zaim_view_entries[0]["match_status"] == "Candidate (other account)"
    assert result.zaim_view_entries[0]["matched_transaction_id"] == "AMEX-00001"
    assert result.matched_pairs == []
    assert [c.transaction_id for c in result.unmatched_card_txs] == ["AMEX-00001"]
    assert [m.card_tx.transaction_id for m in result.candidate_matches] == ["AMEX-00001"]


def test_fallback_suggests_a_bundle_logged_on_another_account():
    card = _card("AMEX-00001", D(2026, 12, 17), 2217)
    zaims = [
        _zaim(f"ZAIM-0000{i}", D(2026, 12, 16), amount, account="ANA VISA Platinum Unpaid")
        for i, amount in enumerate([710, 556, 951], start=1)
    ]

    result = ReconciliationEngine().reconcile([card], zaims)

    entry = _credit_entry(result, "AMEX-00001")
    assert entry["match_status"] == "Candidate (other account)"
    assert entry["matched_transaction_id"] == (
        "ZAIM-00001 (ANA VISA Platinum Unpaid), ZAIM-00002 (ANA VISA Platinum Unpaid), "
        "ZAIM-00003 (ANA VISA Platinum Unpaid)"
    )


def test_fallback_does_not_touch_charges_matched_on_their_own_account():
    card = _card("AMEX-00001", D(2026, 12, 10), 4800)
    own = _zaim("ZAIM-00001", D(2026, 12, 10), 4800)
    other = _zaim("ZAIM-00002", D(2026, 12, 10), 4800, account="ANA VISA Platinum Unpaid")

    result = ReconciliationEngine().reconcile([card], [own, other])

    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Matched"
    assert result.candidate_matches == []
    statuses = {z["transaction_id"]: z["match_status"] for z in result.zaim_view_entries}
    assert statuses["ZAIM-00002"] == "Unmatched"


def test_fallback_ignores_transfers_and_income():
    card = _card("AMEX-00001", D(2026, 12, 10), 4800)
    transfer = _zaim("ZAIM-00001", D(2026, 12, 10), 4800, account="transfer")
    transfer.type = "transfer"
    income = _zaim("ZAIM-00002", D(2026, 12, 10), 4800, account="ソニー銀行")
    income.type = "income"

    result = ReconciliationEngine().reconcile([card], [transfer, income])

    assert result.candidate_matches == []
    assert _credit_entry(result, "AMEX-00001")["match_status"] == "Unmatched"
