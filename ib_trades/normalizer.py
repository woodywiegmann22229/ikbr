"""Convert a ParsedEmail into a list of NormalizedOrder objects ready for IB.

Sizing rules:
- NEW_SHORT (no explicit shares): qty = floor(NAV * pos_size_pct / limit_price)
- NEW_SHORT (with explicit shares from pre-sized table): use shares as-is
- COVER_MOC / CLOSE_*: qty = abs(current short position in IB), fallback to 0
- LIQUIDATE_LONG: qty = current long position in IB, fallback to 0
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional

from .models import (
    IBAction,
    IBOrderType,
    NormalizedOrder,
    ParsedEmail,
    ParsedTrade,
    TradeKind,
)


@dataclass
class SizingContext:
    """Inputs required to compute share counts."""
    net_liquidation: float
    position_size_pct: float
    max_order_notional: float
    # Maps symbol -> current signed position (negative = short).
    positions: dict[str, float]


def normalize_email(
    parsed: ParsedEmail,
    ctx: SizingContext,
) -> list[NormalizedOrder]:
    """Return one NormalizedOrder per actionable trade in document order."""
    out: list[NormalizedOrder] = []
    for trade in parsed.actionable_trades():
        order = _normalize_one(trade, ctx)
        if order is not None:
            out.append(order)
    return out


def _normalize_one(trade: ParsedTrade, ctx: SizingContext) -> Optional[NormalizedOrder]:
    if trade.kind == TradeKind.NEW_SHORT:
        return _build_new_short(trade, ctx)
    if trade.kind == TradeKind.COVER_MOC:
        return _build_close_short(trade, ctx, reason="Buy to Cover (MOC)")
    if trade.kind == TradeKind.CLOSE_NBAR:
        return _build_close_short(trade, ctx, reason="n-bar exit (MOC)")
    if trade.kind == TradeKind.CLOSE_PROFIT:
        return _build_close_short(trade, ctx, reason="profit target (MOC)")
    if trade.kind == TradeKind.CLOSE_MAXLOSS:
        return _build_close_short(trade, ctx, reason="max loss (MOC)")
    if trade.kind == TradeKind.LIQUIDATE_LONG:
        return _build_liquidate_long(trade, ctx)
    return None


def _build_new_short(trade: ParsedTrade, ctx: SizingContext) -> Optional[NormalizedOrder]:
    warnings: list[str] = []

    if trade.explicit_shares and trade.explicit_shares > 0:
        qty = trade.explicit_shares
        sizing_note = f"explicit shares from email: {qty}"
    else:
        if not trade.limit_price or trade.limit_price <= 0:
            return NormalizedOrder(
                symbol=trade.symbol,
                action=IBAction.SSHORT,
                quantity=0,
                order_type=IBOrderType.LMT,
                limit_price=trade.limit_price,
                source_trade=trade,
                note="no limit price; cannot size",
                warnings=["Skipped: no limit price"],
            )
        if ctx.net_liquidation <= 0:
            return NormalizedOrder(
                symbol=trade.symbol,
                action=IBAction.SSHORT,
                quantity=0,
                order_type=IBOrderType.LMT,
                limit_price=trade.limit_price,
                source_trade=trade,
                note="NAV unknown",
                warnings=["Skipped: NAV not available"],
            )
        notional = ctx.net_liquidation * (ctx.position_size_pct / 100.0)
        qty = math.floor(notional / trade.limit_price)
        sizing_note = (
            f"{ctx.position_size_pct:.2f}% of ${ctx.net_liquidation:,.0f} "
            f"= ${notional:,.0f} / {trade.limit_price} -> {qty} shares"
        )

    # Max-notional circuit breaker
    if trade.limit_price:
        order_notional = qty * trade.limit_price
        if order_notional > ctx.max_order_notional:
            warnings.append(
                f"Order notional ${order_notional:,.0f} exceeds cap "
                f"${ctx.max_order_notional:,.0f}"
            )

    if qty <= 0:
        warnings.append("Computed qty <= 0")

    return NormalizedOrder(
        symbol=trade.symbol,
        action=IBAction.SSHORT,
        quantity=qty,
        order_type=IBOrderType.LMT,
        limit_price=trade.limit_price,
        tif="DAY",
        source_trade=trade,
        note=sizing_note,
        warnings=warnings,
    )


def _build_close_short(
    trade: ParsedTrade,
    ctx: SizingContext,
    reason: str,
) -> NormalizedOrder:
    """Close a short position with a BUY MOC order."""
    pos = ctx.positions.get(trade.symbol, 0.0)
    warnings: list[str] = []
    if pos >= 0:
        warnings.append(
            f"No short position to cover (IB position = {pos}). Order will be skipped."
        )
        qty = 0
        note = f"close-short ({reason}); no IB short position found"
    else:
        qty = int(abs(pos))
        note = f"close-short ({reason}); IB short position = {int(pos)} -> BUY {qty}"
    return NormalizedOrder(
        symbol=trade.symbol,
        action=IBAction.BUY,
        quantity=qty,
        order_type=IBOrderType.MOC,
        limit_price=None,
        tif="DAY",
        source_trade=trade,
        note=note,
        warnings=warnings,
    )


def _build_liquidate_long(trade: ParsedTrade, ctx: SizingContext) -> NormalizedOrder:
    pos = ctx.positions.get(trade.symbol, 0.0)
    warnings: list[str] = []
    if pos <= 0:
        warnings.append(
            f"No long position to liquidate (IB position = {pos}). Order will be skipped."
        )
        qty = 0
        note = "liquidate-long; no IB long position found"
    else:
        qty = int(pos)
        note = f"liquidate-long; IB long position = {int(pos)} -> SELL {qty}"
    return NormalizedOrder(
        symbol=trade.symbol,
        action=IBAction.SELL,
        quantity=qty,
        order_type=IBOrderType.MOC,  # safest default; user can change in UI
        limit_price=None,
        tif="DAY",
        source_trade=trade,
        note=note,
        warnings=warnings,
    )
