# finlog: High-Level System Design & Architecture Plan

## 1. Overview & Goals

`finlog` is a Python-based CLI tool designed to automate personal finance log management and credit card reconciliation. 
The primary objective is:
> Compare personal finance logs (e.g. Zaim exports) with actual credit card statement CSVs (such as ANA VISA Platinum, Amex Proper) to confirm transactions are accurately logged, identify unmatched or suspicious card charges, and output structured verification views to Google Spreadsheets.

The system is designed with a modular architecture so it can be easily extended in the future for multi-card providers, new expense platforms (e.g. MoneyForward), and yearly tax reporting features.

---

## 2. Directory & Module Structure

```text
dev/finlog/
├── README.md                   # User setup and CLI usage guide
├── pyproject.toml              # Project metadata & dependencies (managed via uv)
├── docs/
│   ├── credit/                 # Credit card reconciliation documentation
│   │   ├── design_plan.md      # High-level architecture & system design plan
│   │   └── schema/
│   │       ├── zaim_schema.md  # Zaim raw/preprocessed schema
│   │       ├── amex_schema.md  # Amex card CSV schema
│   │       ├── visa_schema.md  # ANA VISA card CSV schema
│   │       └── intermediate_schema.md # Unified intermediate model schema
│   └── tax/                    # Tax & GSU reporting documentation
│       ├── design_plan.md      # GSU tax architecture & implementation plan
│       └── schema/
│           └── input_schemas.md# Vests, Dividend, Sales, and Carryover schemas
├── finlog/                     # Core Python package
│   ├── __init__.py
│   ├── config.py               # Static configuration constants (e.g. DRIVE_FOLDER_ID)
│   ├── cli.py                  # Click CLI entrypoint with the credit command and the tax group (gsu)
│   ├── io/
│   │   ├── csv_reader.py       # Encoding-aware CSV reader (UTF-8, Shift_JIS/CP932)
│   │   └── sheets_writer.py    # Google Sheets API exporter (gspread + OAuth)
│   ├── parsers/
│   │   ├── base.py             # Abstract Base Parser
│   │   ├── zaim.py / amex.py / visa.py / tax.py
│   ├── models/
│   │   ├── transaction.py      # Transaction models for credit reconciliation
│   │   └── tax.py              # Tax dataclasses & CarryoverState model
│   ├── matching/               # Matching engine & strategies
│   └── tax/                    # GSU tax engine & FX provider
└── tests/                      # Pytest unit & integration test suite
```

---

## 3. Data Flow & Processing Pipeline

The processing pipeline follows a 5-stage sequential architecture:

```mermaid
flowchart LR
    A[Input CSV Files] --> B[1. Encoding & Ingestion]
    B --> C[2. Parser Normalization]
    C --> D[3. Intermediate Models]
    D --> E[4. Matching & Mapping Engine]
    E --> F[5. Multi-Tab Google Sheets Exporter]
```

### Stage 1: Ingestion & Encoding Handler (`finlog.io.csv_reader`)
- Safe decoding attempting `utf-8` and `cp932` (Shift_JIS).
- Guarantees all internal data processing operates on sanitized Python strings / UTF-8 objects.

### Stage 2: Source Parsers (`finlog.parsers`)
- **`BaseParser` (`finlog/parsers/base.py`)**:
  Abstract base class (`abc.ABC`) providing parsing utilities:
  - `clean_amount`: Sanitizes currency strings into signed `int` JPY (strips commas `","`, quotes, whitespace).
  - `clean_string`: Performs NFKC Unicode normalization, strips full-width/half-width spaces, and handles empty values.
  - `parse_date`: Parses diverse date formats (`YYYY-MM-DD`, `YYYY/MM/DD`).
  - `generate_transaction_id`: Formats unique primary IDs (`VISA-00001`, `ZAIM-00001`).
- **`ZaimParser`**: Ingests Zaim UTF-8 CSV exports.
- **`AmexParser`**: Handles `cp932` encoding, cleans full-width merchant spaces, removes string commas, and extracts cardholder names (`RYOSUKE TACHIBANA` vs `YURI TACHIBANA`).
- **`VisaParser`**: Handles `cp932` encoding. First flattens the multi-section statement with `reformat_visa_rows` (one transaction per row, with the section's cardholder and card number), then maps the flat rows to structured objects.

### Stage 3: Data Models & Domain Architecture (`finlog.models.transaction`)

Two domain dataclasses manage data representation cleanly:

1. **`CreditCardTransaction`**:
   - Holds card statement attributes: `transaction_id`, `card_name`, `date`, `amount`, `payee_merchant`, `cardholder`, `card_number_suffix`, `note`, `raw_row_index`.
2. **`FinanceLogTransaction`**:
   - Retains Zaim budgeting metadata: `transaction_id`, `platform`, `type` (`expense`/`income`/`transfer`), `date`, `year`, `month`, `account` (e.g. `ANA VISA Platinum Unpaid`), `amount`, `category`, `subcategory`, `item`, `payee_payer`, `tag_raw`, `tag_mod`, `note`.

### Stage 4: Reconciliation & Account Mapping Engine (`finlog.matching.engine`)

#### Card-to-Zaim Account Mapping (`CARD_ACCOUNT_MAPPINGS`)
To match credit card statements against appropriate Zaim accounts (such as unpaid liabilities vs paid accounts), `finlog/matching/engine.py` maintains a central mapping structure, split by cardholder type:

```python
CARD_ACCOUNT_MAPPINGS = {
    "ANA VISA Platinum": {
        "main": {"unpaid": ["ANA VISA Platinum Unpaid"], "paid": ["ANA VISA Platinum Paid"]},
        "family": {"unpaid": ["Yuri ANA VISA Platinum Unpaid"], "paid": ["ANA VISA Platinum Paid"]},
    },
    "Amex Proper": {
        "main": {"unpaid": ["Amex Proper Unpaid"], "paid": ["Amex Proper Paid"]},
        "family": {"unpaid": ["Yuri Amex Proper Unpaid"], "paid": ["Amex Proper Paid"]},
    },
}
```

- **Cardholder Scoping**: A card transaction whose `cardholder` is in `finlog.config.FAMILY_CARDHOLDERS` uses the `family` accounts; every other cardholder uses the `main` accounts. This keeps a main-member charge from matching a family-account Zaim entry and vice versa.
- **Unpaid Account Focus**: By default (`unpaid_only=True`), reconciliation matches card transactions exclusively against Zaim's `Unpaid` accounts for that specific card and cardholder.
- **Include All Accounts**: Passing `--include-all-accounts` includes both `Unpaid` and `Paid` accounts in candidate search. Family members have no `Paid` account of their own, so they share the main member's `Paid` account.

#### Phased Matching Architecture
Matching runs these phases in order, each on what the earlier phases left unmatched:

1. **Phase 1: 1-to-1 Exact Matching**:
   Validates pairs using hard constraints followed by soft scoring:
   - **Hard Constraints**: Exact Amount Match (`abs(card.amount) == abs(zaim.amount)`), Account Alignment (`zaim.account` in `allowed_accounts`), Date Window Tolerance ($\pm 14$ days default, configurable via `match_window_days` / `--match-window-days`). The window is the only date limit.
   - **Multi-Score Weighting**: $S_{\text{total}} = 0.4 \times S_{\text{date}} + 0.6 \times S_{\text{text}}$ (where $S_{\text{text}}$ uses `self.strategy.similarity()` with native alias mappings from `finlog/matching/merchant_map.json`). $S_{\text{date}} = 1 - d / (w + 1)$ for a date difference $d$ and window $w$, so it falls from 1 to near 0 across the window. Pairs with $S_{\text{total}} \ge 0.4$ are accepted. Pairs are assigned globally from the highest score down, so a card earlier in the file cannot take a Zaim entry that fits a later card better.

2. **Phase 2: Many-to-One (N:1) Bundled Matching**:
   Executes exclusively on remaining unmatched card and Zaim transactions to reconcile bundled charges (e.g. ¥100 + ¥200 Zaim entries matching a single ¥300 card charge, or ¥13,000 + -¥500 cashback entries matching a single ¥12,500 card charge):
   - **Filters**: Unmatched, non-zero Zaim candidates on an allowed account, dated within the match window, with a broad merchant match (`similarity(payee) >= 0.4`). Candidates are grouped by (date, account): an online order is logged in Zaim as one entry per item on the order date, and the card charges the total on shipping, days later.
   - **Subset-Sum Search**: For each group, from the date closest to the charge outward, searches for 2 to 10 Zaim transactions whose signed sum (`abs(sum(z.amount))`) matches the charge. A dynamic program over partial sums keeps a few distinct amount sets per sum, so swapping two equal amounts does not count as a second answer. The set with the fewest entries wins.
   - **Assignment Order**: Bundles are assigned from the smallest date distance up across all charges, so a charge far from an order cannot take the items of a charge right after it.
   - **Output Status**: Bundled matches receive status `Matched (Bundled)` in both `Credit View` (with comma-separated Zaim IDs) and `Zaim View`. When a different set of amounts on the same day also fits, the status is `Matched (Bundled, review)`.

3. **Phase 3: Card Fee Bundles**:
   The statement lists the card's own fees as separate rows (`基本カード月会費`, `家族カード月会費`, `消費税`, matched by `FEE_MERCHANT_PATTERN`) processed on one day; a family card fee can carry an older use date. Zaim usually logs them as one fee entry on the main member's account.
   - **Grouping**: Unmatched fee rows are grouped by card and processing date (`process_date`, the Amex `データ処理日`; the use date when absent).
   - **Match**: One unmatched Zaim entry on the main member's allowed accounts, within the match window of the processing date, whose amount equals the group total. Entries marked `会費` in the subcategory, item, or memo win, then the closest date.
   - **Output Status**: `Matched (Fee bundle)` on every fee row (with the Zaim ID) and on the Zaim entry (with comma-separated card IDs).

4. **Phase 4: Other-Account Candidates**:
   A charge logged on the wrong card or as cash cannot match its own account. For charges still unmatched after Phase 3, the Phase 1 and Phase 2 searches run again on unmatched Zaim expenses (`type == "expense"`) whose account is not allowed for the charge.
   - **Output Status**: `Candidate (other account)` in `Credit View` (each Zaim ID followed by its account in parentheses) and in `Zaim View` (with the card ID). The charge stays in `unmatched_card_txs`; the CLI summary reports how many unmatched charges have a candidate.

---

## 5. Output Sheets Architecture (5-Tab Layout)

The exporter (`finlog.io.sheets_writer`) creates a streamlined **5-Tab Google Spreadsheet** (or local CSV fallback directory):

1. **`Raw Credit Card Log`**: Raw CSV entries parsed via `csv.reader`, unchanged and in file order (including section header, subtotal, and total rows).
2. **`Reformatted Credit Card Log`**: One transaction per row with its cardholder. For VISA, this is the output of `reformat_visa_rows` (see `visa_schema.md`). For Amex, the raw rows are already one transaction per row, so this tab equals the raw tab.
3. **`Raw Zaim Log`**: Raw Zaim CSV entries directly parsed as 2D cell arrays via `csv.reader`.
4. **`Zaim View`**: All Zaim entries sorted by date. Features `transaction_id` in the **leftmost column** and reconciliation status (`match_status`, `matched_transaction_id`) in the **rightmost columns**. Zaim transactions outside statement date bounds are flagged as `Out of Statement Scope`. The header row is frozen in Google Sheets output.
5. **`Credit View`**: **All credit card transactions** from the statement CSV (both Matched and Unmatched), sorted first by `cardholder` (ASC) and then by `date` (ASC). Columns: `transaction_id`, `card_name`, `cardholder`, `card_number_suffix`, `date`, `amount`, `payee_merchant`, `note`, `match_status`, `matched_transaction_id`, then empty `manual_review`, `manual_fix`, and `manual_note` columns for manual reconciliation. The header row is frozen in Google Sheets output, and conditional formats color any row whose `manual_fix` (#D0E0E3) or `manual_review` (#D9EAD3) is not empty, with `manual_fix` taking precedence.

---

## 6. Google Sheets API, Storage & UX Infrastructure

### Google Sheets OAuth 2.0 Integration
- Reads user client secrets from `~/.config/gspread/credentials.json`.
- Authenticates via `gspread.oauth()`, storing tokens in `~/.config/gspread/authorized_user.json`.
- Uses `open_browser=False` in `run_local_server` to prevent terminal CUI browser launches (e.g. `lynx`) in headless environments.

### Google Drive Target Folder (`finlog/config.py`)
- Spreadsheets are created in a designated Google Drive Folder ID defined in `finlog/config.py`:
  - **Production Folder (`DRIVE_FOLDER_ID_PROD`)**: `"1xUMheq3xhaY14JagZoDesQpQauClWDXe"` (Default)
  - **Development Folder (`DRIVE_FOLDER_ID_DEV`)**: `"1HjukZ03FPEQde6R4Ky_lnAGYL8VL2Jxn"`
- Passing `--dev` on the CLI automatically routes output to the development folder during testing.
- Passing `--folder-id <ID>` explicitly overrides the target folder ID.

### Creation Timestamp & Auto-Title
- Auto-generated spreadsheet titles append a JST (Japan Standard Time, UTC+9) creation timestamp suffix to ensure uniqueness and auditability:
  ```text
  finlog credit: Zaim vs VISA (2026-05 ~ 2026-06) (20260721_150953)
  ```

### CLI Progress Bar UI
- Integrates `click.progressbar` for real-time visual progress during:
  1. `Reconciling transactions` ($0\% \to 100\%$)
  2. `Uploading to Google Sheets` ($0\% \to 100\%$)

---

## 7. CLI Command Reference

Execute reconciliation via the `finlog credit` subcommand:

```bash
finlog credit \
  --log user_data/zaim_sample.csv \
  --log-type zaim \
  --card user_data/visa_sample.csv \
  --card-type visa
```

### Options Overview
- `--log <path>`: Path to personal finance log CSV (e.g. Zaim export). [Required]
- `--log-type <type>`: Type of finance log (`zaim` [default]).
- `--card <path>`: Path to credit card statement CSV. [Required]
- `--card-type <type>`: Type of credit card (`visa`, `amex`). [Required]
- `--include-all-accounts`: Flag to include Zaim `Paid` accounts in addition to `Unpaid` accounts. [Default: False]
- `--credentials <path>`: Optional custom path to OAuth `credentials.json`.
- `--service-account <path>`: Optional custom path to Service Account JSON.
