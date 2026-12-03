"""
Layout engine for statement PDFs: words -> lines -> header-anchored tables.

Pure (no DB/Flask). Columns are located from each table's own header row rather
than fixed x-coordinates: statement numbers are right-aligned under their header
label, so a number belongs to the column whose header ends nearest its right
edge. That one rule reads every Fidelity, Schwab and Wealthfront layout seen so
far and tolerates column-width drift between statement months.
"""
import re
from dataclasses import dataclass, field

# Bold cells and superscript footnote marks sit a point or two off the baseline.
LINE_TOLERANCE = 2.0
# Max distance (pt) between a number's right edge and its column header's.
ANCHOR_TOLERANCE = 18.0
# Multi-line headers ("Price / Per Unit / Sep 30, 2026") put labels above the
# line that holds the description label.
HEADER_LOOKBACK = 3

_DECIMAL_TOKEN_RE = re.compile(r'^\(?-?\$?[\d,]*\.\d+\)?%?$')
_HEADER_DATE_RE = re.compile(
    r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},\s*\d{4}\b', re.IGNORECASE,
)


@dataclass
class Word:
    text: str
    x0: float
    x1: float
    top: float


@dataclass
class Line:
    words: list[Word]
    page: int
    page_width: float

    @property
    def text(self) -> str:
        return ' '.join(w.text for w in self.words)

    @property
    def left_text(self) -> str:
        """Words in the left half only: page titles share a baseline with right-aligned headers."""
        return ' '.join(w.text for w in self.words if w.x0 < self.page_width / 2)

    @property
    def squashed(self) -> str:
        return squash(self.text)


@dataclass(frozen=True)
class TableSpec:
    """Header labels per column; the first label found wins, so list the most specific first."""
    description_labels: tuple[str, ...]
    numeric_labels: dict[str, tuple[str, ...]]
    symbol_labels: tuple[str, ...] = ()
    other_text_labels: tuple[str, ...] = ()   # text columns to recognise but ignore (e.g. Schwab "Type")
    total_ends_table: bool = True


@dataclass
class Row:
    description: list[str] = field(default_factory=list)
    symbol: list[str] = field(default_factory=list)
    numbers: dict[str, float] = field(default_factory=dict)


@dataclass
class Table:
    heading_lines: list[str]
    anchors: dict[str, float]
    rows: list[Row] = field(default_factory=list)
    total: dict[str, float] = field(default_factory=dict)


def squash(text: str) -> str:
    """Lowercase, whitespace-free form: some PDFs kern phrases into one token."""
    return re.sub(r'\s+', '', (text or '').lower())


def parse_number(token: str) -> float | None:
    t = (token or '').strip()
    if not t:
        return None
    neg = (t.startswith('(') and t.endswith(')')) or t.startswith('-')
    t = t.strip('()').lstrip('-').replace('$', '').replace(',', '').replace('%', '')
    if not t or t in ('-', '--'):
        return None
    try:
        val = float(t)
    except ValueError:
        return None
    return -val if neg else val


def cluster_lines(words: list[Word], page: int, page_width: float) -> list[Line]:
    """Chain words whose tops are within LINE_TOLERANCE of the previous word's into one line."""
    lines: list[Line] = []
    current: list[Word] = []
    for w in sorted(words, key=lambda w: w.top):
        if current and w.top - current[-1].top > LINE_TOLERANCE:
            lines.append(Line(sorted(current, key=lambda w: w.x0), page, page_width))
            current = []
        current.append(w)
    if current:
        lines.append(Line(sorted(current, key=lambda w: w.x0), page, page_width))
    return lines


def _find_label(lines: list[Line], labels: tuple[str, ...]) -> Word | None:
    """Nearest-line-first search (lines are given bottom-up)."""
    wanted = [squash(label) for label in labels]
    for label in wanted:
        for line in lines:
            for w in line.words:
                if squash(w.text) == label:
                    return w
    return None


def _header_anchors(lines: list[Line], idx: int, floor: int, spec: TableSpec) -> dict[str, float] | None:
    """Right edges of the numeric column headers for a header line at lines[idx], or None if it isn't one."""
    header = lines[idx]
    if _find_label([header], spec.description_labels) is None:
        return None
    block = [lines[i] for i in range(idx, max(floor, idx - HEADER_LOOKBACK) - 1, -1)]
    anchors = {}
    for fld, labels in spec.numeric_labels.items():
        w = _find_label(block, labels)
        if w is not None:
            anchors[fld] = w.x1
    if 'value' not in anchors:
        return None
    return anchors


def _text_columns(header: Line, spec: TableSpec) -> tuple[list[tuple[float, str]], float]:
    """[(x0, column)] for the text columns, plus the x where numeric columns begin."""
    columns = []
    for column, labels in (('description', spec.description_labels), ('symbol', spec.symbol_labels),
                           ('other', spec.other_text_labels)):
        w = _find_label([header], labels) if labels else None
        if w is not None:
            columns.append((w.x0, column))
    columns.sort()
    rightmost_x0 = columns[-1][0]
    rightmost_label = next(w for w in header.words if w.x0 == rightmost_x0)
    later = [w.x0 for w in header.words if w.x0 > rightmost_label.x1]
    numeric_start = min(later) if later else header.page_width
    return columns, numeric_start


def _text_column_for(x0: float, columns: list[tuple[float, str]]) -> str | None:
    chosen = None
    for col_x0, column in columns:
        if x0 >= col_x0 - 4:
            chosen = column
    return chosen


def _numbers_in(line: Line, anchors: dict[str, float]) -> tuple[dict[str, float], set[int]]:
    numbers: dict[str, float] = {}
    used: set[int] = set()
    for i, w in enumerate(line.words):
        val = parse_number(w.text)
        if val is None:
            continue
        fld, dist = min(((f, abs(w.x1 - x)) for f, x in anchors.items()), key=lambda p: p[1])
        if dist <= ANCHOR_TOLERANCE:
            numbers.setdefault(fld, val)
            used.add(i)
    return numbers, used


def _is_total_line(line: Line, anchors: dict[str, float]) -> bool:
    """A "Total ..." label with a figure in a column: wrapped names can start with "TOTAL" too."""
    return line.squashed.startswith('total') and bool(_numbers_in(line, anchors)[0])


def number_at(line: Line, anchor_x1: float) -> float | None:
    """The number in a line whose right edge sits under anchor_x1 (e.g. a region's closing total)."""
    numbers, _ = _numbers_in(line, {'v': anchor_x1})
    return numbers.get('v')


def parse_tables(lines: list[Line], spec: TableSpec) -> list[Table]:
    """
    Split lines into tables. A line with a quantity or value number starts a row;
    text-only lines continue the open row (wrapped descriptions, "(TICKER)" lines)
    or, with no row open, are headings recorded for the next table.
    """
    tables: list[Table] = []
    table: Table | None = None
    row: Row | None = None
    columns: list[tuple[float, str]] = []
    numeric_start = 0.0
    heading: list[str] = []
    floor = 0  # header lookback never reaches into the previous table

    def close_row():
        nonlocal row
        if row is not None and table is not None and row.numbers:
            table.rows.append(row)
        row = None

    for idx, line in enumerate(lines):
        anchors = _header_anchors(lines, idx, floor, spec)
        if anchors is not None:
            close_row()
            table = Table(heading_lines=heading, anchors=anchors)
            tables.append(table)
            columns, numeric_start = _text_columns(line, spec)
            heading = []
            floor = idx + 1
            continue

        if row is not None and line.page != lines[idx - 1].page:
            close_row()

        if table is None:
            heading.append(line.text)
            continue

        if _is_total_line(line, table.anchors):
            close_row()
            if spec.total_ends_table:
                table.total, _ = _numbers_in(line, table.anchors)
                table = None
                floor = idx + 1
            continue

        stripped = line.text.strip()
        if stripped.startswith('--') or _HEADER_DATE_RE.search(stripped):
            continue  # yield notes ("-- 7-day yield"), header date rows, repeated page headers

        numbers, used = _numbers_in(line, table.anchors)
        if 'quantity' in numbers or 'value' in numbers:
            close_row()
            row = Row(numbers=numbers)
            heading = []
        elif row is None:
            heading.append(line.text)
            continue

        for i, w in enumerate(line.words):
            if i in used or w.x0 >= numeric_start or _DECIMAL_TOKEN_RE.match(w.text):
                continue
            if not re.search(r'[A-Za-z0-9]', w.text):
                continue  # superscript footnote marks
            column = _text_column_for(w.x0, columns)
            if column == 'description':
                row.description.append(w.text)
            elif column == 'symbol':
                row.symbol.append(w.text)
        for fld, val in numbers.items():
            row.numbers.setdefault(fld, val)

    close_row()
    return tables
