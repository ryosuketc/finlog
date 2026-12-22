import csv
import io
import json
import datetime
from collections import Counter
from decimal import Decimal
import click
from pathlib import Path
from typing import Dict, List, Any, Optional

from finlog.io.csv_reader import read_csv_lines
from finlog.io.sheets_writer import SheetsWriter
from finlog.parsers.zaim import ZaimParser
from finlog.parsers.amex import AmexParser
from finlog.parsers.visa import VisaParser, reformat_visa_rows
from finlog.parsers.tax import VestsParser, DividendParser, SalesParser
from finlog.models.tax import CarryoverState
from finlog.tax.fx_provider import FXProvider, FXRateUnavailableError
from finlog.tax import iryohi as iryohi_lib
from finlog.tax.engine import GSUTaxEngine, GSUTaxCalculationResult, InsufficientSharesError, round_2dec
from finlog.matching.engine import ReconciliationEngine
from finlog.config import get_drive_folder_id

# Credit View row colors (Google Sheets palette).
MANUAL_FIX_COLOR = {"red": 208 / 255, "green": 224 / 255, "blue": 227 / 255}  # light cyan 3, #D0E0E3
MANUAL_REVIEW_COLOR = {"red": 217 / 255, "green": 234 / 255, "blue": 211 / 255}  # light green 3, #D9EAD3
# iryohi review rows to check first (Google Sheets palette).
LLM_FLAG_COLOR = {"red": 255 / 255, "green": 242 / 255, "blue": 204 / 255}  # light yellow 3, #FFF2CC


@click.group()
def main():
    """finlog: Finance log management, credit card reconciliation, and tax calculation CLI tool."""
    pass


@main.command()
@click.option("--log", type=click.Path(exists=True), required=True, help="Path to personal finance log CSV (e.g. Zaim export)")
@click.option("--log-type", type=str, default="zaim", help="Type of finance log (default: zaim)")
@click.option("--card", type=click.Path(exists=True), required=True, help="Path to credit card statement CSV")
@click.option("--card-type", type=str, required=True, help="Type of credit card statement (visa, amex)")
@click.option("--credentials", "-c", type=click.Path(exists=True), default=None, help="Path to OAuth credentials JSON file")
@click.option("--service-account", type=click.Path(exists=True), default=None, help="Path to Service Account JSON file")
@click.option("--include-all-accounts", is_flag=True, default=False, help="Include all Zaim accounts (including Paid) for matching")
@click.option("--match-window-days", type=int, default=14, help="Max days between a card charge and its Zaim entries (default: 14)")
@click.option("--dev", is_flag=True, default=False, help="Use development Google Drive destination folder")
@click.option("--folder-id", type=str, default=None, help="Explicit Google Drive destination folder ID")
def credit(
    log: str,
    log_type: str,
    card: str,
    card_type: str,
    credentials: Optional[str],
    service_account: Optional[str],
    include_all_accounts: bool,
    match_window_days: int,
    dev: bool,
    folder_id: Optional[str],
):
    """Reconcile personal finance log against a credit card statement."""
    click.echo(f"Processing finlog credit: log={log} ({log_type}), card={card} ({card_type})")

    # 1. Read CSV lines
    log_lines = read_csv_lines(log)
    card_lines = read_csv_lines(card)

    # Parse raw CSV rows using csv.reader so they are split into individual cell arrays
    raw_card_rows = list(csv.reader(io.StringIO("\n".join(card_lines))))
    raw_zaim_rows = list(csv.reader(io.StringIO("\n".join(log_lines))))

    # 2. Select Parsers
    if log_type.lower() == "zaim":
        log_parser = ZaimParser()
    else:
        raise click.BadParameter(f"Unsupported log type: {log_type}")

    c_type = card_type.lower()
    if c_type in ("visa", "ana_visa"):
        card_parser = VisaParser()
        card_label = "VISA"
        reformatted_card_rows = reformat_visa_rows(raw_card_rows)
    elif c_type in ("amex", "amex_proper"):
        card_parser = AmexParser()
        card_label = "AMEX"
        reformatted_card_rows = raw_card_rows  # Already one transaction per row
    else:
        raise click.BadParameter(f"Unsupported card type: {card_type}")

    # 3. Parse transactions
    zaim_txs = log_parser.parse(log_lines)
    card_txs = card_parser.parse(card_lines)

    click.echo(f"Parsed {len(zaim_txs)} Zaim transactions and {len(card_txs)} {card_label} card transactions.")

    # 4. Reconcile transactions
    engine = ReconciliationEngine(match_window_days=match_window_days, unpaid_only=not include_all_accounts)
    if card_txs:
        with click.progressbar(
            length=len(card_txs),
            label="Reconciling transactions",
        ) as bar:
            def _cb(current, total):
                bar.update(1)

            result = engine.reconcile(
                card_transactions=card_txs,
                zaim_transactions=zaim_txs,
                progress_callback=_cb,
            )
    else:
        result = engine.reconcile(card_transactions=card_txs, zaim_transactions=zaim_txs)

    # 5. Determine Date Range & Creation Timestamp (JST) for Auto-Title
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now_str = datetime.datetime.now(jst).strftime("%Y%m%d_%H%M%S")
    if card_txs:
        card_dates = sorted([c.date for c in card_txs])
        date_str = f"{card_dates[0].strftime('%Y-%m')} ~ {card_dates[-1].strftime('%Y-%m')}"
    else:
        date_str = "No Transactions"

    title = f"finlog credit: Zaim vs {card_label} ({date_str}) ({now_str})"

    # 6. Construct Sheet Tables
    sheets_data: Dict[str, List[List[Any]]] = {
        "Raw Credit Card Log": raw_card_rows,
        "Reformatted Credit Card Log": reformatted_card_rows,
        "Raw Zaim Log": raw_zaim_rows,
        "Zaim View": _format_zaim_view_table(result.zaim_view_entries),
        "Credit View": _format_credit_view_table(result.credit_view_entries),
    }

    # 7. Write output
    target_folder_id = get_drive_folder_id(dev=dev, override_id=folder_id)
    writer = SheetsWriter()
    output_msg = writer.write_output(
        title,
        sheets_data,
        service_account_path=service_account,
        credentials_path=credentials,
        folder_id=target_folder_id,
        frozen_header_sheets={"Zaim View", "Credit View"},
        row_highlight_rules={
            "Credit View": [("manual_fix", MANUAL_FIX_COLOR), ("manual_review", MANUAL_REVIEW_COLOR)],
        },
    )

    fee_rows = sum(len(m.card_txs) for m in result.fee_bundle_matches)
    total_matched = len(result.matched_pairs) + len(result.bundled_matches) + fee_rows
    click.echo(f"\nReconciliation Summary for {card_label}:")
    click.echo(
        f"  - Matched Transactions: {total_matched} "
        f"(1:1: {len(result.matched_pairs)}, Bundled: {len(result.bundled_matches)}, Fee rows: {fee_rows})"
    )
    click.echo(
        f"  - Unmatched Card Charges: {len(result.unmatched_card_txs)} "
        f"(with candidates on other Zaim accounts: {len(result.candidate_matches)})"
    )
    click.echo(f"\n{output_msg}")


@main.group()
def tax():
    """Japanese tax return (確定申告) commands."""
    pass


@tax.command()
@click.option("--vests", type=click.Path(exists=True), required=True, help="Path to Vests CSV file")
@click.option("--dividend", type=click.Path(exists=True), required=True, help="Path to Dividend CSV file")
@click.option("--sales", type=click.Path(exists=True), required=True, help="Path to Sales CSV file")
@click.option("--carryover", type=click.Path(exists=True), default=None, help="Path to previous year carryover JSON file")
@click.option("--output-carryover", type=click.Path(), default=None, help="Path to save current year carryover JSON file")
@click.option("--use-cache/--no-cache", default=True, help="Use local FX rate CSV cache (default: True)")
@click.option("--credentials", "-c", type=click.Path(exists=True), default=None, help="Path to OAuth credentials JSON file")
@click.option("--service-account", type=click.Path(exists=True), default=None, help="Path to Service Account JSON file")
@click.option("--dev", is_flag=True, default=False, help="Use development Google Drive destination folder")
@click.option("--folder-id", type=str, default=None, help="Explicit Google Drive destination folder ID")
def gsu(
    vests: str,
    dividend: str,
    sales: str,
    carryover: Optional[str],
    output_carryover: Optional[str],
    use_cache: bool,
    credentials: Optional[str],
    service_account: Optional[str],
    dev: bool,
    folder_id: Optional[str],
):
    """Calculate Japanese tax return (確定申告) tables for Google Stock Units (GSU)."""
    click.echo(f"Processing finlog tax gsu: vests={vests}, dividend={dividend}, sales={sales}")

    # 1. Read raw CSV lines
    vests_lines = read_csv_lines(vests)
    dividend_lines = read_csv_lines(dividend)
    sales_lines = read_csv_lines(sales)

    raw_vests_rows = list(csv.reader(io.StringIO("\n".join(vests_lines))))
    raw_dividend_rows = list(csv.reader(io.StringIO("\n".join(dividend_lines))))
    raw_sales_rows = list(csv.reader(io.StringIO("\n".join(sales_lines))))

    # 2. Parse records
    vest_records = VestsParser().parse(vests_lines)
    dividend_records = DividendParser().parse(dividend_lines)
    sale_records = SalesParser().parse(sales_lines)

    click.echo(
        f"Parsed {len(vest_records)} Vest records, {len(dividend_records)} Dividend records, and {len(sale_records)} Sale records."
    )

    # 3. Load carryover if provided
    initial_carryover: Optional[CarryoverState] = None
    if carryover:
        with open(carryover, "r", encoding="utf-8") as f:
            carry_dict = json.load(f)
            initial_carryover = CarryoverState.from_dict(carry_dict)
            click.echo(f"Loaded initial carryover: {initial_carryover.shares} shares @ ¥{initial_carryover.average_cost_per_share}/share")

    # 4. Run Tax Calculation Engine
    fx_provider = FXProvider(use_cache=use_cache)
    engine = GSUTaxEngine(fx_provider=fx_provider)
    try:
        result = engine.process(
            vests=vest_records,
            dividends=dividend_records,
            sales=sale_records,
            carryover=initial_carryover,
        )
    except (InsufficientSharesError, FXRateUnavailableError) as e:
        raise click.ClickException(str(e)) from e

    # 5. Save output carryover JSON
    output_carryover_path = Path(output_carryover) if output_carryover else Path(f"user_data/carryover_{result.tax_year}.json")
    output_carryover_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_carryover_path, "w", encoding="utf-8") as f:
        json.dump(result.year_end_carryover.to_dict(), f, indent=2)
    click.echo(f"Year-end carryover state saved to: {output_carryover_path.resolve()}")

    # 6. Format Spreadsheet Sheets
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now_str = datetime.datetime.now(jst).strftime("%Y%m%d_%H%M%S")
    title = f"finlog gsu tax report: {result.tax_year} ({now_str})"

    sheets_data: Dict[str, List[List[Any]]] = {
        "Vests": _format_vests_table(result),
        "Dividend": _format_dividend_table(result),
        "Sales & Capital Gains": _format_sales_table(result),
        "Acquisition Cost Audit": _format_acquisition_audit_table(result),
        "FX Rates Audit": _format_fx_table(result),
        "Raw Vests": raw_vests_rows,
        "Raw Dividend": raw_dividend_rows,
        "Raw Sales": raw_sales_rows,
    }

    # 7. Write output
    target_folder_id = get_drive_folder_id(dev=dev, override_id=folder_id)
    writer = SheetsWriter()
    output_msg = writer.write_output(
        title,
        sheets_data,
        service_account_path=service_account,
        credentials_path=credentials,
        folder_id=target_folder_id,
    )

    click.echo("\nTax Calculation Summary:")
    click.echo(f"  - Tax Year: {result.tax_year}")
    click.echo(f"  - Total Vest Salary Income (給与所得): ¥{result.total_vest_income_jpy:,}")
    click.echo(f"  - Total Cash Dividend Income (配当所得): ¥{result.total_cash_dividend_jpy:,}")
    click.echo(f"  - Total Foreign Tax Withheld (外国税控除): ¥{result.total_foreign_tax_withheld_jpy:,}")
    click.echo(f"  - Total Capital Gains (譲渡所得): ¥{result.total_capital_gains_jpy:,}")
    click.echo(f"  - Year-End Remaining Shares: {result.year_end_carryover.shares} (Avg Cost: ¥{round_2dec(result.year_end_carryover.average_cost_per_share)}/share)")
    click.echo(f"\n{output_msg}")


@tax.group()
def iryohi():
    """医療費控除 (medical expense deduction) commands. Input is the iryohi_raw sheet downloaded as CSV."""
    pass


def _main_year(rows: List[iryohi_lib.RawRow]) -> str:
    years = Counter(r.values["year"].strip() for r in rows if r.values["year"].strip())
    return years.most_common(1)[0][0] if years else "unknown"


def _now_jst() -> str:
    jst = datetime.timezone(datetime.timedelta(hours=9))
    return datetime.datetime.now(jst).strftime("%Y%m%d_%H%M%S")


@iryohi.command("export")
@click.option("--input", "input_path", type=click.Path(exists=True), required=True, help="Reviewed iryohi_raw CSV")
@click.option("--credentials", "-c", type=click.Path(exists=True), default=None, help="Path to OAuth credentials JSON file")
@click.option("--service-account", type=click.Path(exists=True), default=None, help="Path to Service Account JSON file")
@click.option("--dev", is_flag=True, default=False, help="Use development Google Drive destination folder")
@click.option("--folder-id", type=str, default=None, help="Explicit Google Drive destination folder ID")
def iryohi_export(
    input_path: str,
    credentials: Optional[str],
    service_account: Optional[str],
    dev: bool,
    folder_id: Optional[str],
):
    """Write rows with include set as 医療費集計フォーム rows (paste at cell B9 of the official form)."""
    try:
        _, rows = iryohi_lib.read_iryohi_raw(input_path)
        form = iryohi_lib.build_shukei_form(rows)
    except iryohi_lib.IryohiInputError as e:
        raise click.ClickException(str(e)) from e

    checks = [["row", "message"]] + [[f.sheet_row, f.message] for f in form.findings]
    output_msg = SheetsWriter().write_output(
        f"finlog tax iryohi form: {_main_year(rows)} ({_now_jst()})",
        {"医療費集計フォーム": iryohi_lib.form_table(form), "Checks": checks},
        service_account_path=service_account,
        credentials_path=credentials,
        folder_id=get_drive_folder_id(dev=dev, override_id=folder_id),
        frozen_header_sheets={"医療費集計フォーム", "Checks"},
    )

    click.echo(f"Form rows: {len(form.rows)}")
    click.echo(f"Total paid (支払った医療費の金額): ¥{form.total_amount:,}")
    click.echo(f"Total refund (補填される金額): ¥{form.total_refund:,}")
    click.echo(f"Checks: {len(form.findings)} (see the Checks tab)")
    for f in form.findings:
        click.echo(f"  - row {f.sheet_row}: {f.message}")
    click.echo(f"\n{output_msg}")


@iryohi.command("annotate")
@click.option("--input", "input_path", type=click.Path(exists=True), required=True, help="iryohi_raw CSV")
@click.option(
    "--suggestions",
    type=click.Path(exists=True),
    required=True,
    help="Review suggestions CSV: row,payee,amount,suggestion,reason (see docs/tax/iryohi_review.md)",
)
@click.option("--credentials", "-c", type=click.Path(exists=True), default=None, help="Path to OAuth credentials JSON file")
@click.option("--service-account", type=click.Path(exists=True), default=None, help="Path to Service Account JSON file")
@click.option("--dev", is_flag=True, default=False, help="Use development Google Drive destination folder")
@click.option("--folder-id", type=str, default=None, help="Explicit Google Drive destination folder ID")
def iryohi_annotate(
    input_path: str,
    suggestions: str,
    credentials: Optional[str],
    service_account: Optional[str],
    dev: bool,
    folder_id: Optional[str],
):
    """Add review suggestions to iryohi_raw and highlight rows to check (llm_flag)."""
    try:
        header, rows = iryohi_lib.read_iryohi_raw(input_path)
        out_header, out_rows, stats = iryohi_lib.annotate(header, rows, iryohi_lib.read_suggestions(suggestions))
    except iryohi_lib.IryohiInputError as e:
        raise click.ClickException(str(e)) from e

    output_msg = SheetsWriter().write_output(
        f"finlog tax iryohi review: {_main_year(rows)} ({_now_jst()})",
        {"iryohi_review": [out_header] + out_rows},
        service_account_path=service_account,
        credentials_path=credentials,
        folder_id=get_drive_folder_id(dev=dev, override_id=folder_id),
        frozen_header_sheets={"iryohi_review"},
        row_highlight_rules={"iryohi_review": [("llm_flag", LLM_FLAG_COLOR)]},
    )

    click.echo(
        f"Suggestions: {stats.agree} agree, {stats.disagree} disagree, {stats.unsure} unsure, "
        f"{stats.missing} rows without a suggestion"
    )
    click.echo(f"\n{output_msg}")


def _format_zaim_view_table(entries: List[Dict[str, Any]]) -> List[List[Any]]:
    header = [
        "transaction_id",
        "date",
        "type",
        "account",
        "amount",
        "category",
        "subcategory",
        "item",
        "payee_payer",
        "tag_mod",
        "note",
        "match_status",
        "matched_transaction_id",
    ]
    rows = [header]
    for d in entries:
        rows.append([d.get(col, "") for col in header])
    return rows


def _format_credit_view_table(entries: List[Dict[str, Any]]) -> List[List[Any]]:
    header = [
        "transaction_id",
        "card_name",
        "cardholder",
        "card_number_suffix",
        "date",
        "amount",
        "payee_merchant",
        "note",
        "match_status",
        "matched_transaction_id",
        "manual_review",
        "manual_fix",
        "manual_note",
    ]
    rows = [header]
    for d in entries:
        rows.append([d.get(col, "") for col in header])
    return rows


def _format_vests_table(res: GSUTaxCalculationResult) -> List[List[Any]]:
    header = ["award_date", "vesting_date", "shares", "fmv_usd", "ttm", "income_jpy"]
    rows = [header]
    total_shares = Decimal("0")
    for r in res.vest_rows:
        total_shares += r.shares
        rows.append([
            r.award_date.isoformat(),
            r.vesting_date.isoformat(),
            float(r.shares),
            float(r.fmv_usd),
            float(r.ttm),
            float(round_2dec(r.income_jpy)),
        ])
    rows.append(["TOTAL SALARY INCOME", "", float(total_shares), "", "", int(res.total_vest_income_jpy)])
    return rows


def _format_dividend_table(res: GSUTaxCalculationResult) -> List[List[Any]]:
    header = ["entry_date", "activity", "amount_usd", "ttm", "amount_jpy"]
    rows = [header]
    for r in res.dividend_rows:
        rows.append([
            r.entry_date.isoformat(),
            r.activity,
            float(r.amount_usd),
            float(r.ttm),
            float(round_2dec(r.amount_jpy)),
        ])
    rows.append([])
    rows.append(["TOTAL CASH DIVIDEND INCOME (配当所得)", "", "", "", int(res.total_cash_dividend_jpy)])
    rows.append(["TOTAL FOREIGN TAX WITHHELD (外国税控除)", "", "", "", int(res.total_foreign_tax_withheld_jpy)])
    return rows


def _format_sales_table(res: GSUTaxCalculationResult) -> List[List[Any]]:
    header = [
        "execution_date",
        "quantity_sold",
        "sale_price_usd",
        "ttb",
        "gross_proceeds_jpy",
        "avg_acq_cost_jpy_per_share",
        "total_acq_cost_jpy",
        "fee_usd",
        "fee_jpy",
        "capital_gain_jpy",
        "remaining_shares",
    ]
    rows = [header]
    for r in res.sale_rows:
        rows.append([
            r.execution_date.isoformat(),
            float(r.quantity_sold),
            float(r.sale_price_usd),
            float(r.ttb),
            int(r.gross_proceeds_jpy),
            float(r.avg_acq_cost_jpy_per_share),
            int(r.total_acq_cost_jpy),
            float(r.fee_usd),
            int(r.fee_jpy),
            int(r.capital_gain_jpy),
            float(r.remaining_shares),
        ])
    rows.append(["TOTAL CAPITAL GAINS (譲渡所得)", "", "", "", "", "", "", "", "", int(res.total_capital_gains_jpy), ""])
    return rows


def _format_acquisition_audit_table(res: GSUTaxCalculationResult) -> List[List[Any]]:
    header = [
        "date",
        "event_type",
        "description",
        "shares_change",
        "price_usd",
        "tts_ttb",
        "event_val_jpy",
        "fee_usd",
        "fee_jpy",
        "running_total_shares",
        "running_total_cost_jpy",
        "running_avg_cost_jpy_per_share",
    ]
    rows = [header]
    for r in res.timeline_rows:
        rows.append([
            r.date.isoformat(),
            r.event_type,
            r.description,
            float(r.shares_change),
            float(r.price_usd),
            float(r.fx_rate),
            float(round_2dec(r.event_val_jpy)),
            float(r.fee_usd),
            int(r.fee_jpy),
            float(r.running_shares),
            int(r.running_total_cost_jpy),
            float(r.running_avg_cost_jpy),
        ])
    return rows


def _format_fx_table(res: GSUTaxCalculationResult) -> List[List[Any]]:
    header = ["date", "ttm", "tts", "ttb", "source"]
    rows = [header]
    for r in res.used_fx_rates:
        rows.append([
            r.date.isoformat(),
            float(r.ttm),
            float(r.tts),
            float(r.ttb),
            r.source,
        ])
    return rows


if __name__ == "__main__":
    main()
