"""Data models for parsed emails and normalized IB orders."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Optional


class TradeKind(str, Enum):
    NEW_SHORT = "NEW_SHORT"          # Open Short, has limit price -> SSHORT LMT
    COVER_MOC = "COVER_MOC"          # Buy to Cover (close short at market-on-close)
    CLOSE_NBAR = "CLOSE_NBAR"        # Short (n-bar) exit -> BUY MOC
    CLOSE_PROFIT = "CLOSE_PROFIT"    # Short (profit) -> BUY MOC
    CLOSE_MAXLOSS = "CLOSE_MAXLOSS"  # Short (max loss) -> BUY MOC
    LIQUIDATE_LONG = "LIQUIDATE_LONG"  # "Sell 100% of the names below"
    MACRO_TEXT = "MACRO_TEXT"        # Free-text instruction (futures/macro)
    SKIP_TRACKING = "SKIP_TRACKING"  # Row present but no action (e.g. Open Short with no price for already-open ticker)


@dataclass
class ParsedTrade:
    """A single trade extracted from the email — pre-normalization."""
    symbol: str
    kind: TradeKind
    limit_price: Optional[float] = None
    explicit_shares: Optional[int] = None  # populated by the 04/30+ "Shares" column
    raw_trade_text: str = ""        # exact "Trade" cell text from email
    section: str = ""               # source section header
    notes: str = ""                 # any extra context
    # For LIQUIDATE_LONG rows we may also have entry/exit data
    entry_date: Optional[str] = None
    entry_price: Optional[float] = None
    exit_date: Optional[str] = None
    exit_price: Optional[float] = None
    pct_profit: Optional[str] = None


@dataclass
class MacroInstruction:
    """Free-text instruction that doesn't fit the structured tables."""
    section: str
    text: str


@dataclass
class ParsedEmail:
    """Fully-parsed Dan Russo trade email."""
    source_file: str
    email_date: Optional[date]
    sent_timestamp: Optional[str]
    sender: str
    subject: str
    is_reply: bool                  # "Re:" prefix in subject

    # Section 1 + 4: free-text macro instructions
    futures_instructions: list[MacroInstruction] = field(default_factory=list)
    macro_instructions: list[MacroInstruction] = field(default_factory=list)

    # Section 2: stock liquidations (rare — only on rebalance days)
    stock_liquidations: list[ParsedTrade] = field(default_factory=list)

    # Section 3 (RSI):
    open_shorts_info: list[str] = field(default_factory=list)   # informational only
    buy_to_cover: list[str] = field(default_factory=list)       # tickers to cover MOC
    rsi_trades: list[ParsedTrade] = field(default_factory=list)  # table rows

    parse_warnings: list[str] = field(default_factory=list)

    def actionable_trades(self) -> list[ParsedTrade]:
        """Trades the user should actually submit (excludes tracking-only rows).

        Dedup rule: if a ticker appears in BOTH `buy_to_cover` and as a CLOSE_*
        row in the RSI table, we keep only the RSI table row (it has the more
        specific reason: n-bar / profit / max-loss). Both actions are BUY MOC
        on the same short, so collapsing is safe and prevents duplicate orders.
        """
        actionable: list[ParsedTrade] = []
        close_kinds = {
            TradeKind.CLOSE_NBAR,
            TradeKind.CLOSE_PROFIT,
            TradeKind.CLOSE_MAXLOSS,
        }
        rsi_close_symbols = {
            t.symbol.upper() for t in self.rsi_trades if t.kind in close_kinds
        }
        # Cover orders from "Buy to Cover:" line — skip if same ticker is
        # already a close-* row in the RSI table (dedup).
        for sym in self.buy_to_cover:
            if sym.upper() in rsi_close_symbols:
                continue
            actionable.append(ParsedTrade(
                symbol=sym,
                kind=TradeKind.COVER_MOC,
                raw_trade_text="Buy to Cover - MOC",
                section="Short RSI Thrust System",
            ))
        # RSI table rows that aren't tracking-only
        for t in self.rsi_trades:
            if t.kind != TradeKind.SKIP_TRACKING:
                actionable.append(t)
        # Liquidations (rare)
        for t in self.stock_liquidations:
            if t.kind != TradeKind.SKIP_TRACKING:
                actionable.append(t)
        return actionable


# -------- Normalized (post-sizing) orders for IB submission --------

class IBAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    SSHORT = "SSHORT"   # short-sale (IB-specific)


class IBOrderType(str, Enum):
    LMT = "LMT"
    MKT = "MKT"
    MOC = "MOC"


@dataclass
class NormalizedOrder:
    symbol: str
    action: IBAction
    quantity: int
    order_type: IBOrderType
    limit_price: Optional[float] = None
    tif: str = "DAY"
    source_trade: Optional[ParsedTrade] = None
    note: str = ""           # human-readable annotation for review UI
    warnings: list[str] = field(default_factory=list)

    @property
    def descriptor(self) -> str:
        parts = [self.action.value, str(self.quantity), self.symbol, self.order_type.value]
        if self.limit_price is not None:
            parts.append(f"@ {self.limit_price}")
        return " ".join(parts)
