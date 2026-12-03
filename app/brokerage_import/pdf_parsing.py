"""
Deterministic parser for Fidelity / Schwab / Schwab Bank / Wealthfront statement PDFs.

Pure functions only (no DB/Flask). Produces the same ParsedImport shape as
parsing.py (the CSV path). A statement may hold several accounts (Fidelity
bundles brokerage, IRA, 529 and custodial accounts in one Investment Report);
each becomes its own ParsedAccount for the user to map. Table reading is shared
(pdf_tables.py); this module knows where each institution puts its accounts,
holdings and totals (see column_map.py for the per-institution labels).
"""
import calendar
import io
import logging
import re
from dataclasses import dataclass
from datetime import date

from app.brokerage_import.column_map import (
    INSTITUTION_MARKERS, PDF_TABLE_SPECS, PDF_HOLDINGS_REGIONS, PDF_SECTION_KINDS,
    CASH_TICKERS, CASH_DESCRIPTION_PATTERNS,
)
from app.brokerage_import.pdf_tables import (
    Line, Table, Word, cluster_lines, number_at, parse_number, parse_tables, squash,
)
from app.brokerage_import.types import ParsedImport, ParsedAccount, ParsedPosition

logger = logging.getLogger(__name__)

# Tighter than pdfplumber's default (3): Schwab kerns words <3pt apart, which
# otherwise merges "SCHWAB US AGGREGATE BOND" into one token.
_WORD_X_TOLERANCE = 1.5

_TICKER_RE = re.compile(r'^[A-Z][A-Z0-9.]{0,9}$')
_TICKER_IN_PARENS_RE = re.compile(r'\(([A-Z][A-Z0-9.]{0,9})\)')
_FIDELITY_ACCOUNT_HEADER_RE = re.compile(r'Account\s*#\s*([A-Z0-9]{2,4}-\d{5,7})')
_SCHWAB_ACCOUNT_NUMBER_RE = re.compile(r'\b(\d{4}-\d{4})\b')
_SCHWAB_ACCOUNT_TITLE_RE = re.compile(r'^(.*?)\s*Account\s+of\b', re.MULTILINE)
_SCHWAB_BANK_ACCOUNT_NUMBER_RE = re.compile(r'\b(\d{10,14})\b')
_SCHWAB_BANK_ENDING_BALANCE_RE = re.compile(r'Ending Balance\s+\$?([\d,]+\.\d{2})', re.IGNORECASE)
_WEALTHFRONT_LABELLED_NUMBER_RE = re.compile(r'Wealthfront:\s*([0-9][A-Z0-9]{5,9})\b')
_WEALTHFRONT_ACCOUNT_NUMBER_RE = re.compile(r'\b([0-9][A-Z][A-Z0-9]{4,8})\b')
_WEALTHFRONT_PAGE_TITLE_RE = re.compile(r'\|\s*([^|]*?Account)\s*\|')
_WEALTHFRONT_BALANCE_RE = re.compile(
    r'(?:Ending|Total|Account)\s+(?:Account\s+)?(?:Balance|Value)\s*\$?([\d,]+\.\d{2})', re.IGNORECASE
)
_MONTHS = ('January|February|March|April|May|June|July|August|September|October|November|December')
# "September 1-30, 2026", "September 1 - 30, 2026", "July 1, 2026 - September 30, 2026"
_PERIOD_RANGE_RE = re.compile(
    rf'({_MONTHS})\s+\d{{1,2}}(?:,\s*\d{{4}})?\s*-\s*(?:({_MONTHS})\s+)?\d{{1,2}},\s*(\d{{4}})', re.IGNORECASE,
)
_SINGLE_DATE_RE = re.compile(rf'({_MONTHS})\s*\d{{1,2}},?\s*(\d{{4}})', re.IGNORECASE)


@dataclass
class _Page:
    index: int
    lines: list[Line]

    @property
    def text(self) -> str:
        return '\n'.join(line.text for line in self.lines)


# ---------------------------------------------------------------------------
# PDF loading
# ---------------------------------------------------------------------------

def _find_pdf_start(file_bytes: bytes) -> bytes:
    """Strip any bytes preceding the '%PDF-' header (observed upload-pipeline quirk)."""
    idx = file_bytes.find(b'%PDF-')
    if idx <= 0:
        return file_bytes
    logger.warning('PDF import: stripped %d leading bytes before %%PDF- header', idx)
    return file_bytes[idx:]


def _pages_pdfplumber(pdfplumber, file_bytes: bytes) -> list[_Page]:
    pages = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for i, page in enumerate(pdf.pages):
            words = [Word(w['text'], w['x0'], w['x1'], w['top'])
                     for w in page.extract_words(x_tolerance=_WORD_X_TOLERANCE) if w.get('upright', True)]
            pages.append(_Page(i, cluster_lines(words, i, page.width)))
    return pages


def _pages_pdfminer(file_bytes: bytes) -> list[_Page]:
    """Fallback for platforms where pdfplumber's pypdfium2 can't be built (armv6l Raspberry Pi)."""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LTChar, LTTextBoxHorizontal, LTTextLine

    pages = []
    for i, layout in enumerate(extract_pages(io.BytesIO(file_bytes))):
        words: list[Word] = []
        for box in layout:
            if not isinstance(box, LTTextBoxHorizontal):
                continue
            for line in box:
                if not isinstance(line, LTTextLine):
                    continue
                top = layout.height - line.y1  # pdfminer is bottom-up
                buf, x0, x1 = [], None, None
                # Inter-word gaps arrive as LTAnno (not LTChar) spaces: both kinds split words.
                for item in list(line) + [None]:
                    ch = item.get_text() if item is not None else ' '
                    if isinstance(item, LTChar) and not item.upright:
                        continue  # rotated margin text (e.g. Fidelity's vertical envelope id)
                    if isinstance(item, LTChar) and ch.strip():
                        x0 = item.x0 if x0 is None else x0
                        x1 = item.x1
                        buf.append(ch)
                    elif not ch.strip() and buf:
                        words.append(Word(''.join(buf), x0, x1, top))
                        buf, x0, x1 = [], None, None
        pages.append(_Page(i, cluster_lines(words, i, layout.width)))
    return pages


def _load_pages(file_bytes: bytes) -> list[_Page]:
    cleaned = _find_pdf_start(file_bytes)
    try:
        import pdfplumber
    except ImportError:
        return _pages_pdfminer(cleaned)
    return _pages_pdfplumber(pdfplumber, cleaned)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def sniff_institution(text: str) -> str:
    lowered = text.lower()
    for institution, markers in INSTITUTION_MARKERS.items():
        if any(m in lowered for m in markers):
            return institution
    return 'unknown'


def _last4(account_number: str | None) -> str | None:
    digits = re.sub(r'[^0-9A-Za-z]', '', account_number or '')
    return digits[-4:] if digits else None


def _account_key(institution: str, account_name: str, account_number_last4: str | None) -> str:
    return f"{institution}:{account_name}:{account_number_last4 or ''}"


def _end_of_month(year: int, month_name: str) -> date | None:
    try:
        month = list(calendar.month_name).index(month_name.capitalize())
    except ValueError:
        return None
    return date(year, month, calendar.monthrange(year, month)[1])


def _extract_statement_period(text: str) -> date | None:
    """Last day of the statement's closing month; prefers an explicit period range."""
    m = _PERIOD_RANGE_RE.search(text)
    if m:
        return _end_of_month(int(m.group(3)), m.group(2) or m.group(1))
    matches = _SINGLE_DATE_RE.findall(text)
    if matches:
        month_name, year = matches[-1]
        return _end_of_month(int(year), month_name)
    return None


def _statement_period(pages: list[_Page]) -> date | None:
    return _extract_statement_period(pages[0].text) or _extract_statement_period(
        '\n'.join(p.text for p in pages)
    )


def _region_lines(lines: list[Line], institution: str) -> tuple[list[Line], list[Line]]:
    """(lines inside the holdings region(s), the lines that closed each region)."""
    start_re, end_re = (re.compile(p) for p in PDF_HOLDINGS_REGIONS[institution])
    inside = False
    body: list[Line] = []
    closers: list[Line] = []
    for line in lines:
        key = squash(line.left_text)
        if not inside:
            inside = bool(start_re.match(key))
        elif end_re.match(key):
            inside = False
            closers.append(line)
        else:
            body.append(line)
    return body, closers


def _table_kind(table: Table, institution: str) -> str:
    rules, fallback = PDF_SECTION_KINDS[institution]
    for heading in reversed(table.heading_lines):
        key = squash(heading)
        for prefix, kind in rules:
            if key.startswith(prefix):
                return kind
    return fallback


def _is_cash_position(ticker: str | None, description: str) -> bool:
    return (ticker or '') in CASH_TICKERS or any(
        re.search(pat, description.lower()) for pat in CASH_DESCRIPTION_PATTERNS
    )


def _placeholder_ticker(description: str) -> str:
    """Stable stand-in for funds with no ticker (529 portfolios); Holding.ticker is 20 chars."""
    return re.sub(r'\s+', ' ', re.sub(r'[^A-Z0-9 ]', '', description.upper())).strip()[:20].strip()


def _fill_account(account: ParsedAccount, tables: list[Table], institution: str) -> None:
    """Turn table rows into positions / cash on the account, merging repeat tickers."""
    by_ticker: dict[str, ParsedPosition] = {}
    for table in tables:
        kind = _table_kind(table, institution)
        if kind == 'skip':
            continue
        for row in table.rows:
            raw_description = ' '.join(row.description)
            ticker = next((t.upper() for t in row.symbol if _TICKER_RE.match(t.upper())), None)
            if ticker is None:
                m = _TICKER_IN_PARENS_RE.search(raw_description)
                ticker = m.group(1) if m else None
            description = re.sub(r'\s+', ' ', _TICKER_IN_PARENS_RE.sub('', raw_description)).strip()

            quantity = row.numbers.get('quantity')
            price = row.numbers.get('price')
            value = row.numbers.get('value')
            if value is None and quantity is not None and price is not None:
                value = round(quantity * price, 2)
            if value is None:
                continue

            if kind == 'cash' or _is_cash_position(ticker, description):
                account.cash_total += value
                continue
            ticker = ticker or _placeholder_ticker(description)
            if not ticker:
                continue
            existing = by_ticker.get(ticker)
            if existing:
                existing.quantity += quantity or 0.0
                existing.value = round((existing.value or 0.0) + value, 2)
                continue
            by_ticker[ticker] = ParsedPosition(
                ticker=ticker, description=description, quantity=quantity or 0.0,
                price=price, value=value,
            )
    account.positions = list(by_ticker.values())
    account.cash_total = round(account.cash_total, 2)
    account.computed_total = round(sum(p.value or 0.0 for p in account.positions) + account.cash_total, 2)


def _region_total(closers: list[Line], tables: list[Table]) -> float | None:
    """The closing "Total Holdings"-style line's figure under the last table's value column."""
    anchor = next((t.anchors['value'] for t in reversed(tables) if 'value' in t.anchors), None)
    if anchor is None:
        return None
    for line in reversed(closers):
        if line.squashed.startswith('total'):
            value = number_at(line, anchor)
            if value is not None:
                return value
    return None


# ---------------------------------------------------------------------------
# Fidelity
# ---------------------------------------------------------------------------

def _fidelity_account_name(page: _Page, account_number: str) -> str | None:
    """The right-hand line under "Account # ..." (e.g. "JANE DOE - ROLLOVER IRA").

    The left-hand page title ("Holdings") can fall between the two lines.
    """
    for i, line in enumerate(page.lines):
        if account_number not in (w.text for w in line.words):
            continue
        mid = line.page_width * 0.45
        for below in page.lines[i + 1:i + 3]:
            name = ' '.join(w.text for w in below.words if w.x0 >= mid).strip()
            if name:
                return name
        return None
    return None


def _parse_fidelity(pages: list[_Page]) -> ParsedImport:
    result = ParsedImport(institution='fidelity', source_format='pdf', as_of_date=_statement_period(pages))

    pages_by_account: dict[str, list[_Page]] = {}
    for page in pages:
        m = _FIDELITY_ACCOUNT_HEADER_RE.search(page.text)
        if m:
            pages_by_account.setdefault(m.group(1), []).append(page)
    if not pages_by_account:
        result.errors.append('Could not find any accounts in this Fidelity statement.')
        return result

    spec = PDF_TABLE_SPECS['fidelity']
    for account_number, acct_pages in pages_by_account.items():
        name = next(filter(None, (_fidelity_account_name(p, account_number) for p in acct_pages)),
                    'Fidelity Account')
        last4 = _last4(account_number)
        account = ParsedAccount(
            key=_account_key('fidelity', name, last4), institution='fidelity',
            account_name=name, account_number_last4=last4,
        )
        lines = [line for p in acct_pages for line in p.lines]
        body, closers = _region_lines(lines, 'fidelity')
        tables = parse_tables(body, spec)
        _fill_account(account, tables, 'fidelity')
        account.reported_total = _region_total(closers, tables)
        if not account.positions and not account.cash_total:
            result.warnings.append(f'No holdings found for {name} (…{last4}).')
        result.accounts.append(account)
    return result


# ---------------------------------------------------------------------------
# Schwab brokerage
# ---------------------------------------------------------------------------

def _schwab_reported_total(pages: list[_Page]) -> float | None:
    """The "Ending Value" figure in the Positions - Summary strip."""
    for page in pages:
        lines = page.lines
        for i, line in enumerate(lines):
            if not line.squashed.startswith('positions-summary'):
                continue
            for j in range(i + 1, min(i + 4, len(lines))):
                words = lines[j].words
                for k, w in enumerate(words[:-1]):
                    if w.text.lower() == 'ending' and words[k + 1].text.lower().startswith('value'):
                        center = (w.x0 + words[k + 1].x1) / 2
                        for below in lines[j + 1:j + 4]:
                            for b in below.words:
                                val = parse_number(b.text)
                                if val is not None and abs((b.x0 + b.x1) / 2 - center) < 40:
                                    return val
            return None
    return None


def _parse_schwab(pages: list[_Page]) -> ParsedImport:
    result = ParsedImport(institution='schwab', source_format='pdf', as_of_date=_statement_period(pages))

    first_page = pages[0].text
    number_m = _SCHWAB_ACCOUNT_NUMBER_RE.search(first_page)
    last4 = _last4(number_m.group(1)) if number_m else None
    title_m = _SCHWAB_ACCOUNT_TITLE_RE.search(first_page)
    title = re.sub(r'[^\w\s&-]', '', title_m.group(1)).strip() if title_m else ''
    name = f'{title} Account' if title else 'Schwab Account'

    account = ParsedAccount(
        key=_account_key('schwab', name, last4), institution='schwab',
        account_name=name, account_number_last4=last4,
    )
    tables = parse_tables([line for p in pages for line in p.lines], PDF_TABLE_SPECS['schwab'])
    _fill_account(account, tables, 'schwab')
    account.reported_total = _schwab_reported_total(pages)

    if not account.positions and not account.cash_total:
        result.warnings.append('Could not find any recognized positions section in this PDF.')
    else:
        result.accounts.append(account)
    return result


# ---------------------------------------------------------------------------
# Schwab Bank
# ---------------------------------------------------------------------------

def _parse_schwab_bank(pages: list[_Page]) -> ParsedImport:
    result = ParsedImport(institution='schwab_bank', source_format='pdf', as_of_date=_statement_period(pages))
    full_text = '\n'.join(p.text for p in pages)

    acct_m = _SCHWAB_BANK_ACCOUNT_NUMBER_RE.search(full_text)
    last4 = acct_m.group(1)[-4:] if acct_m else None
    bal_m = _SCHWAB_BANK_ENDING_BALANCE_RE.search(full_text)
    balance = float(bal_m.group(1).replace(',', '')) if bal_m else 0.0

    name = 'Schwab Bank Investor Checking'
    result.accounts.append(ParsedAccount(
        key=_account_key('schwab_bank', name, last4), institution='schwab_bank',
        account_name=name, account_number_last4=last4,
        cash_total=balance, computed_total=balance, reported_total=balance, balance_only=True,
    ))
    return result


# ---------------------------------------------------------------------------
# Wealthfront
# ---------------------------------------------------------------------------

def _wealthfront_last4(text: str) -> str | None:
    m = _WEALTHFRONT_LABELLED_NUMBER_RE.search(text) or _WEALTHFRONT_ACCOUNT_NUMBER_RE.search(text)
    return m.group(1)[-4:] if m else None


def _parse_wealthfront(pages: list[_Page]) -> ParsedImport:
    result = ParsedImport(institution='wealthfront', source_format='pdf', as_of_date=_statement_period(pages))
    full_text = '\n'.join(p.text for p in pages)
    first_page = pages[0].text
    last4 = _wealthfront_last4(full_text)
    is_joint = 'joint' in first_page.lower()

    lines = [line for p in pages for line in p.lines]
    body, closers = _region_lines(lines, 'wealthfront')
    if not body:
        # Cash accounts have no holdings section: just a balance.
        name = 'Wealthfront Joint Cash Account' if is_joint else 'Wealthfront Cash Account'
        bal_m = _WEALTHFRONT_BALANCE_RE.search(full_text)
        balance = float(bal_m.group(1).replace(',', '')) if bal_m else 0.0
        result.accounts.append(ParsedAccount(
            key=_account_key('wealthfront', name, last4), institution='wealthfront',
            account_name=name, account_number_last4=last4,
            cash_total=balance, computed_total=balance, reported_total=balance, balance_only=True,
        ))
        return result

    title_m = _WEALTHFRONT_PAGE_TITLE_RE.search(full_text)
    if title_m:
        name = f'Wealthfront {title_m.group(1).strip()}'
    else:
        name = 'Wealthfront Joint Investment Account' if is_joint else 'Wealthfront Individual Investment Account'

    account = ParsedAccount(
        key=_account_key('wealthfront', name, last4), institution='wealthfront',
        account_name=name, account_number_last4=last4,
    )
    tables = parse_tables(body, PDF_TABLE_SPECS['wealthfront'])
    _fill_account(account, tables, 'wealthfront')
    account.reported_total = _region_total(closers, tables)
    if account.reported_total is None:
        bal_m = _WEALTHFRONT_BALANCE_RE.search(first_page)
        account.reported_total = float(bal_m.group(1).replace(',', '')) if bal_m else None

    if not account.positions and not account.cash_total:
        result.warnings.append('Could not find any positions in this Wealthfront statement.')
    else:
        result.accounts.append(account)
    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

_PARSERS = {
    'fidelity': _parse_fidelity,
    'schwab': _parse_schwab,
    'schwab_bank': _parse_schwab_bank,
    'wealthfront': _parse_wealthfront,
}


def parse_positions_pdf(file_bytes: bytes) -> ParsedImport:
    """Parse a statement PDF into a ParsedImport. Never raises: failures land in .errors."""
    try:
        pages = _load_pages(file_bytes)
    except Exception as e:
        result = ParsedImport(institution='unknown', source_format='pdf')
        result.errors.append(f'Could not read this PDF file: {e}')
        return result

    if not pages:
        result = ParsedImport(institution='unknown', source_format='pdf')
        result.errors.append('This PDF has no pages.')
        return result

    try:
        institution = sniff_institution(pages[0].text)
        if institution == 'unknown':
            institution = sniff_institution('\n'.join(p.text for p in pages[:2]))
        parser = _PARSERS.get(institution)
        if parser is None:
            result = ParsedImport(institution='unknown', source_format='pdf')
            result.warnings.append('Could not confirm institution — statement layout not recognized.')
            return result
        result = parser(pages)
        logger.info(
            'PDF parsed: institution=%s pages=%d accounts=%d positions=%d',
            institution, len(pages), len(result.accounts), sum(len(a.positions) for a in result.accounts),
        )
        return result
    except Exception as e:
        logger.warning('PDF parsing failed: %s', e)
        result = ParsedImport(institution='unknown', source_format='pdf')
        result.errors.append(f'Could not parse this PDF: {e}')
        return result
