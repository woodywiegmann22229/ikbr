"""Streamlit UI for reviewing and submitting Dan's daily trades to Interactive Brokers.

Run:  venv\\Scripts\\streamlit.exe run app.py
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from ib_trades.config import get_settings
from ib_trades.ib_client import AccountSnapshot, IBClient
from ib_trades.models import (
    IBAction,
    IBOrderType,
    NormalizedOrder,
    ParsedEmail,
    TradeKind,
)
from ib_trades.normalizer import SizingContext, normalize_email
from ib_trades.parser import parse_email_file, parse_email_html

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

st.set_page_config(page_title="Systematic Alpha → IB", layout="wide", page_icon="📈")

# ---------------- session state ----------------

def _init_state() -> None:
    ss = st.session_state
    ss.setdefault("settings", get_settings())
    ss.setdefault("ib", None)               # IBClient
    ss.setdefault("account", None)          # AccountSnapshot
    ss.setdefault("parsed", None)           # ParsedEmail
    ss.setdefault("orders_df", None)        # pd.DataFrame
    ss.setdefault("orders_source", None)    # list[NormalizedOrder] (originals)
    ss.setdefault("submission_log", [])     # list of dicts

_init_state()
s = st.session_state
cfg = s.settings


# ---------------- sidebar: connection & config ----------------

with st.sidebar:
    st.header("⚙️ Configuration")

    cfg.ib_host = st.text_input("IB host", cfg.ib_host)
    cfg.ib_port = st.number_input(
        "IB port",
        value=cfg.ib_port,
        step=1,
        help="TWS paper=7497, live=7496 · Gateway paper=4002, live=4001",
    )
    cfg.ib_client_id = st.number_input("Client ID", value=cfg.ib_client_id, step=1)
    cfg.ib_account = st.text_input("Account ID (blank = default)", cfg.ib_account)
    cfg.paper_mode = st.toggle("Paper mode", value=cfg.paper_mode,
                                help="Cosmetic label only — actual safety depends on the port")
    cfg.position_size_pct = st.number_input(
        "Position size % of NAV", value=cfg.position_size_pct, step=0.5, min_value=0.1
    )
    cfg.max_order_notional = st.number_input(
        "Max order notional ($)", value=cfg.max_order_notional, step=10_000.0
    )
    cfg.dry_run = st.toggle("Dry-run (don't transmit)", value=cfg.dry_run)

    st.divider()
    st.subheader("📡 IB Connection")

    if s.ib and s.ib.is_connected():
        st.success(f"Connected · clientId {cfg.ib_client_id}")
        if st.button("Disconnect", width="stretch"):
            s.ib.disconnect()
            s.ib = None
            s.account = None
            st.rerun()
    else:
        if st.button("Connect to IB", type="primary", width="stretch"):
            try:
                client = IBClient(cfg.ib_host, int(cfg.ib_port), int(cfg.ib_client_id), cfg.ib_account)
                client.connect()
                s.ib = client
                st.rerun()
            except Exception as e:  # noqa: BLE001
                st.error(f"Connect failed: {e}")

    if s.ib and s.ib.is_connected():
        if st.button("🔄 Refresh account", width="stretch"):
            try:
                s.account = s.ib.get_account_snapshot()
            except Exception as e:  # noqa: BLE001
                st.error(f"Snapshot failed: {e}")
        if s.account is None:
            try:
                s.account = s.ib.get_account_snapshot()
            except Exception as e:  # noqa: BLE001
                st.warning(f"Could not fetch snapshot yet: {e}")

        if s.account:
            st.metric("Net Liquidation", f"${s.account.net_liquidation:,.0f}")
            st.caption(f"Account: `{s.account.account_id}`")
            st.caption(f"Buying power: ${s.account.buying_power:,.0f}")
            st.caption(f"Positions held: {len(s.account.positions)}")


# ---------------- main: title + status banner ----------------

mode_label = "🟢 PAPER" if cfg.paper_mode else "🔴 LIVE"
dry_label = " · DRY-RUN" if cfg.dry_run else ""
st.title(f"Systematic Alpha → Interactive Brokers  {mode_label}{dry_label}")
st.caption(
    "Parse Dan's daily trade email · review · click submit. "
    "Orders are constructed with `transmit=True`, so review carefully before clicking SUBMIT."
)

# ---------------- helpers (defined before any call site) ----------------

def _row_to_order(row, source):
    base = next((o for o in source if o.symbol == row["symbol"]), None)
    return NormalizedOrder(
        symbol=row["symbol"],
        action=IBAction(row["action"]),
        quantity=int(row["qty"] or 0),
        order_type=IBOrderType(row["order_type"]),
        limit_price=float(row["limit"]) if pd.notna(row.get("limit")) else None,
        tif=row.get("tif") or "DAY",
        source_trade=base.source_trade if base else None,
        note=row.get("note") or "",
    )


def _submit_orders(df):
    if s.ib is None or not s.ib.is_connected():
        st.error("Not connected to IB.")
        return
    results = []
    log_path = Path(cfg.log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    fp = (log_path / f"trades_{datetime.now():%Y-%m-%d}.jsonl").open("a", encoding="utf-8")
    progress = st.progress(0.0, text="Submitting…")
    total = len(df)
    for i, (_, row) in enumerate(df.iterrows(), start=1):
        no = _row_to_order(row, s.orders_source or [])
        result = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "symbol": no.symbol,
            "descriptor": no.descriptor,
        }
        try:
            if cfg.dry_run:
                result["status"] = "DRY-RUN (not sent)"
            else:
                trade = s.ib.place_order(
                    no,
                    exchange=cfg.exchange,
                    primary_exchange=cfg.primary_exchange,
                    currency=cfg.currency,
                    transmit=True,
                )
                result["status"] = trade.orderStatus.status
                result["order_id"] = trade.order.orderId
                result["perm_id"] = trade.order.permId
        except Exception as e:  # noqa: BLE001
            result["status"] = "ERROR"
            result["error"] = str(e)
        results.append(result)
        fp.write(json.dumps(result) + "\n")
        progress.progress(i / total, text=f"Submitted {i}/{total}")
    fp.close()
    s.submission_log.extend(results)
    progress.empty()
    st.success(f"Submitted {total} order(s). See results below and {log_path}.")


# ---------------- 1. pick / upload email ----------------

st.subheader("1. Load today's email")

c1, c2 = st.columns([2, 1])
with c1:
    folder = Path(cfg.email_folder)
    htm_files = sorted(folder.glob("*.htm"), reverse=True) if folder.exists() else []
    file_options = ["— select file —"] + [f.name for f in htm_files]
    sel = st.selectbox(f"Files in {cfg.email_folder}", options=file_options, index=0)
with c2:
    uploaded = st.file_uploader("…or upload a .htm directly", type=["htm", "html"])

if st.button("📥 Parse email", type="primary"):
    if uploaded is not None:
        html = uploaded.read().decode("utf-8", errors="ignore")
        s.parsed = parse_email_html(html, source_file=uploaded.name)
    elif sel and sel != "— select file —":
        s.parsed = parse_email_file(folder / sel)
    else:
        st.error("Pick a file from the dropdown or upload one.")
        s.parsed = None
    s.orders_df = None
    s.orders_source = None


# ---------------- 2. parsed preview ----------------

parsed: ParsedEmail | None = s.parsed
if parsed is None:
    st.info("Load an email above to begin.")
    st.stop()

st.subheader("2. Parsed email")
left, right = st.columns([1, 1])

with left:
    st.markdown(f"**Date**: `{parsed.email_date}`  ·  **Reply**: `{parsed.is_reply}`")
    st.markdown(f"**From**: {parsed.sender}")
    st.markdown(f"**Sent**: {parsed.sent_timestamp}")
    st.markdown(f"**Subject**: {parsed.subject}")

with right:
    if parsed.parse_warnings:
        for w in parsed.parse_warnings:
            st.warning(w)

with st.expander("Section [1] · 1114x S&P 500 Exposure (futures/macro)", expanded=bool(parsed.futures_instructions)):
    if parsed.futures_instructions:
        for m in parsed.futures_instructions:
            st.write(f"• {m.text}")
        st.info("Free-text futures instructions are **not** auto-converted to orders. Place these manually.")
    else:
        st.caption("(empty)")

with st.expander(
    f"Section [2] · 1114x with Stocks (liquidations)  ·  {len(parsed.stock_liquidations)} rows",
    expanded=bool(parsed.stock_liquidations),
):
    if parsed.stock_liquidations:
        st.dataframe(pd.DataFrame([
            dict(symbol=t.symbol, entry_date=t.entry_date, entry_price=t.entry_price,
                 exit_date=t.exit_date, exit_price=t.exit_price, pct_profit=t.pct_profit)
            for t in parsed.stock_liquidations
        ]), hide_index=True, width="stretch")
    else:
        st.caption("(empty)")

with st.expander("Section [3] · Short RSI Thrust System", expanded=True):
    cA, cB = st.columns(2)
    with cA:
        st.markdown("**Open Shorts (info only):**")
        st.write(", ".join(parsed.open_shorts_info) or "_(none)_")
    with cB:
        st.markdown("**Buy to Cover (MOC):**")
        st.write(", ".join(parsed.buy_to_cover) or "_(none)_")
    if parsed.rsi_trades:
        st.dataframe(pd.DataFrame([
            dict(symbol=t.symbol, trade=t.raw_trade_text, limit=t.limit_price,
                 shares=t.explicit_shares, classified=t.kind.value, note=t.notes)
            for t in parsed.rsi_trades
        ]), hide_index=True, width="stretch")

with st.expander(
    f"Section [4] · Global Macro  ·  {len(parsed.macro_instructions)} lines",
    expanded=bool(parsed.macro_instructions),
):
    if parsed.macro_instructions:
        for m in parsed.macro_instructions:
            st.write(f"• _{m.section}_ — {m.text}")
        st.info("Macro instructions are **not** auto-converted. Place these manually.")
    else:
        st.caption("(empty)")


# ---------------- 3. build normalized orders ----------------

st.subheader("3. Compute normalized orders")

can_build = parsed is not None
need_ib = any(
    t.kind in (
        TradeKind.NEW_SHORT,
        TradeKind.COVER_MOC,
        TradeKind.CLOSE_NBAR,
        TradeKind.CLOSE_PROFIT,
        TradeKind.CLOSE_MAXLOSS,
        TradeKind.LIQUIDATE_LONG,
    )
    for t in parsed.actionable_trades()
)

c1, c2, c3 = st.columns([1, 1, 2])
with c1:
    use_ib = st.toggle("Use live IB NAV/positions", value=bool(s.account),
                       help="If off, you can enter a hypothetical NAV below for dry-run sizing.")
with c2:
    if not use_ib:
        manual_nav = st.number_input("Hypothetical NAV ($)", value=1_000_000, step=10_000)
    else:
        manual_nav = None
with c3:
    if use_ib and not s.account:
        st.warning("Connect to IB and refresh account in the sidebar first.")

if st.button("🧮 Build orders"):
    if use_ib:
        if s.account is None:
            st.error("No account snapshot. Connect to IB.")
        else:
            ctx = SizingContext(
                net_liquidation=s.account.net_liquidation,
                position_size_pct=cfg.position_size_pct,
                max_order_notional=cfg.max_order_notional,
                positions=s.account.positions,
            )
            s.orders_source = normalize_email(parsed, ctx)
    else:
        ctx = SizingContext(
            net_liquidation=float(manual_nav or 0),
            position_size_pct=cfg.position_size_pct,
            max_order_notional=cfg.max_order_notional,
            positions={},
        )
        s.orders_source = normalize_email(parsed, ctx)

    s.orders_df = pd.DataFrame([
        dict(
            include=(o.quantity > 0),
            symbol=o.symbol,
            action=o.action.value,
            qty=int(o.quantity),
            order_type=o.order_type.value,
            limit=o.limit_price,
            tif=o.tif,
            note=o.note,
            warnings="; ".join(o.warnings),
            source_kind=o.source_trade.kind.value if o.source_trade else "",
        )
        for o in s.orders_source
    ])


# ---------------- 4. review + edit ----------------

if s.orders_df is not None and not s.orders_df.empty:
    st.subheader("4. Review & edit before submission")

    edited = st.data_editor(
        s.orders_df,
        hide_index=True,
        width="stretch",
        num_rows="fixed",
        column_config={
            "include": st.column_config.CheckboxColumn("Send?", help="Uncheck to skip this order"),
            "symbol": st.column_config.TextColumn(disabled=True),
            "action": st.column_config.SelectboxColumn(options=["BUY", "SELL", "SSHORT"]),
            "qty": st.column_config.NumberColumn(min_value=0, step=1),
            "order_type": st.column_config.SelectboxColumn(options=["LMT", "MKT", "MOC"]),
            "limit": st.column_config.NumberColumn(format="%.4f"),
            "tif": st.column_config.SelectboxColumn(options=["DAY", "GTC", "IOC", "OPG"]),
            "note": st.column_config.TextColumn(disabled=True),
            "warnings": st.column_config.TextColumn(disabled=True),
            "source_kind": st.column_config.TextColumn(disabled=True),
        },
        key="orders_editor",
    )
    s.orders_df = edited

    # Summary
    will_send = edited[edited["include"] == True]
    notional = sum(
        (row["qty"] or 0) * (row["limit"] or 0)
        for _, row in will_send.iterrows()
        if row["order_type"] == "LMT"
    )
    cA, cB, cC = st.columns(3)
    cA.metric("Orders to send", len(will_send))
    cB.metric("Skipped", len(edited) - len(will_send))
    cC.metric("Limit-order notional", f"${notional:,.0f}")

    danger = (notional > cfg.max_order_notional) or any(will_send["qty"] <= 0)
    if danger:
        st.warning("⚠️ Review carefully — at least one order has qty <= 0 or notional exceeds the cap.")

    # -------- 5. submit --------
    st.subheader("5. Submit")

    can_submit = bool(s.ib and s.ib.is_connected()) and not cfg.dry_run and len(will_send) > 0
    confirm = st.checkbox(
        f"I confirm sending {len(will_send)} order(s) in **{'PAPER' if cfg.paper_mode else 'LIVE'}** mode "
        f"(port {cfg.ib_port})",
        value=False,
    )
    btn_label = "🚀 SUBMIT ALL CHECKED ORDERS" if not cfg.dry_run else "🧪 DRY-RUN (no transmit)"
    if st.button(btn_label, type="primary", disabled=not confirm or len(will_send) == 0):
        _submit_orders(will_send)

    if s.submission_log:
        st.subheader("Submission results")
        st.dataframe(pd.DataFrame(s.submission_log), hide_index=True, width="stretch")


