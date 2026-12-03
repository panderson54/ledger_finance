"""
Unit tests for app/brokerage_import/pdf_tables.py and pdf_parsing.py.

Fixtures are fabricated with reportlab to mirror the layouts of real Fidelity
(multi-account Investment Report with a 529 and a custodial account, plus a
single-account Rollover IRA report), Schwab One and Wealthfront statements:
same section titles, header labels, right-aligned numeric columns, wrapped
descriptions and footnote marks. Names, account numbers and amounts are made up.
End-to-end tests run against both PDF backends (pdfplumber, and the pdfminer
fallback used on Raspberry Pi).
"""
import io
import sys
from datetime import date

import pytest
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter

from app.brokerage_import.pdf_parsing import (
    _extract_statement_period, _find_pdf_start, parse_positions_pdf, sniff_institution,
)
from app.brokerage_import.pdf_tables import (
    Line, TableSpec, Word, cluster_lines, parse_number, parse_tables,
)

LANDSCAPE = (792, 612)


# ---------------------------------------------------------------------------
# PDF builder
# ---------------------------------------------------------------------------

class _Page:
    """Collects text placed by top-down coordinates (as pdfplumber reports them)."""

    def __init__(self):
        self.items = []

    def left(self, x, top, text, size=8):
        self.items.append(('l', x, top, text, size))

    def right(self, x, top, text, size=8):
        self.items.append(('r', x, top, text, size))

    def rotated(self, x, top, text, size=6):
        self.items.append(('rot', x, top, text, size))


def _pdf(pages, pagesize=LANDSCAPE) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=pagesize)
    height = pagesize[1]
    for page in pages:
        for kind, x, top, text, size in page.items:
            c.setFont('Helvetica', size)
            y = height - top - size  # top of glyph box -> baseline
            if kind == 'l':
                c.drawString(x, y, text)
            elif kind == 'r':
                c.drawRightString(x, y, text)
            else:
                c.saveState()
                c.translate(x, y)
                c.rotate(90)
                c.drawString(0, 0, text)
                c.restoreState()
        c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture(params=['pdfplumber', 'pdfminer'])
def backend(request, monkeypatch):
    if request.param == 'pdfminer':
        monkeypatch.setitem(sys.modules, 'pdfplumber', None)  # import fails -> fallback
    return request.param


# ---------------------------------------------------------------------------
# Fidelity fixtures
# ---------------------------------------------------------------------------

# Right edges of Fidelity holdings columns (labels and numbers are right-aligned).
F_BEGIN, F_QTY, F_PRICE, F_END, F_COST, F_UNREAL, F_EAI = 267, 340, 411, 489, 567, 648, 725


def _fidelity_page_header(p, account_number, name, title='Holdings'):
    p.right(725, 40, 'INVESTMENT REPORT')
    p.right(725, 50, 'September 1, 2026 - September 30, 2026')
    p.right(725, 100, f'Account # {account_number}')
    p.left(31, 104.5, title, size=12)   # page title sits between the account number and name
    p.right(725, 116, name)


def _fidelity_column_header(p, top):
    p.right(F_BEGIN, top, 'Beginning')
    p.right(F_PRICE, top, 'Price')
    p.right(F_END, top, 'Ending')
    p.right(F_UNREAL, top, 'Unrealized')
    p.right(F_BEGIN, top + 9, 'Market Value')
    p.right(F_QTY, top + 9, 'Quantity')
    p.right(F_PRICE, top + 9, 'Per Unit')
    p.right(F_END, top + 9, 'Market Value')
    p.right(F_COST, top + 9, 'Total')
    p.right(F_UNREAL, top + 9, 'Gain/Loss')
    p.right(F_EAI, top + 9, 'EAI ($) /')
    p.left(31, top + 18, 'Description')
    for x, label in ((F_BEGIN, 'Sep 1, 2026'), (F_QTY, 'Sep 30, 2026'), (F_PRICE, 'Sep 30, 2026'),
                     (F_END, 'Sep 30, 2026'), (F_COST, 'Cost Basis'), (F_UNREAL, 'Sep 30, 2026'),
                     (F_EAI, 'EY (%)')):
        p.right(x, top + 18, label)


def _fidelity_row(p, top, description, begin, qty, price, end, cost='not applicable', eai='$0.03'):
    p.left(31, top, description)
    for x, val in ((F_BEGIN, begin), (F_QTY, qty), (F_PRICE, price), (F_END, end), (F_COST, cost), (F_EAI, eai)):
        if val:
            p.right(x, top, val)


def _fidelity_total(p, top, label, begin, end):
    p.left(31, top, label)
    p.right(F_BEGIN, top, begin)
    p.right(F_END, top, end)


def _fidelity_multi_account_bytes():
    cover = _Page()
    cover.left(31, 30, 'Fidelity Investments', size=14)
    cover.right(725, 40, 'INVESTMENT REPORT')
    cover.right(725, 50, 'September 1, 2026 - September 30, 2026')
    cover.left(31, 400, 'At June 30, and July 31, 2026, the firm had net capital of $1 billion.')

    summary = _Page()   # Account Summary: a pie label and a fund named "...2060..." used to leak in as cash
    _fidelity_page_header(summary, 'X11-111111', 'JANE Q TESTER - INDIVIDUAL - TOD', title='Account Summary')
    summary.left(470, 300, '100% Mutual Funds ($9,970)')
    summary.left(391, 330, 'Description')
    summary.right(684, 330, 'Value')
    summary.left(391, 342, 'Vanguard Target Ret 2060 Fd Investor')
    summary.right(684, 342, '$7,050')

    holdings = _Page()
    _fidelity_page_header(holdings, 'X11-111111', 'JANE Q TESTER - INDIVIDUAL - TOD')
    holdings.left(31, 140, 'Core Account', size=10)
    _fidelity_column_header(holdings, 152)
    _fidelity_row(holdings, 182, 'FIDELITY GOVERNMENT MONEY', '$500.85', '0.950', '$1.0000', '$0.95')
    holdings.left(31, 191, 'MARKET (SPAXX)')
    holdings.right(F_EAI, 191, '3.160%')
    holdings.left(31, 200, '-- 7-day yield: 3.48%')
    _fidelity_total(holdings, 212, 'Total Core Account (0% of account', '$500.85', '$0.95')
    holdings.left(31, 221, 'holdings)')
    holdings.left(31, 240, 'Mutual Funds', size=10)
    _fidelity_column_header(holdings, 252)
    holdings.left(31, 282, 'Stock Funds')
    _fidelity_row(holdings, 296, 'FIDELITY TOTAL MARKET INDEX FUND', '$7,100.00', '33.531', '$210.2500',
                  '$7,050.00', cost='$5,000.00', eai='$65.00')
    holdings.left(31, 305, '(FSKAX)')
    holdings.right(F_EAI, 305, '0.930%')
    _fidelity_total(holdings, 318, 'Total Stock Funds (70% of account', '$7,100.00', '$7,050.00')
    holdings.left(31, 327, 'holdings)')
    holdings.left(31, 340, 'Bond Funds')
    # Bold cells sit ~0.7pt higher than the rest of the row; rotated margin text nearby.
    holdings.right(F_BEGIN, 353.3, '$2,900.00')
    holdings.right(F_PRICE, 353.3, '$9.9700')
    holdings.rotated(745, 352, '03906202')
    _fidelity_row(holdings, 354, 'FIDELITY U.S. BOND INDEX FUND', None, '292.879', None, '$2,920.00',
                  cost='$3,000.00', eai='$115.00')
    holdings.left(31, 363, '(FXNAX)')
    holdings.left(31, 372, '-- 30-day yield: 4.99%')
    _fidelity_total(holdings, 384, 'Total Bond Funds (30% of account holdings)', '$2,900.00', '$2,920.00')
    _fidelity_total(holdings, 400, 'Total Mutual Funds (100% of account', '$10,000.00', '$9,970.00')
    holdings.left(31, 409, 'holdings)')
    holdings.left(31, 430, 'Total Holdings')
    holdings.right(F_END, 430, '$9,970.95')

    activity = _Page()   # same column labels as holdings: must not be read as holdings
    _fidelity_page_header(activity, 'X11-111111', 'JANE Q TESTER - INDIVIDUAL - TOD', title='Activity')
    activity.left(31, 150, 'Securities Bought & Sold', size=10)
    activity.left(31, 170, 'Date')
    activity.left(100, 170, 'Security Name')
    activity.left(405, 170, 'Description')
    activity.right(470, 170, 'Quantity')
    activity.right(520, 170, 'Price')
    activity.right(725, 170, 'Amount')
    activity.left(31, 182, '09/01')
    activity.left(100, 182, 'FIDELITY TOTAL MARKET INDEX FUND')
    activity.left(405, 182, 'You Bought')
    activity.right(470, 182, '0.472')
    activity.right(520, 182, '$211.82000')
    activity.right(725, 182, '-$100.00')

    plan_529 = _Page()   # 529: holdings title mid-page, no tickers, different columns
    plan_529.right(725, 40, 'INVESTMENT REPORT')
    plan_529.right(725, 50, 'September 1, 2026 - September 30, 2026')
    plan_529.left(31, 100, 'Account Value:', size=12)
    plan_529.right(725, 100, 'Account # 222-222222')
    plan_529.right(725, 112, 'Jane Tester - BENEFICIARY (529)')
    plan_529.left(391, 124, 'Contributions and Distributions')
    plan_529.left(31, 380, 'Holdings', size=12)
    plan_529.right(333, 410, 'Percent of')
    plan_529.right(434, 410, 'Beginning')
    plan_529.right(625, 410, 'Price')
    plan_529.right(725, 410, 'Ending')
    plan_529.left(31, 419, 'Description')
    plan_529.right(333, 419, 'Total Value')
    plan_529.right(434, 419, 'Market Value')
    plan_529.right(523, 419, 'Quantity')
    plan_529.right(625, 419, 'per Unit')
    plan_529.right(725, 419, 'Market Value')
    for x in (333, 523, 625, 725):
        plan_529.right(x, 428, 'Sep 30, 2026')
    plan_529.right(434, 428, 'Sep 1, 2026')
    for i, (desc, pct, qty, price, end) in enumerate((
        ('NH TOTAL MARKET INDEX', '15%', '11.849', '75.4100', '$893.53'),
        ('NH COLLEGE PORT. (FIDELITY INDEX)', '85', '250.000', '20.2100', '5,052.50'),
    )):
        top = 440 + i * 10
        plan_529.left(31, top, desc)
        plan_529.right(333, top, pct)
        plan_529.right(434, top, '$900.00')
        plan_529.right(523, top, qty)
        plan_529.right(625, top, price)
        plan_529.right(725, top, end)
    plan_529.left(31, 466, 'Total Market Value')
    plan_529.right(725, 466, '$5,946.03')

    utma = _Page()
    _fidelity_page_header(utma, 'Z33-333333', 'JOHNNY TESTER - UTMA')
    utma.left(31, 140, 'Core Account', size=10)
    _fidelity_column_header(utma, 152)
    _fidelity_row(utma, 182, 'FIDELITY GOVERNMENT MONEY', '$2.72', '2.730', '$1.0000', '$2.73')
    utma.left(31, 191, 'MARKET (SPAXX)')
    _fidelity_total(utma, 212, 'Total Core Account (0% of account', '$2.72', '$2.73')
    utma.left(31, 240, 'Mutual Funds', size=10)
    _fidelity_column_header(utma, 252)
    utma.left(31, 282, 'Stock Funds')
    _fidelity_row(utma, 296, 'FIDELITY TOTAL MARKET INDEX FUND', '$5,137.48', '24.254', '$210.2500',
                  '$5,099.40', cost='$5,000.00')
    utma.left(31, 305, '(FSKAX)')
    _fidelity_total(utma, 318, 'Total Mutual Funds (100% of account', '$5,137.48', '$5,099.40')
    utma.left(31, 340, 'Total Holdings')
    utma.right(F_END, 340, '$5,102.13')

    return _pdf([cover, summary, holdings, activity, plan_529, utma])


def _fidelity_ira_bytes():
    cover = _Page()
    cover.left(31, 30, 'Fidelity Investments', size=14)
    cover.right(725, 40, 'INVESTMENT REPORT')
    cover.right(725, 50, 'July 1, 2026 - September 30, 2026')
    cover.left(391, 80, 'FIDELITY ROLLOVER IRA JANE Q TESTER - ROLLOVER IRA')
    cover.left(391, 92, 'Account Number: 444-444444')

    holdings = _Page()
    _fidelity_page_header(holdings, '444-444444', 'JANE Q TESTER - ROLLOVER IRA')
    holdings.left(31, 140, 'Core Account', size=10)
    _fidelity_column_header(holdings, 152)
    _fidelity_row(holdings, 182, 'FDIC INSURED DEPOSIT AT HSBC', '$0.53', '0.530', '$1.0000', '$0.53')
    holdings.left(31, 191, 'BANK IRA q (QHSIQ)')
    _fidelity_total(holdings, 212, 'Total Core Account (0% of account', '$0.53', '$0.53')
    holdings.left(31, 240, 'Mutual Funds', size=10)
    _fidelity_column_header(holdings, 252)
    holdings.left(31, 282, 'Stock Funds')
    _fidelity_row(holdings, 296, 'VANGUARD TARGET RET 2060 FD', '$47,027.11', '693.513', '$67.9700',
                  '$47,138.07', cost='$24,559.15')
    holdings.left(31, 305, 'INVESTOR (VTTSX)')
    _fidelity_total(holdings, 318, 'Total Mutual Funds (100% of account', '$47,027.11', '$47,138.07')
    holdings.left(31, 340, 'Total Holdings')
    holdings.right(F_END, 340, '$47,138.60')
    return _pdf([cover, holdings])


# ---------------------------------------------------------------------------
# Schwab fixtures
# ---------------------------------------------------------------------------

S_QTY, S_PRICE, S_MKT, S_COST, S_BEGIN, S_END = 336, 390, 470, 545, 443, 535


def _schwab_page_header(p):
    p.left(78, 30, 'Schwab One® Account of', size=10)
    p.left(336, 52, 'Account Number')
    p.left(408, 52, 'Statement Period')
    p.left(78, 64, 'JANE Q TESTER')
    p.left(336, 64, '****-*1234')
    p.left(408, 64, 'September 1-30, 2026')


def _schwab_statement_bytes():
    cover = _Page()
    _schwab_page_header(cover)
    cover.items = [i for i in cover.items if i[3] != '****-*1234']
    cover.left(336, 64, '9999-1234')
    cover.left(18, 300, 'At June 30, and July 31, 2026, CS&Co had net capital of $16.1 billion.')

    positions = _Page()
    _schwab_page_header(positions)
    positions.left(18, 100, 'Positions - Summary', size=12)
    positions.left(36, 116, 'Beginning Value')
    positions.left(494, 116, 'Ending Value')
    positions.left(40, 124, 'as of 09/01')
    positions.left(500, 124, 'as of 09/30')
    positions.left(36, 134, '$4,950.00', size=10)
    positions.left(492, 134, '$5,035.36', size=10)

    positions.left(18, 170, 'Cash and Cash Investments', size=12)
    positions.right(S_BEGIN, 186, 'Beginning')
    positions.right(S_END, 186, 'Ending')
    positions.left(18, 194, 'Type')
    positions.left(82, 194, 'Symbol')
    positions.left(128, 194, 'Description')
    positions.right(S_QTY, 194, 'Quantity')
    positions.right(S_PRICE, 194, 'Price($)')
    positions.right(S_BEGIN, 194, 'Balance($)')
    positions.right(S_END, 194, 'Balance($)')
    positions.left(18, 206, 'Cash')
    positions.right(S_BEGIN, 206, '0.00')
    positions.right(S_END, 206, '100.00')
    positions.left(18, 218, 'Bank Sweep')
    positions.left(128, 218, 'Bank Sweep')
    positions.left(172, 216, 'X,Z', size=5)
    positions.right(S_BEGIN, 218, '300.00')
    positions.right(S_END, 218, '0.00')
    positions.left(18, 230, 'Money Fund')
    positions.left(82, 230, 'SWVXX')
    positions.left(128, 230, 'SCHWAB PRIME')
    positions.right(S_QTY, 230, '200.0000')
    positions.right(S_PRICE, 230, '1.0000')
    positions.right(S_BEGIN, 230, '150.00')
    positions.right(S_END, 230, '200.00')
    positions.left(18, 239, '(Non-Sweep)')
    positions.left(128, 239, 'ADVANTAGE M')
    positions.left(23, 252, 'Total Cash and Cash Investments')
    positions.right(S_BEGIN, 252, '$450.00')
    positions.right(S_END, 252, '$300.00')

    funds = _Page()
    _schwab_page_header(funds)
    funds.left(18, 100, 'Positions - Mutual Funds', size=12)
    funds.left(18, 120, 'Symbol')
    funds.left(61, 120, 'Description')
    funds.right(S_QTY, 120, 'Quantity')
    funds.right(S_PRICE, 120, 'Price($)')
    funds.right(S_MKT, 120, 'Market Value($)')
    funds.right(S_COST, 120, 'Cost Basis($)')
    funds.left(18, 134, 'SWAGX')
    funds.left(61, 134, 'SCHWAB US AGGREGATE BOND')
    funds.left(213, 132.2, ',', size=5)
    funds.right(S_QTY, 134, '100.0000')
    funds.right(S_PRICE, 134, '8.50000')
    funds.right(S_MKT, 134, '850.00')
    funds.right(S_COST, 134, '900.00')
    funds.left(61, 143, 'INDEX')
    funds.left(200, 149, '*', size=5)
    funds.left(18, 158, 'VTSAX')
    funds.left(61, 158, 'VANGUARD MSTAR TOTAL STK')
    funds.right(S_QTY, 158, '20.0000')
    funds.right(S_PRICE, 158, '182.16000')
    funds.right(S_MKT, 158, '3,643.20')
    funds.right(S_COST, 158, '2,000.00')
    funds.left(61, 167, 'MKT IDX ADMIRAL')
    funds.left(23, 182, 'Total Mutual Funds')
    funds.right(S_MKT, 182, '$4,493.20')

    funds.left(18, 210, 'Positions - Exchange Traded Funds', size=12)
    funds.left(18, 230, 'Symbol')
    funds.left(61, 230, 'Description')
    funds.right(S_QTY, 230, 'Quantity')
    funds.right(S_PRICE, 230, 'Price($)')
    funds.right(S_MKT, 230, 'Market Value($)')
    funds.left(18, 244, 'VXUS')
    funds.left(61, 244, 'VANGUARD TOTAL')
    funds.right(S_QTY, 244, '2.8540')
    funds.right(S_PRICE, 244, '84.96000')
    funds.right(S_MKT, 244, '242.16')
    funds.left(23, 258, 'Total Exchange Traded Funds')
    funds.right(S_MKT, 258, '$242.16')

    funds.left(18, 290, 'Transactions - Summary', size=12)   # numbers under position columns
    funds.right(S_QTY, 304, '$0.00')
    funds.right(S_MKT, 304, '($2,000.00)')
    funds.left(18, 330, 'Transaction Details', size=12)
    funds.left(18, 346, 'Date')
    funds.left(250, 346, 'Description')
    funds.right(S_MKT, 346, 'Quantity')
    funds.right(S_END, 346, 'Amount($)')
    funds.left(18, 358, '09/16')
    funds.left(250, 358, 'BANK INT 081626-091526')
    funds.right(S_MKT, 358, '1.000')
    funds.right(S_END, 358, '0.34')
    return _pdf([cover, positions, funds])


# ---------------------------------------------------------------------------
# Wealthfront fixtures
# ---------------------------------------------------------------------------

W_SHARES, W_PRICE, W_VALUE = 489, 627, 742


def _wealthfront_holdings_header(p, top):
    p.left(50, top, 'Security')
    p.left(325, top, 'Symbol/CUSIP')
    p.right(W_SHARES, top, 'Shares')
    p.right(W_PRICE, top, 'Share Price')
    p.right(W_VALUE, top, 'Value')


def _wealthfront_investment_bytes():
    cover = _Page()
    cover.left(36, 40, 'wealthfront', size=16)
    cover.left(398, 40, 'ACCOUNT INFORMATION')
    cover.left(398, 52, 'Jane Tester')
    cover.left(398, 62, 'Individual Automated Investing Account')
    cover.left(398, 100, 'ACCOUNT NUMBERS')
    cover.left(398, 112, 'Wealthfront: 8Z000001')
    cover.left(36, 140, 'Monthly Statement for September 1 - 30, 2026', size=12)
    cover.left(36, 170, 'Individual Investment Account', size=20)
    cover.left(385, 230, 'Ending Balance', size=12)
    cover.right(697, 230, '$3,612.36', size=12)

    page2 = _Page()
    page2.right(752, 30, 'Jane Tester | Individual Investment Account | September 1 - 30, 2026')
    page2.left(40, 90, 'I. Holdings as of September 30, 2026', size=12)
    page2.left(40, 120, 'ETFs / STOCKS')
    _wealthfront_holdings_header(page2, 150)
    for i, (desc, sym, qty, price, value) in enumerate((
        ('ISHARES TR CORE DIV GRWTH', 'DGRO', '20.5', '$75.3900', '$1,545.50'),
        ('Vanguard Short-Term Inflation-Protected Securities ETF', 'VTIP', '39.86422', '$49.2200', '$1,962.12'),
    )):
        top = 175 + i * 25
        page2.left(50, top, desc)
        page2.left(325, top, sym)
        page2.right(W_SHARES, top, qty)
        page2.right(W_PRICE, top, price)
        page2.right(W_VALUE, top, value)
    page2.left(50, 230, 'Total')
    page2.right(W_VALUE, 230, '$3,507.62')

    page3 = _Page()
    page3.right(752, 30, 'Jane Tester | Individual Investment Account | September 1 - 30, 2026')
    page3.left(40, 90, 'MONEY MARKET FUNDS')
    _wealthfront_holdings_header(page3, 118)
    page3.left(50, 143, 'RBC US Government Money Market Fund')
    page3.left(325, 143, 'TIMXX')
    page3.right(W_SHARES, 143, '104.74')
    page3.right(W_PRICE, 143, '$1.0000')
    page3.right(W_VALUE, 143, '$104.74')
    page3.left(50, 168, 'Total')
    page3.right(W_VALUE, 168, '$104.74')
    page3.left(40, 212, 'CASH')
    page3.left(50, 240, 'Currency')
    page3.right(W_VALUE, 240, 'Value')
    page3.left(50, 265, 'US Dollar')
    page3.right(W_VALUE, 265, '$0.00')
    page3.left(50, 310, 'Total Holdings')
    page3.right(W_VALUE, 310, '$3,612.36')

    trades = _Page()   # trade history uses the holdings column labels: must be ignored
    trades.right(752, 30, 'Jane Tester | Individual Investment Account | September 1 - 30, 2026')
    trades.left(40, 90, 'III. Trade Confirmations', size=12)
    _wealthfront_holdings_header(trades, 120)
    trades.left(50, 140, 'Vanguard Total Stock Market ETF')
    trades.left(325, 140, 'VTI')
    trades.right(W_SHARES, 140, '1.5')
    trades.right(W_PRICE, 140, '$374.2400')
    trades.right(W_VALUE, 140, '$561.36')
    return _pdf([cover, page2, page3, trades])


def _wealthfront_cash_bytes():
    p = _Page()
    p.left(50, 40, 'Wealthfront')
    p.left(50, 55, 'Joint Cash Account')
    p.left(50, 70, 'Account 8Z0099ZZ')
    p.left(50, 85, 'Statement Period June 1-30, 2026')
    p.left(50, 100, 'Ending Balance $142,323.00')
    return _pdf([p], pagesize=letter)


def _schwab_bank_statement_bytes():
    p = _Page()
    p.left(50, 40, 'Schwab Bank Investor Checking')
    p.left(50, 55, 'Statement Period June 1-30, 2026')
    p.left(50, 70, 'Account Number 440000001234')
    p.left(50, 85, 'Ending Balance $27,607.79')
    return _pdf([p], pagesize=letter)


# ---------------------------------------------------------------------------
# pdf_tables
# ---------------------------------------------------------------------------

class TestParseNumber:
    def test_plain_dollar(self):
        assert parse_number('$1,234.56') == 1234.56

    def test_negative_parens_and_minus(self):
        assert parse_number('(3,757.82)') == -3757.82
        assert parse_number('-$143.79') == -143.79

    def test_percent(self):
        assert parse_number('4.27%') == 4.27

    def test_placeholder_and_text_return_none(self):
        assert parse_number('--') is None
        assert parse_number('not') is None
        assert parse_number('19,020.04t') is None  # footnote-suffixed cost basis

    def test_empty_returns_none(self):
        assert parse_number('') is None


def _line(top, *cells, page=0):
    """cells: (x0, x1, text)."""
    return Line([Word(t, x0, x1, top) for x0, x1, t in cells], page, 792)


class TestClusterLines:
    def test_words_slightly_off_baseline_share_a_line(self):
        words = [Word('a', 10, 20, 100.0), Word('b', 30, 40, 101.9), Word('c', 50, 60, 103.5)]
        lines = cluster_lines(words, 0, 792)
        assert [ln.text for ln in lines] == ['a b c']  # chained: each within tolerance of the previous

    def test_separate_rows_stay_separate(self):
        words = [Word('row1', 10, 30, 100.0), Word('row2', 10, 30, 109.0)]
        assert len(cluster_lines(words, 0, 792)) == 2

    def test_empty(self):
        assert cluster_lines([], 0, 792) == []


_SPEC = TableSpec(
    description_labels=('Description',),
    numeric_labels={'quantity': ('Quantity',), 'price': ('Price',), 'value': ('Value',)},
    symbol_labels=('Symbol',),
)


class TestParseTables:
    def _header(self, top=10):
        return _line(top, (10, 40, 'Symbol'), (60, 110, 'Description'), (300, 340, 'Quantity'),
                     (370, 400, 'Price'), (450, 480, 'Value'))

    def test_numbers_go_to_nearest_right_aligned_header(self):
        rows = parse_tables([self._header(), _line(20, (10, 35, 'ABC'), (60, 100, 'FUND'),
                                                   (310, 338, '10.000'), (365, 401, '2.5000'),
                                                   (440, 479, '25.00'))], _SPEC)[0].rows
        assert rows[0].numbers == {'quantity': 10.0, 'price': 2.5, 'value': 25.0}
        assert rows[0].symbol == ['ABC']
        assert rows[0].description == ['FUND']

    def test_continuation_line_joins_open_row(self):
        tables = parse_tables([
            self._header(),
            _line(20, (60, 100, 'VANGUARD'), (310, 338, '1.000'), (440, 479, '9.00')),
            _line(29, (60, 100, 'TOTAL'), (102, 150, '(VTSAX)')),
        ], _SPEC)
        assert tables[0].rows[0].description == ['VANGUARD', 'TOTAL', '(VTSAX)']

    def test_total_line_ends_table_and_records_total(self):
        tables = parse_tables([
            self._header(),
            _line(20, (60, 100, 'A'), (440, 479, '9.00')),
            _line(30, (10, 60, 'Total'), (440, 479, '$9.00')),
            _line(40, (60, 100, 'stray'), (440, 479, '5.00')),
        ], _SPEC)
        assert len(tables[0].rows) == 1
        assert tables[0].total == {'value': 9.0}

    def test_subtotal_keeps_table_open_when_configured(self):
        spec = TableSpec(_SPEC.description_labels, _SPEC.numeric_labels, total_ends_table=False)
        tables = parse_tables([
            self._header(),
            _line(20, (10, 60, 'Stock'), (62, 90, 'Funds')),
            _line(30, (60, 100, 'A'), (440, 479, '9.00')),
            _line(40, (10, 60, 'Total'), (62, 90, 'Stock'), (440, 479, '$9.00')),
            _line(50, (10, 60, 'Bond'), (62, 90, 'Funds')),
            _line(60, (60, 100, 'B'), (440, 479, '3.00')),
        ], spec)
        assert [r.description for r in tables[0].rows] == [['A'], ['B']]  # headings not captured

    def test_header_date_row_and_yield_note_skipped(self):
        tables = parse_tables([
            self._header(),
            _line(15, (300, 340, 'Sep'), (342, 352, '30,'), (354, 380, '2026')),
            _line(20, (60, 100, 'A'), (310, 338, '1.000'), (440, 479, '9.00')),
            _line(29, (60, 70, '--'), (72, 100, '7-day'), (102, 130, 'yield:'), (132, 160, '3.48%')),
        ], _SPEC)
        assert tables[0].rows[0].description == ['A']
        assert len(tables[0].rows) == 1

    def test_superscript_only_tokens_dropped(self):
        tables = parse_tables([
            self._header(),
            _line(20, (60, 100, 'FUND'), (101, 104, ','), (440, 479, '9.00')),
        ], _SPEC)
        assert tables[0].rows[0].description == ['FUND']

    def test_no_header_no_tables(self):
        assert parse_tables([_line(20, (60, 100, 'A'), (440, 479, '9.00'))], _SPEC) == []


# ---------------------------------------------------------------------------
# pdf_parsing helpers
# ---------------------------------------------------------------------------

class TestSniffInstitution:
    def test_schwab(self):
        assert sniff_institution('Charles Schwab & Co., Inc.') == 'schwab'

    def test_fidelity(self):
        assert sniff_institution('Fidelity Brokerage Services') == 'fidelity'

    def test_schwab_bank_wins_over_schwab(self):
        assert sniff_institution('Schwab Bank Investor Checking') == 'schwab_bank'

    def test_wealthfront(self):
        assert sniff_institution('Wealthfront Brokerage LLC') == 'wealthfront'

    def test_unknown(self):
        assert sniff_institution('Some Other Bank') == 'unknown'


class TestFindPdfStart:
    def test_strips_leading_garbage(self):
        assert _find_pdf_start(b'garbage\n%PDF-1.4 rest') == b'%PDF-1.4 rest'

    def test_no_change_when_already_valid(self):
        assert _find_pdf_start(b'%PDF-1.4 rest') == b'%PDF-1.4 rest'


class TestExtractStatementPeriod:
    @pytest.mark.parametrize('text', [
        'Statement Period June 1-30, 2026',
        'Monthly Statement for June 1 - 30, 2026',
        'INVESTMENT REPORT April 1, 2026 - June 30, 2026',
    ])
    def test_period_range_formats(self, text):
        assert _extract_statement_period(text) == date(2026, 6, 30)

    def test_range_beats_later_unrelated_dates(self):
        text = 'September 1-30, 2026\nAt June 30, and July 31, 2026, the firm had net capital'
        assert _extract_statement_period(text) == date(2026, 9, 30)

    def test_single_date_fallback(self):
        assert _extract_statement_period('Holdings as of February 14, 2028') == date(2028, 2, 29)

    def test_no_match_returns_none(self):
        assert _extract_statement_period('no dates here') is None


# ---------------------------------------------------------------------------
# End to end, per institution
# ---------------------------------------------------------------------------

def _positions(account):
    return {p.ticker: (p.quantity, p.price, p.value) for p in account.positions}


class TestFidelityMultiAccount:
    @pytest.fixture
    def result(self, backend):
        return parse_positions_pdf(_fidelity_multi_account_bytes())

    def test_every_account_detected_with_its_own_name(self, result):
        assert result.institution == 'fidelity'
        assert not result.errors
        assert [(a.account_name, a.account_number_last4) for a in result.accounts] == [
            ('JANE Q TESTER - INDIVIDUAL - TOD', '1111'),
            ('Jane Tester - BENEFICIARY (529)', '2222'),
            ('JOHNNY TESTER - UTMA', '3333'),
        ]
        assert len({a.key for a in result.accounts}) == 3

    def test_individual_positions_core_cash_and_total(self, result):
        individual = result.accounts[0]
        assert _positions(individual) == {
            'FSKAX': (33.531, 210.25, 7050.0),
            'FXNAX': (292.879, 9.97, 2920.0),   # price raised off the baseline still lands
        }
        assert individual.cash_total == 0.95       # ending, not beginning, core value
        assert individual.computed_total == 9970.95
        assert individual.reported_total == 9970.95

    def test_summary_and_activity_pages_ignored(self, result):
        tickers = {p.ticker for p in result.accounts[0].positions}
        assert tickers == {'FSKAX', 'FXNAX'}  # no "2060" cash, no activity rows

    def test_529_funds_without_tickers_get_placeholder_tickers(self, result):
        plan = result.accounts[1]
        assert _positions(plan) == {
            'NH TOTAL MARKET INDE': (11.849, 75.41, 893.53),   # Holding.ticker is 20 chars
            'NH COLLEGE PORT FIDE': (250.0, 20.21, 5052.5),
        }
        assert plan.positions[1].description == 'NH COLLEGE PORT. (FIDELITY INDEX)'
        assert plan.reported_total == plan.computed_total == 5946.03

    def test_custodial_account(self, result):
        utma = result.accounts[2]
        assert _positions(utma) == {'FSKAX': (24.254, 210.25, 5099.4)}
        assert utma.cash_total == 2.73
        assert utma.reported_total == utma.computed_total == 5102.13

    def test_statement_period(self, result):
        assert result.as_of_date == date(2026, 9, 30)


class TestFidelitySingleAccountIra:
    def test_fdic_core_is_cash_and_quarter_end_month(self, backend):
        result = parse_positions_pdf(_fidelity_ira_bytes())
        assert len(result.accounts) == 1
        ira = result.accounts[0]
        assert ira.account_name == 'JANE Q TESTER - ROLLOVER IRA'
        assert ira.account_number_last4 == '4444'
        assert _positions(ira) == {'VTTSX': (693.513, 67.97, 47138.07)}
        assert ira.positions[0].description == 'VANGUARD TARGET RET 2060 FD INVESTOR'
        assert ira.cash_total == 0.53
        assert ira.reported_total == ira.computed_total == 47138.6
        assert result.as_of_date == date(2026, 9, 30)


class TestFidelityWithoutAccounts:
    def test_no_account_headers_is_an_error(self, backend):
        p = _Page()
        p.left(31, 30, 'Fidelity Investments')
        result = parse_positions_pdf(_pdf([p]))
        assert result.errors
        assert result.accounts == []


class TestSchwab:
    @pytest.fixture
    def account(self, backend):
        result = parse_positions_pdf(_schwab_statement_bytes())
        assert result.institution == 'schwab'
        assert not result.errors
        assert result.as_of_date == date(2026, 9, 30)
        assert len(result.accounts) == 1
        return result.accounts[0]

    def test_account_identity(self, account):
        assert account.account_name == 'Schwab One Account'
        assert account.account_number_last4 == '1234'

    def test_positions_from_every_positions_table(self, account):
        assert _positions(account) == {
            'SWAGX': (100.0, 8.5, 850.0),
            'VTSAX': (20.0, 182.16, 3643.2),
            'VXUS': (2.854, 84.96, 242.16),
        }
        descriptions = {p.ticker: p.description for p in account.positions}
        assert descriptions['SWAGX'] == 'SCHWAB US AGGREGATE BOND INDEX'
        assert descriptions['VTSAX'] == 'VANGUARD MSTAR TOTAL STK MKT IDX ADMIRAL'

    def test_cash_table_uses_ending_balances(self, account):
        assert account.cash_total == 300.0

    def test_totals_reconcile_with_summary(self, account):
        assert account.computed_total == 5035.36
        assert account.reported_total == 5035.36


class TestSchwabBank:
    def test_balance_only_account(self, backend):
        result = parse_positions_pdf(_schwab_bank_statement_bytes())
        assert result.institution == 'schwab_bank'
        account = result.accounts[0]
        assert account.balance_only is True
        assert account.cash_total == account.reported_total == 27607.79
        assert account.account_number_last4 == '1234'
        assert result.as_of_date == date(2026, 6, 30)


class TestWealthfrontInvestment:
    @pytest.fixture
    def result(self, backend):
        return parse_positions_pdf(_wealthfront_investment_bytes())

    def test_account_identity(self, result):
        assert result.institution == 'wealthfront'
        account = result.accounts[0]
        assert account.account_name == 'Wealthfront Individual Investment Account'
        assert account.account_number_last4 == '0001'
        assert account.balance_only is False
        assert result.as_of_date == date(2026, 9, 30)

    def test_holdings_only_from_holdings_section(self, result):
        account = result.accounts[0]
        assert _positions(account) == {
            'DGRO': (20.5, 75.39, 1545.5),
            'VTIP': (39.86422, 49.22, 1962.12),
        }  # trade-confirmation VTI row ignored
        assert account.positions[1].description == 'Vanguard Short-Term Inflation-Protected Securities ETF'

    def test_money_market_and_cash_fold_into_cash(self, result):
        assert result.accounts[0].cash_total == 104.74

    def test_total_holdings_reconciles(self, result):
        account = result.accounts[0]
        assert account.computed_total == account.reported_total == 3612.36


class TestWealthfrontCash:
    def test_balance_only_joint_cash_account(self, backend):
        result = parse_positions_pdf(_wealthfront_cash_bytes())
        account = result.accounts[0]
        assert account.balance_only is True
        assert account.account_name == 'Wealthfront Joint Cash Account'
        assert account.cash_total == 142323.0
        assert account.account_number_last4 == '99ZZ'


class TestParsePositionsPdfFailures:
    def test_unrecognized_institution_warns(self, backend):
        p = _Page()
        p.left(50, 40, 'Some Other Bank Statement')
        result = parse_positions_pdf(_pdf([p]))
        assert result.institution == 'unknown'
        assert result.warnings
        assert result.accounts == []

    def test_invalid_bytes_no_exception(self):
        result = parse_positions_pdf(b'this is not a pdf')
        assert result.errors

    def test_garbage_prefix_before_pdf_header_still_parses(self):
        result = parse_positions_pdf(b'\xef\xbb\xbfjunk' + _schwab_statement_bytes())
        assert result.institution == 'schwab'
        assert not result.errors

    def test_parser_crash_is_reported_not_raised(self, monkeypatch):
        from app.brokerage_import import pdf_parsing

        def boom(pages):
            raise RuntimeError('layout exploded')
        monkeypatch.setitem(pdf_parsing._PARSERS, 'schwab', boom)
        result = parse_positions_pdf(_schwab_statement_bytes())
        assert 'layout exploded' in result.errors[0]
