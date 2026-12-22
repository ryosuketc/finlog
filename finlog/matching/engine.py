from collections import defaultdict
from dataclasses import dataclass, field
import datetime
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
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


# Card statement rows for the card's own fees (basic and family card fees and
# their consumption tax). Zaim usually logs them together as one fee entry.
FEE_MERCHANT_PATTERN = re.compile(r"カード.?会費|^消費税$")


@dataclass
class MatchedPair:
    card_tx: CreditCardTransaction
    zaim_tx: FinanceLogTransaction
    score: float


@dataclass
class BundledMatch:
    card_tx: CreditCardTransaction
    zaim_txs: List[FinanceLogTransaction]
    # True when another set of Zaim amounts on the same day also adds up to the charge.
    ambiguous: bool = False

    @property
    def status(self) -> str:
        return "Matched (Bundled, review)" if self.ambiguous else "Matched (Bundled)"


@dataclass
class FeeBundleMatch:
    card_txs: List[CreditCardTransaction]
    zaim_tx: FinanceLogTransaction


@dataclass
class CandidateMatch:
    """Zaim entries on another account that fit an unmatched charge (a hint, not a match)."""

    card_tx: CreditCardTransaction
    zaim_txs: List[FinanceLogTransaction]


@dataclass
class ReconciliationResult:
    matched_pairs: List[MatchedPair]
    bundled_matches: List[BundledMatch]
    unmatched_card_txs: List[CreditCardTransaction]
    zaim_view_entries: List[Dict[str, Any]]
    credit_view_entries: List[Dict[str, Any]]
    fee_bundle_matches: List[FeeBundleMatch] = field(default_factory=list)
    # Still counted in unmatched_card_txs.
    candidate_matches: List[CandidateMatch] = field(default_factory=list)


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
        bundled_matches = self._match_bundles(
            unmatched_card_txs, zaim_transactions, self._is_allowed_account, matched_zaim_ids
        )
        bundle_by_card_id = {b.card_tx.transaction_id: b for b in bundled_matches}
        bundle_by_zaim_id = {z.transaction_id: b for b in bundled_matches for z in b.zaim_txs}
        matched_card_ids.update(bundle_by_card_id)
        matched_zaim_ids.update(bundle_by_zaim_id)

        # Phase 3: card fee rows against one Zaim fee entry
        fee_bundle_matches = self._match_fee_bundles(
            [c for c in card_transactions if c.transaction_id not in matched_card_ids],
            zaim_transactions,
            matched_zaim_ids,
        )
        fee_by_card_id = {c.transaction_id: m for m in fee_bundle_matches for c in m.card_txs}
        fee_by_zaim_id = {m.zaim_tx.transaction_id: m for m in fee_bundle_matches}
        matched_card_ids.update(fee_by_card_id)
        matched_zaim_ids.update(fee_by_zaim_id)

        # Update unmatched card transactions after Phase 3
        unmatched_card_txs = [c for c in card_transactions if c.transaction_id not in matched_card_ids]

        # Phase 4: hints from other Zaim accounts for what is still unmatched
        candidate_matches = self._find_other_account_candidates(unmatched_card_txs, zaim_transactions, matched_zaim_ids)
        candidate_by_card_id = {m.card_tx.transaction_id: m for m in candidate_matches}
        candidate_by_zaim_id = {z.transaction_id: m for m in candidate_matches for z in m.zaim_txs}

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
            elif zaim_tx.transaction_id in bundle_by_zaim_id:
                bundle = bundle_by_zaim_id[zaim_tx.transaction_id]
                entry = self._format_zaim_view_entry(
                    zaim_tx,
                    status=bundle.status,
                    matched_id=bundle.card_tx.transaction_id,
                )
            elif zaim_tx.transaction_id in fee_by_zaim_id:
                entry = self._format_zaim_view_entry(
                    zaim_tx,
                    status="Matched (Fee bundle)",
                    matched_id=", ".join(c.transaction_id for c in fee_by_zaim_id[zaim_tx.transaction_id].card_txs),
                )
            elif zaim_tx.transaction_id in candidate_by_zaim_id:
                entry = self._format_zaim_view_entry(
                    zaim_tx,
                    status="Candidate (other account)",
                    matched_id=candidate_by_zaim_id[zaim_tx.transaction_id].card_tx.transaction_id,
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
            elif card_tx.transaction_id in bundle_by_card_id:
                bundle = bundle_by_card_id[card_tx.transaction_id]
                entry = self._format_credit_view_entry(
                    card_tx,
                    status=bundle.status,
                    matched_id=", ".join(z.transaction_id for z in bundle.zaim_txs),
                )
            elif card_tx.transaction_id in fee_by_card_id:
                entry = self._format_credit_view_entry(
                    card_tx,
                    status="Matched (Fee bundle)",
                    matched_id=fee_by_card_id[card_tx.transaction_id].zaim_tx.transaction_id,
                )
            elif card_tx.transaction_id in candidate_by_card_id:
                entry = self._format_credit_view_entry(
                    card_tx,
                    status="Candidate (other account)",
                    matched_id=", ".join(
                        f"{z.transaction_id} ({z.account})" for z in candidate_by_card_id[card_tx.transaction_id].zaim_txs
                    ),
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
            fee_bundle_matches=fee_bundle_matches,
            candidate_matches=candidate_matches,
        )

    def _find_other_account_candidates(
        self,
        card_transactions: List[CreditCardTransaction],
        zaim_transactions: List[FinanceLogTransaction],
        used_zaim_ids: Set[str],
    ) -> List[CandidateMatch]:
        """Run the 1:1 and bundle searches on expenses logged on other Zaim accounts.

        A charge logged on the wrong card (or as cash) cannot match its own
        account, so this points at the Zaim entries to fix.
        """
        free = [z for z in zaim_transactions if z.transaction_id not in used_zaim_ids and z.type == "expense"]

        def other_account(card_tx: CreditCardTransaction, zaim_tx: FinanceLogTransaction) -> bool:
            return not self._is_allowed_account(card_tx, zaim_tx)

        pairs = self._match_one_to_one(card_transactions, free, other_account)
        paired_card_ids = {p.card_tx.transaction_id for p in pairs}
        paired_zaim_ids = {p.zaim_tx.transaction_id for p in pairs}
        bundles = self._match_bundles(
            [c for c in card_transactions if c.transaction_id not in paired_card_ids], free, other_account, paired_zaim_ids
        )
        candidates = [CandidateMatch(card_tx=p.card_tx, zaim_txs=[p.zaim_tx]) for p in pairs]
        candidates += [CandidateMatch(card_tx=b.card_tx, zaim_txs=b.zaim_txs) for b in bundles]
        return candidates

    def _match_fee_bundles(
        self,
        card_transactions: List[CreditCardTransaction],
        zaim_transactions: List[FinanceLogTransaction],
        used_zaim_ids: Set[str],
    ) -> List[FeeBundleMatch]:
        """Match the card fee rows processed on one day to one Zaim entry with their total.

        The statement lists the basic card fee, the family card fee, and their
        consumption tax as separate rows processed on the same day (a family
        fee can carry an older use date), while Zaim logs one fee entry on the
        main member's account.
        """
        groups: Dict[Tuple[str, datetime.date], List[CreditCardTransaction]] = defaultdict(list)
        for card_tx in card_transactions:
            if FEE_MERCHANT_PATTERN.search(card_tx.payee_merchant or ""):
                groups[(card_tx.card_name, card_tx.process_date or card_tx.date)].append(card_tx)

        used = set(used_zaim_ids)
        matches = []
        for (card_name, day), fee_cards in sorted(groups.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            total = abs(sum(c.amount for c in fee_cards))
            accounts = get_card_accounts(card_name, unpaid_only=self.unpaid_only)
            candidates = [
                z
                for z in zaim_transactions
                if z.transaction_id not in used
                and z.account in accounts
                and abs(z.amount) == total
                and abs((day - z.date).days) <= self.match_window_days
            ]
            if not candidates:
                continue
            best = min(candidates, key=lambda z: (not self._is_fee_entry(z), abs((day - z.date).days)))
            used.add(best.transaction_id)
            matches.append(FeeBundleMatch(card_txs=fee_cards, zaim_tx=best))
        return matches

    @staticmethod
    def _is_fee_entry(zaim_tx: FinanceLogTransaction) -> bool:
        """Check whether the Zaim entry is marked as a fee (会費) in its subcategory, item, or memo."""
        return any("会費" in (text or "") for text in (zaim_tx.subcategory, zaim_tx.item, zaim_tx.tag_raw))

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

    def _match_bundles(
        self,
        card_transactions: List[CreditCardTransaction],
        zaim_transactions: List[FinanceLogTransaction],
        account_ok: Callable[[CreditCardTransaction, FinanceLogTransaction], bool],
        used_zaim_ids: Set[str],
    ) -> List[BundledMatch]:
        """Match card charges to several Zaim entries from one day and one account.

        One online order is logged in Zaim as one entry per item on the order
        date, while the card charges the order total later, so the items share
        a date that can be days before the charge. Bundles are assigned from
        the closest order date first, so a far charge cannot take the items of
        a charge right after the order.
        """
        used = set(used_zaim_ids)
        # Closest bundle per card. Taking entries away cannot create a bundle,
        # so only cards whose bundle lost an entry need a new search.
        found = {
            pos: self._closest_bundle(card_tx, zaim_transactions, account_ok, used)
            for pos, card_tx in enumerate(card_transactions)
        }
        bundles = []
        while True:
            candidates = [(f[0], pos) for pos, f in found.items() if f]
            if not candidates:
                return bundles
            _, best_pos = min(candidates)
            # Search again so the review flag reflects only the entries still free.
            fresh = self._closest_bundle(card_transactions[best_pos], zaim_transactions, account_ok, used)
            if fresh is None or fresh[0] != found[best_pos][0]:
                found[best_pos] = fresh
                continue
            del found[best_pos]
            bundle = fresh[1]
            bundles.append(bundle)
            taken = {z.transaction_id for z in bundle.zaim_txs}
            used.update(taken)
            for pos, f in found.items():
                if f and taken & {z.transaction_id for z in f[1].zaim_txs}:
                    found[pos] = self._closest_bundle(card_transactions[pos], zaim_transactions, account_ok, used)

    def _closest_bundle(
        self,
        card_tx: CreditCardTransaction,
        zaim_transactions: List[FinanceLogTransaction],
        account_ok: Callable[[CreditCardTransaction, FinanceLogTransaction], bool],
        used_zaim_ids: Set[str],
    ) -> Optional[Tuple[int, BundledMatch]]:
        """Return (date distance, bundle) for the closest day whose entries add up to the charge."""
        groups: Dict[Tuple[datetime.date, str], List[FinanceLogTransaction]] = defaultdict(list)
        for zaim_tx in zaim_transactions:
            if zaim_tx.amount == 0 or zaim_tx.transaction_id in used_zaim_ids:
                continue
            if not account_ok(card_tx, zaim_tx):
                continue
            if abs((card_tx.date - zaim_tx.date).days) > self.match_window_days:
                continue
            if self.strategy.similarity(card_tx.payee_merchant, zaim_tx.payee_payer or "") < 0.4:
                continue
            groups[(zaim_tx.date, zaim_tx.account)].append(zaim_tx)

        for key in sorted(groups, key=lambda k: (abs((card_tx.date - k[0]).days), k[0], k[1])):
            subsets = self._find_matching_subsets(groups[key], card_tx.amount)
            if subsets:
                distance = abs((card_tx.date - key[0]).days)
                return distance, BundledMatch(card_tx=card_tx, zaim_txs=subsets[0], ambiguous=len(subsets) > 1)
        return None

    def _find_matching_subsets(
        self, candidates: List[FinanceLogTransaction], target_amount: int, max_size: int = 10
    ) -> List[List[FinanceLogTransaction]]:
        """Find up to two subsets (2 to max_size entries) whose signed sum has abs(target_amount).

        Subsets with the same amounts (swapping two equal items) count once. A
        second subset means the bundle is ambiguous. Each partial sum keeps a
        few distinct amount sets; if one is dropped, the kept ones extend the
        same way, so a second distinct subset at the target is still found.
        """
        target = abs(target_amount)
        all_positive = all(z.amount >= 0 for z in candidates)
        keep_per_sum = 3
        # partial sum -> list of (indices, sorted amounts)
        states: Dict[int, List[Tuple[Tuple[int, ...], Tuple[int, ...]]]] = {0: [((), ())]}
        for i, zaim_tx in enumerate(candidates):
            next_states = {s: list(subs) for s, subs in states.items()}
            for s, subs in states.items():
                new_sum = s + zaim_tx.amount
                if all_positive and new_sum > target:
                    continue
                bucket = next_states.setdefault(new_sum, [])
                for indices, amounts in subs:
                    if len(indices) >= max_size or len(bucket) >= keep_per_sum:
                        continue
                    new_amounts = tuple(sorted(amounts + (zaim_tx.amount,)))
                    if any(a == new_amounts for _, a in bucket):
                        continue
                    bucket.append((indices + (i,), new_amounts))
            states = next_states

        found = []
        for s in {target, -target}:
            for indices, amounts in states.get(s, []):
                if len(indices) >= 2 and amounts not in [a for _, a in found]:
                    found.append((indices, amounts))
        found.sort(key=lambda x: (len(x[0]), x[0]))
        return [[candidates[i] for i in indices] for indices, _ in found[:2]]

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
