"""Test the parser against every historical email and print a readable report.

Run:  venv\\Scripts\\python.exe test_parser.py
"""
from __future__ import annotations

import sys
from pathlib import Path

from ib_trades.parser import parse_email_file


EMAIL_DIR = Path(r"C:\Users\WoodyWiegmann\Documents\IB TRADES")


def main() -> int:
    files = sorted(EMAIL_DIR.glob("*.htm"))
    if not files:
        print(f"No .htm files found in {EMAIL_DIR}")
        return 1

    fail = 0
    for f in files:
        try:
            parsed = parse_email_file(f)
        except Exception as e:  # noqa: BLE001
            print(f"\n===== {f.name} =====\nPARSE ERROR: {e}")
            fail += 1
            continue
        print_email(parsed)
    print(f"\n\nParsed {len(files)} files, {fail} errors.")
    return 0 if fail == 0 else 2


def print_email(p) -> None:
    print("\n" + "=" * 78)
    print(f"FILE:    {Path(p.source_file).name}")
    print(f"DATE:    {p.email_date}    SENT: {p.sent_timestamp}")
    print(f"SUBJECT: {p.subject}    {'(REPLY)' if p.is_reply else ''}")
    print(f"FROM:    {p.sender}")

    if p.futures_instructions:
        print("\n[1] 1114x S&P 500 Exposure:")
        for m in p.futures_instructions:
            print(f"     - {m.text}")

    if p.stock_liquidations:
        print("\n[2] 1114x with Stocks (LIQUIDATE):")
        for t in p.stock_liquidations:
            print(f"     - {t.symbol:6s} entry {t.entry_date} @ {t.entry_price} "
                  f"-> exit {t.exit_date} @ {t.exit_price}  ({t.pct_profit})")

    print("\n[3] Short RSI Thrust System:")
    if p.open_shorts_info:
        print(f"     Open Shorts (info):  {', '.join(p.open_shorts_info)}")
    if p.buy_to_cover:
        print(f"     Buy to Cover (MOC):  {', '.join(p.buy_to_cover)}")
    if p.rsi_trades:
        print(f"     RSI table rows ({len(p.rsi_trades)}):")
        for t in p.rsi_trades:
            lp = f"@ {t.limit_price}" if t.limit_price is not None else "(no price)"
            print(f"       - {t.symbol:6s} [{t.raw_trade_text:18s}] {lp:20s} -> {t.kind.value}")

    if p.macro_instructions:
        print("\n[4] Global Macro:")
        for m in p.macro_instructions:
            print(f"     - [{m.section}] {m.text}")

    actionable = p.actionable_trades()
    print(f"\n>>> ACTIONABLE: {len(actionable)} trades")
    for t in actionable:
        lp = f"@ {t.limit_price}" if t.limit_price is not None else ""
        print(f"     {t.kind.value:18s} {t.symbol:6s} {lp}")

    if p.parse_warnings:
        print("\n!! WARNINGS:")
        for w in p.parse_warnings:
            print(f"     - {w}")


if __name__ == "__main__":
    sys.exit(main())
