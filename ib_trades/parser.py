"""Parse Outlook-exported HTM trade emails from Dan Russo.

Email layout (consistent across all observed samples):

    From: ...  Sent: ...  To: ...  Cc: ...  Subject: ...

    1114x S&P 500 Exposure:     -> free-text instructions (futures/macro)
    1114x with Stocks:          -> empty OR liquidation table (7 cols)
    Short RSI Thrust System:    -> Open Shorts / Buy to Cover lines + a table
                                   in one of two shapes:
                                     A) Symbol | Trade  | Limit Pric
                                     B) Ticker | Limit Price | Shares
    Global Macro                -> free-text (e.g. "Sell 100.0% XEMD")

    [signature: Dan Russo / Co-CIO / LinkedIn / phone]

We walk the document body in source order, emitting `(section, text-or-table)`
events.  Section is the last-seen recognized header.  Tables are routed by
shape; free-text lines are bucketed by section.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

from bs4 import BeautifulSoup, Tag

from .models import MacroInstruction, ParsedEmail, ParsedTrade, TradeKind


SECTION_HEADERS = [
    "1114x S&P 500 Exposure",
    "1114x with Stocks",
    "Short RSI Thrust System",
    "Global Macro",
]

SIGNATURE_LINES_RE = re.compile(
    r"^(Dan\s+Russo|Co-?CIO\b|LinkedIn\b|\(\d{3}\)\s*\d{3}-\d{4}|Potomac\b)",
    re.IGNORECASE,
)

# ---------------- helpers ----------------

def _clean(text: str) -> str:
    if text is None:
        return ""
    t = text.replace("\xa0", " ").replace("​", "")
    t = t.replace("–", "-").replace("—", "-")  # en/em-dash -> hyphen
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _to_float(s: str) -> Optional[float]:
    s = _clean(s).lstrip("$").replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _to_int(s: str) -> Optional[int]:
    s = _clean(s).replace(",", "")
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_date_from_filename(fname: str) -> Optional[date]:
    m = re.search(r"(\d{2})(\d{2})(\d{4})", fname)
    if not m:
        return None
    mm, dd, yyyy = m.groups()
    try:
        return date(int(yyyy), int(mm), int(dd))
    except ValueError:
        return None


# ---------------- main parser ----------------

def parse_email_file(path: str | Path) -> ParsedEmail:
    path = Path(path)
    html = path.read_text(encoding="utf-8", errors="ignore")
    return parse_email_html(html, source_file=str(path))


def parse_email_html(html: str, source_file: str = "") -> ParsedEmail:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["style", "script"]):
        tag.decompose()

    fname = Path(source_file).name if source_file else ""
    email_date = _parse_date_from_filename(fname)
    is_reply = fname.lower().startswith("re ") or fname.lower().startswith("re:")

    sender, sent_ts, subject = _extract_headers(soup)
    if subject.lower().startswith("re:"):
        is_reply = True

    parsed = ParsedEmail(
        source_file=str(source_file),
        email_date=email_date,
        sent_timestamp=sent_ts,
        sender=sender,
        subject=subject,
        is_reply=is_reply,
    )

    section: Optional[str] = None
    for event in _iter_body_events(soup):
        kind, payload = event
        if kind == "text":
            text = payload
            new_section = _match_section_header(text)
            if new_section:
                section = new_section
                continue
            _ingest_text(parsed, section, text)
        elif kind == "table":
            _ingest_table(parsed, section, payload)

    # Post-process: classify RSI trades now that we know which tickers were
    # listed in "Open Shorts:" header line.
    _reclassify_open_short_blanks(parsed)
    return parsed


# ---------------- header extraction ----------------

def _extract_headers(soup: BeautifulSoup) -> tuple[str, Optional[str], str]:
    """Pull From / Sent / Subject from the message header block."""
    sender, sent_ts, subject = "", None, ""

    # Outlook headers are usually in early <p class="MsoNormal"> tags inside
    # a header block. We collect the first ~20 paragraph-like elements that
    # appear before any recognized section header.
    body = soup.body or soup
    pre_section_text: list[str] = []
    for el in body.find_all(["p", "div"]):
        # If we hit a section header, stop scanning for headers
        text = _clean(el.get_text(" "))
        if not text:
            continue
        if _match_section_header(text):
            break
        pre_section_text.append(text)
        if len(pre_section_text) > 40:
            break

    blob = " ".join(pre_section_text)
    # Insert newline markers before each header keyword to ease parsing
    blob = re.sub(r"\b(From:|Sent:|To:|Cc:|Subject:)", r"\n\1", blob)
    for line in blob.splitlines():
        line = _clean(line)
        if not line:
            continue
        m = re.match(r"^From:\s*(.*?)$", line, re.IGNORECASE)
        if m and not sender:
            sender = _trim_at_next_header(m.group(1))
            continue
        m = re.match(r"^Sent:\s*(.*?)$", line, re.IGNORECASE)
        if m and not sent_ts:
            sent_ts = _trim_at_next_header(m.group(1))
            continue
        m = re.match(r"^Subject:\s*(.*?)$", line, re.IGNORECASE)
        if m and not subject:
            subject = _trim_at_next_header(m.group(1))
            continue
    return sender, sent_ts, subject


def _trim_at_next_header(s: str) -> str:
    s = _clean(s)
    # Stop at the next header keyword OR the first section header
    parts = re.split(
        r"\b(From:|Sent:|To:|Cc:|Subject:|1\s*114x\b|Short RSI\b|Global Macro\b)",
        s, maxsplit=1,
    )
    return _clean(parts[0]) if parts else s


# ---------------- body event stream (document-order) ----------------

def _iter_body_events(soup: BeautifulSoup) -> Iterable[tuple[str, object]]:
    """Walk the body once, yielding (kind, payload) events in source order.

    - kind == "text"  -> payload is a cleaned single line of text
    - kind == "table" -> payload is list[list[str]] of cells

    To avoid duplicate text from nested wrapper elements (Outlook stacks
    <div><p>X</p></div>), we emit text only for "leaf" paragraph-like nodes
    — ones that don't contain another paragraph-like element or a table.
    """
    body = soup.body or soup

    # First, find the index in document order of every <table> we want to
    # treat as a unit, plus every paragraph "leaf" we want to emit.
    consumed_inside_table: set[int] = set()

    def descendants_in_order(el: Tag):
        for d in el.descendants:
            yield d

    # Pre-mark descendants of each table so we don't emit text from inside.
    tables = body.find_all("table")
    for tab in tables:
        for d in tab.descendants:
            consumed_inside_table.add(id(d))

    seen_table_ids: set[int] = set()

    for d in body.descendants:
        if not isinstance(d, Tag):
            continue
        if d.name == "table":
            if id(d) in seen_table_ids:
                continue
            # Skip tables nested inside another table (rare, but be safe)
            if d.find_parent("table") is not None and d.find_parent("table") is not d:
                continue
            seen_table_ids.add(id(d))
            rows = _extract_table_rows(d)
            if rows:
                # If table contains the From/Sent/Subject header block, skip it
                first_two_rows = " ".join(c for r in rows[:2] for c in r).lower()
                if "from:" in first_two_rows or "subject:" in first_two_rows:
                    continue
                yield ("table", rows)
            continue
        if d.name not in ("p", "div", "li"):
            continue
        if id(d) in consumed_inside_table:
            continue
        # Only emit if this is a "leaf" — no nested paragraph-like element
        if d.find(["p", "div", "li", "table"]) is not None:
            continue
        text = _clean(d.get_text(" "))
        if not text:
            continue
        yield ("text", text)


def _extract_table_rows(table: Tag) -> list[list[str]]:
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        cells = [_clean(td.get_text(" ")) for td in tr.find_all(["td", "th"])]
        # Drop trailing empty cells
        while cells and cells[-1] == "":
            cells.pop()
        if cells:
            rows.append(cells)
    return rows


# ---------------- section header matching ----------------

def _match_section_header(line: str) -> Optional[str]:
    s = _clean(line).rstrip(":")
    s_norm = re.sub(r"\s+", "", s).lower()
    for h in SECTION_HEADERS:
        if re.sub(r"\s+", "", h).lower() == s_norm:
            return h
    return None


# ---------------- ingestion ----------------

_OPEN_SHORTS_RE = re.compile(r"^Open Shorts?:\s*(.*)$", re.IGNORECASE)
_BUY_TO_COVER_RE = re.compile(r"^Buy to Cover:?\s*(.*)$", re.IGNORECASE)
_SELL_SHORT_LIMIT_RE = re.compile(r"^Sell\s+Short\s+Limit", re.IGNORECASE)
_SELL_100_BELOW_RE = re.compile(r"^Sell\s+100%?\s+of\s+the\s+names\s+below", re.IGNORECASE)


def _split_tickers(s: str) -> list[str]:
    s = _clean(s)
    s = re.split(r"\s+-\s+", s, maxsplit=1)[0]  # strip trailing "- MOC"
    parts = [p.strip().upper() for p in re.split(r"[,;]", s) if p.strip()]
    return [p for p in parts if re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,8}", p)]


def _is_signature(text: str) -> bool:
    return bool(SIGNATURE_LINES_RE.match(_clean(text)))


def _ingest_text(parsed: ParsedEmail, section: Optional[str], text: str) -> None:
    if not section:
        return
    if _is_signature(text):
        return
    if section == "1114x S&P 500 Exposure":
        if text:
            parsed.futures_instructions.append(MacroInstruction(section=section, text=text))
        return
    if section == "1114x with Stocks":
        if _SELL_100_BELOW_RE.match(text):
            parsed.macro_instructions.append(MacroInstruction(section=section, text=text))
        return
    if section == "Short RSI Thrust System":
        m = _OPEN_SHORTS_RE.match(text)
        if m:
            parsed.open_shorts_info.extend(_split_tickers(m.group(1)))
            return
        m = _BUY_TO_COVER_RE.match(text)
        if m:
            parsed.buy_to_cover.extend(_split_tickers(m.group(1)))
            return
        # Header line for the table; ignore
        if _SELL_SHORT_LIMIT_RE.match(text):
            return
        return
    if section == "Global Macro":
        if text:
            parsed.macro_instructions.append(MacroInstruction(section=section, text=text))


def _ingest_table(parsed: ParsedEmail, section: Optional[str], rows: list[list[str]]) -> None:
    if not section or not rows:
        return
    headers = [c.lower() for c in rows[0]]
    has = lambda kw: any(kw in h for h in headers)

    # Liquidation table (7 cols)
    if has("symbol") and has("trade") and has("date") and (has("price") or has("pric")):
        _ingest_liquidation_table(parsed, rows[1:])
        return

    # Standard RSI: Symbol | Trade | Limit Pric
    if has("symbol") and has("trade") and (has("limit") or has("pric")):
        _ingest_rsi_table_standard(parsed, rows[1:], section)
        return

    # Pre-sized RSI: Ticker | Limit Price | Shares
    if has("ticker") and has("limit") and (has("share") or has("shares")):
        _ingest_rsi_table_with_shares(parsed, rows[1:], section)
        return

    parsed.parse_warnings.append(
        f"Unrecognized table in section {section!r}: headers={rows[0]}"
    )


def _is_valid_ticker(sym: str) -> bool:
    return bool(re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,8}", _clean(sym).upper()))


def _ingest_rsi_table_standard(parsed: ParsedEmail, rows: list[list[str]], section: str) -> None:
    for row in rows:
        cells = (row + ["", "", ""])[:3]
        sym = _clean(cells[0]).upper()
        trade_text = _clean(cells[1])
        limit = _to_float(cells[2])
        if not _is_valid_ticker(sym) or not trade_text:
            continue
        # Provisional kind; reclassified after we know open_shorts_info
        kind = _classify_trade_text(trade_text, limit)
        parsed.rsi_trades.append(ParsedTrade(
            symbol=sym,
            kind=kind,
            limit_price=limit,
            raw_trade_text=trade_text,
            section=section,
        ))


def _ingest_rsi_table_with_shares(parsed: ParsedEmail, rows: list[list[str]], section: str) -> None:
    """Pre-sized table: Ticker | Limit Price | Shares.  Every row is a NEW_SHORT."""
    for row in rows:
        cells = (row + ["", "", ""])[:3]
        sym = _clean(cells[0]).upper()
        limit = _to_float(cells[1])
        shares = _to_int(cells[2])
        if not _is_valid_ticker(sym):
            continue
        kind = TradeKind.NEW_SHORT if (limit and shares) else TradeKind.SKIP_TRACKING
        parsed.rsi_trades.append(ParsedTrade(
            symbol=sym,
            kind=kind,
            limit_price=limit,
            explicit_shares=shares,
            raw_trade_text="Open Short (pre-sized)",
            section=section,
        ))


def _classify_trade_text(trade_text: str, limit: Optional[float]) -> TradeKind:
    t = trade_text.lower()
    if "n-bar" in t or "nbar" in t:
        return TradeKind.CLOSE_NBAR
    if "max loss" in t or "stop" in t:
        return TradeKind.CLOSE_MAXLOSS
    if "profit" in t:
        return TradeKind.CLOSE_PROFIT
    if "open short" in t:
        return TradeKind.NEW_SHORT if (limit and limit > 0) else TradeKind.SKIP_TRACKING
    return TradeKind.SKIP_TRACKING


def _reclassify_open_short_blanks(parsed: ParsedEmail) -> None:
    """If an Open-Short row has no limit and the ticker is already in
    Open Shorts:, mark it as tracking-only with a note."""
    open_set = {s.upper() for s in parsed.open_shorts_info}
    for t in parsed.rsi_trades:
        if t.kind != TradeKind.SKIP_TRACKING:
            continue
        if "open short" in t.raw_trade_text.lower() and t.limit_price is None:
            if t.symbol in open_set:
                t.notes = "Already in Open Shorts: tracking only"
            else:
                t.notes = "Open Short with no price (no action)"


def _ingest_liquidation_table(parsed: ParsedEmail, rows: list[list[str]]) -> None:
    for row in rows:
        cells = (row + [""] * 7)[:7]
        sym = _clean(cells[0]).upper()
        if not _is_valid_ticker(sym):
            continue
        parsed.stock_liquidations.append(ParsedTrade(
            symbol=sym,
            kind=TradeKind.LIQUIDATE_LONG,
            raw_trade_text=_clean(cells[1]),
            section="1114x with Stocks",
            entry_date=_clean(cells[2]) or None,
            entry_price=_to_float(cells[3]),
            exit_date=_clean(cells[4]) or None,
            exit_price=_to_float(cells[5]),
            pct_profit=_clean(cells[6]) or None,
        ))
