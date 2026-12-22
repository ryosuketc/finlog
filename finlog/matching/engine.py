from dataclasses import dataclass
import datetime
import itertools
from typing import Any, Callable, Dict, List, Optional
from finlog.config import FAMILY_CARDHOLDERS
from finlog.models.transaction import CreditCardTransaction, FinanceLogTransaction
from finlog.matching.strategies.base import BaseSimilarityStrategy
from finlog.matching.strategies.contains_strategy import SimpleContainsStrategy


# Zaim accounts per card, split by cardholder ("main" member or "family" member).
# Family members have no Paid account of their own; settled family charges
# live in the main member's Paid account.
CARD_ACCOUNT_MAPPINGS: Dict[str, Dict[str, Dict[str, List[str]]]] = {
    "ANA VISA Platinum": {
        "main": {"unpaid": ["ANA VISA Platinum Unpaid"], "paid": ["ANA VISA Platinum Paid"]},
        "family": {"unpaid": ["Yuri ANA VISA Platinum Unpaid"], "paid": ["ANA VISA Platinum Paid"]},
    },
    "Amex Proper": {
        "main": {"unpaid": ["Amex Proper Unpaid"], "paid": ["Amex Proper Paid"]},
        "family": {"unpaid": ["Yuri Amex Proper Unpaid"], "paid": ["Amex Proper Paid"]},
    },
}


def get_card_accounts(card_name: str, unpaid_only: bool = True, cardholder: Optional[str] = None) -> List[str]:
    """Return allowed Zaim accounts for a card name and cardholder based on unpaid_only flag."""
    holder_type = "family" if cardholder in FAMILY_CARDHOLDERS else "main"
    c_norm = card_name.lower()
    for key, holders in CARD_ACCOUNT_MAPPINGS.items():
        k_norm = key.lower()
        if k_norm in c_norm or c_norm in k_norm:
            mapping = holders[holder_type]
            if unpaid_only:
                return mapping["unpaid"]
            return mapping["unpaid"] + mapping["paid"]
    return []


@dataclass
class MatchedPair:
    card_tx: CreditCardTransaction
    zaim_tx: FinanceLogTransaction
    score: float


@dataclass
class BundledMatch:
    card_tx: CreditCardTransaction
    zaim_txs: List[FinanceLogTransaction]


@dataclass
class ReconciliationResult:
    matched_pairs: List[MatchedPair]
    bundled_matches: List[BundledMatch]
    unmatched_card_txs: List[CreditCardTransaction]
    zaim_view_entries: List[Dict[str, Any]]
    credit_view_entries: List[Dict[str, Any]]


class ReconciliationEngine:
    """Core engine for reconciling credit card transactions against Zaim transactions."""

    def __init__(
        self,
        similarity_strategy: Optional[BaseSimilarityStrategy] = None,
        match_window_days: int = 14,
        unpaid_only: bool = True,
    ):
        self.strategy = similarity_strategy or SimpleContainsStrategy()
        self.match_window_days = match_window_days
        self.unpaid_only = unpaid_only

    def reconcile(
        self,
        card_transactions: List[CreditCardTransaction],
        zaim_transactions: List[FinanceLogTransaction],
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> ReconciliationResult:
        if not card_transactions:
            return ReconciliationResult(
                matched_pairs=[],
                bundled_matches=[],
                unmatched_card_txs=[],
                zaim_view_entries=[self._format_zaim_view_entry(z, "Unmatched") for z in zaim_transactions],
                credit_view_entries=[],
            )

        # Calculate card statement date bounds
        card_dates = [c.date for c in card_transactions]
        min_card_date = min(card_dates) - datetime.timedelta(days=self.match_window_days)
        max_card_date = max(card_dates) + datetime.timedelta(days=self.match_window_days)

        # Phase 1: 1:1 matching
        matched_pairs = self._match_one_to_one(
            card_transactions, zaim_transactions, self._is_allowed_account, progress_callback
        )
        matched_card_ids = {p.card_tx.transaction_id for p in matched_pairs}
        matched_zaim_ids = {p.zaim_tx.transaction_id for p in matched_pairs}

        # Identify unmatched card transactions after Phase 1
        unmatched_card_txs = [c for c in card_transactions if c.transaction_id not in matched_card_ids]

        # Phase 2: Bundled (N:1) Matching for unmatched card transactions
        bundled_card_matches: Dict[str, List[str]] = {}
        bundled_zaim_matches: Dict[str, str] = {}
        bundled_matches: List[BundledMatch] = []

        for card_tx in unmatched_card_txs:
            allowed_accounts = get_card_accounts(card_tx.card_name, unpaid_only=self.unpaid_only, cardholder=card_tx.cardholder)

            # Filter candidate Zaim transactions (unmatched, exact account, exact date, broad merchant match)
            candidates = []
            for zaim_tx in zaim_transactions:
                if zaim_tx.transaction_id in matched_zaim_ids:
                    continue

                if allowed_accounts:
                    if zaim_tx.account not in allowed_accounts:
                        continue
                else:
                    if self.unpaid_only and "unpaid" not in (zaim_tx.account or "").lower():
                        continue
                    if not self._accounts_match(card_tx.card_name, zaim_tx.account):
                        continue

                # Exact Date Match
                if card_tx.date != zaim_tx.date:
                    continue

                # Broad Merchant Match using similarity strategy
                text_score = self.strategy.similarity(card_tx.payee_merchant, zaim_tx.payee_payer or "")
                if text_score < 0.4:
                    continue

                candidates.append(zaim_tx)

            if len(candidates) >= 2:
                matching_subset = self._find_matching_subset(candidates, card_tx.amount)
                if matching_subset:
                    matched_card_ids.add(card_tx.transaction_id)
                    z_ids = [z.transaction_id for z in matching_subset]
                    bundled_card_matches[card_tx.transaction_id] = z_ids
                    bundled_matches.append(BundledMatch(card_tx=card_tx, zaim_txs=matching_subset))
                    for z in matching_subset:
                        matched_zaim_ids.add(z.transaction_id)
                        bundled_zaim_matches[z.transaction_id] = card_tx.transaction_id

        # Update unmatched card transactions after Phase 2
        unmatched_card_txs = [c for c in card_transactions if c.transaction_id not in matched_card_ids]

        # Build Zaim View entries
        zaim_view_entries = []
        matched_pair_by_zaim_id = {pair.zaim_tx.transaction_id: pair for pair in matched_pairs}

        for zaim_tx in zaim_transactions:
            if zaim_tx.transaction_id in matched_pair_by_zaim_id:
                pair = matched_pair_by_zaim_id[zaim_tx.transaction_id]
                entry = self._format_zaim_view_entry(
                    zaim_tx,
                    status="Matched",
                    matched_id=pair.card_tx.transaction_id,
                )
            elif zaim_tx.transaction_id in bundled_zaim_matches:
                entry = self._format_zaim_view_entry(
                    zaim_tx,
                    status="Matched (Bundled)",
                    matched_id=bundled_zaim_matches[zaim_tx.transaction_id],
                )
            elif zaim_tx.date < min_card_date or zaim_tx.date > max_card_date:
                entry = self._format_zaim_view_entry(zaim_tx, status="Out of Statement Scope")
            else:
                entry = self._format_zaim_view_entry(zaim_tx, status="Unmatched")
            zaim_view_entries.append(entry)

        # Build Credit View entries
        credit_view_entries = []
        matched_pair_by_card_id = {pair.card_tx.transaction_id: pair for pair in matched_pairs}

        for card_tx in card_transactions:
            if card_tx.transaction_id in matched_pair_by_card_id:
                pair = matched_pair_by_card_id[card_tx.transaction_id]
                entry = self._format_credit_view_entry(
                    card_tx,
                    status="Matched",
                    matched_id=pair.zaim_tx.transaction_id,
                )
            elif card_tx.transaction_id in bundled_card_matches:
                z_ids_str = ", ".join(bundled_card_matches[card_tx.transaction_id])
                entry = self._format_credit_view_entry(
                    card_tx,
                    status="Matched (Bundled)",
                    matched_id=z_ids_str,
                )
            else:
                entry = self._format_credit_view_entry(card_tx, status="Unmatched")
            credit_view_entries.append(entry)

        # Sort Credit View entries by cardholder first, then by date in ASC order
        credit_view_entries.sort(key=lambda x: (x.get("cardholder") or "", x.get("date") or ""))

        return ReconciliationResult(
            matched_pairs=matched_pairs,
            bundled_matches=bundled_matches,
            unmatched_card_txs=unmatched_card_txs,
            zaim_view_entries=zaim_view_entries,
            credit_view_entries=credit_view_entries,
        )

    def _match_one_to_one(
        self,
        card_transactions: List[CreditCardTransaction],
        zaim_transactions: List[FinanceLogTransaction],
        account_ok: Callable[[CreditCardTransaction, FinanceLogTransaction], bool],
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> List[MatchedPair]:
        """Pair card and Zaim transactions 1:1, assigning the best-scoring pairs first."""
        candidates = []
        total_cards = len(card_transactions)
        for c_idx, card_tx in enumerate(card_transactions):
            if progress_callback:
                progress_callback(c_idx + 1, total_cards)
            for z_idx, zaim_tx in enumerate(zaim_transactions):
                if not account_ok(card_tx, zaim_tx):
                    continue
                if abs(card_tx.amount) != abs(zaim_tx.amount):
                    continue
                date_diff = abs((card_tx.date - zaim_tx.date).days)
                if date_diff > self.match_window_days:
                    continue
                text_score = self.strategy.similarity(card_tx.payee_merchant, zaim_tx.payee_payer or "")
                total_score = (0.4 * self._date_score(date_diff)) + (0.6 * text_score)
                if total_score >= 0.4:
                    candidates.append((total_score, c_idx, z_idx))

        candidates.sort(key=lambda x: (-x[0], x[1], x[2]))
        used_cards, used_zaims = set(), set()
        pairs = []
        for score, c_idx, z_idx in candidates:
            if c_idx in used_cards or z_idx in used_zaims:
                continue
            used_cards.add(c_idx)
            used_zaims.add(z_idx)
            pairs.append((c_idx, MatchedPair(card_tx=card_transactions[c_idx], zaim_tx=zaim_transactions[z_idx], score=score)))
        return [pair for _, pair in sorted(pairs, key=lambda x: x[0])]

    def _date_score(self, date_diff: int) -> float:
        """Score from 1.0 (same day) down toward 0.0 at the edge of the match window."""
        return 1.0 - date_diff / (self.match_window_days + 1)

    def _is_allowed_account(self, card_tx: CreditCardTransaction, zaim_tx: FinanceLogTransaction) -> bool:
        """Check that the Zaim account belongs to the card and cardholder."""
        allowed_accounts = get_card_accounts(card_tx.card_name, unpaid_only=self.unpaid_only, cardholder=card_tx.cardholder)
        if allowed_accounts:
            return zaim_tx.account in allowed_accounts
        if self.unpaid_only and "unpaid" not in (zaim_tx.account or "").lower():
            return False
        return self._accounts_match(card_tx.card_name, zaim_tx.account)

    def _accounts_match(self, card_name: str, zaim_account: str) -> bool:
        """Check if zaim_account corresponds to card_name."""
        c_norm = card_name.lower().replace(" ", "")
        z_norm = zaim_account.lower().replace(" ", "")

        if "amex" in c_norm and "amex" in z_norm:
            return True
        if "visa" in c_norm and "visa" in z_norm:
            return True
        return c_norm in z_norm or z_norm in c_norm

    def _format_zaim_view_entry(
        self,
        zaim_tx: FinanceLogTransaction,
        status: str,
        matched_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        d = zaim_tx.to_dict()
        d["match_status"] = status
        d["matched_transaction_id"] = matched_id or ""
        return d

    def _find_matching_subset(
        self, candidates: List[FinanceLogTransaction], target_amount: int, max_size: int = 5
    ) -> Optional[List[FinanceLogTransaction]]:
        """Find a subset of candidate Zaim transactions (size 2 to max_size) summing to target_amount."""
        target = abs(target_amount)
        for k in range(2, min(len(candidates), max_size) + 1):
            for combo in itertools.combinations(candidates, k):
                if abs(sum(z.amount for z in combo)) == target:
                    return list(combo)
        return None

    def _format_credit_view_entry(
        self,
        card_tx: CreditCardTransaction,
        status: str,
        matched_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        d = card_tx.to_dict()
        d["match_status"] = status
        d["matched_transaction_id"] = matched_id or ""
        return d
