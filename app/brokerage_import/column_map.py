"""
Single place to adjust institution-specific field/column mappings for both the
CSV parser (parsing.py) and the PDF parser (pdf_parsing.py). If a real export
or statement turns out to differ from what's mapped here, this is the only
file that should need to change.
"""
from app.brokerage_import.pdf_tables import TableSpec

# Substrings sniffed (case-insensitive) in file text to detect institution.
INSTITUTION_MARKERS: dict[str, list[str]] = {
    'fidelity': ['fidelity'],
    # schwab_bank must come before schwab — "Schwab Bank" text also contains "schwab"
    'schwab_bank': ['schwab bank investor checking', 'charles schwab bank, ssb'],
    'schwab': ['schwab', 'charles schwab'],
    'wealthfront': ['wealthfront'],
}

# --- CSV "Positions" export -------------------------------------------------
# BEST-EFFORT — no real Fidelity/Schwab CSV export sample was available when
# this was written; verify against a real export and adjust here.

# field -> ordered list of candidate header labels (matched case-insensitively,
# exact-cell match after strip())
FIELD_CANDIDATES: dict[str, list[str]] = {
    'account_name': ['account name', 'account'],
    'account_number': ['account number', 'account #', 'acct #', 'account num'],
    'symbol': ['symbol', 'ticker', 'ticker symbol'],
    'description': ['description', 'name', 'security description'],
    'quantity': ['quantity', 'qty (quantity)', 'qty'],
    'price': ['last price', 'price', 'quote price', 'price ($)', 'price($)'],
    'value': ['current value', 'market value', 'value', 'mkt val ($)', 'market value($)'],
}

# Minimum set of fields a row must have to be accepted as the CSV header row.
MANDATORY_FIELDS: tuple[str, ...] = ('symbol', 'quantity')

# Substrings identifying the start of trailing legal/disclaimer text — used to
# bound the tabular region of a CSV export.
FOOTER_MARKERS: list[str] = [
    'brokerage services are provided by',
    'is not affiliated with',
    'date downloaded',
    'the data and information',
    'for informational purposes',
]

# Money-market/sweep vehicles folded into cash_total instead of becoming
# Holding rows. SPAXX/FDRXX/FCASH/FZFXX are verified (Fidelity statement
# sample); SWVXX/SWGXX are verified (Schwab statement sample). CASH is a
# generic catch-all some exports use for uninvested cash rows.
CASH_TICKERS: set[str] = {'SPAXX', 'FDRXX', 'FCASH', 'FZFXX', 'QHSIQ', 'SWVXX', 'SWGXX', 'CASH', 'TIMXX'}
CASH_DESCRIPTION_PATTERNS: list[str] = [
    r'money market', r'\bsweep\b', r'cash reserves', r'government money market', r'fdic insured deposit',
]

# --- PDF statements ----------------------------------------------------------
# Verified against real Fidelity (single-account IRA, multi-account brokerage +
# 529 + UTMA), Schwab One and Wealthfront Automated Investing statements from
# Sept 2026. Structure only is encoded here; no account data. Columns are found
# from each table's header labels (see pdf_tables.py), never fixed x positions.

PDF_TABLE_SPECS: dict[str, TableSpec] = {
    # Same column labels on brokerage/IRA holdings tables and on the 529
    # portfolio table. Subtotal rows ("Total Stock Funds") sit mid-table, so a
    # Total line never ends a table; the holdings region boundary does.
    'fidelity': TableSpec(
        description_labels=('Description',),
        numeric_labels={'quantity': ('Quantity',), 'price': ('Price',), 'value': ('Ending',)},
        total_ends_table=False,
    ),
    # Cash table: "Ending Balance($)"; positions tables: "Market Value($)".
    'schwab': TableSpec(
        description_labels=('Description',),
        numeric_labels={'quantity': ('Quantity',), 'price': ('Price($)',), 'value': ('Ending', 'Value($)')},
        symbol_labels=('Symbol',),
        other_text_labels=('Type',),
    ),
    'wealthfront': TableSpec(
        description_labels=('Security', 'Currency'),
        numeric_labels={'quantity': ('Shares',), 'price': ('Price',), 'value': ('Value',)},
        symbol_labels=('Symbol/CUSIP',),
    ),
}

# Holdings live between these page titles (matched against the squashed
# left-half text of a line); tables elsewhere (activity, trade history) look
# identical and must be ignored. Schwab has no region: its section headings
# decide (PDF_SECTION_KINDS).
PDF_HOLDINGS_REGIONS: dict[str, tuple[str, str]] = {
    'fidelity': (r'^holdings(\(continued\))?$', r'^(activity|totalholdings|totalmarketvalue)'),
    'wealthfront': (r'^i\.holdings', r'^totalholdings'),
}

# (squashed heading prefix, kind) checked against the lines above a table,
# nearest first. kind: 'cash' folds rows into cash_total, 'positions' makes
# holdings, 'skip' ignores the table. The fallback applies when none match.
PDF_SECTION_KINDS: dict[str, tuple[list[tuple[str, str]], str]] = {
    'fidelity': ([('coreaccount', 'cash')], 'positions'),
    'schwab': ([
        ('cashandcashinvestments', 'cash'),
        ('positions-summary', 'skip'),
        ('positions-', 'positions'),
        ('transaction', 'skip'),
    ], 'skip'),
    'wealthfront': ([('moneymarket', 'cash'), ('cash', 'cash')], 'positions'),
}
