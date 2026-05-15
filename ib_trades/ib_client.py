"""ib_async wrapper: connect to TWS/Gateway, fetch NAV & positions, place orders.

Designed for synchronous use from Streamlit. ib_async runs its own event loop
under the hood, so we keep the API simple and blocking.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from ib_async import IB, LimitOrder, MarketOrder, Order, Stock, Trade

from .models import IBAction, IBOrderType, NormalizedOrder

logger = logging.getLogger(__name__)


@dataclass
class AccountSnapshot:
    account_id: str
    net_liquidation: float
    cash: float
    buying_power: float
    positions: dict[str, float]   # symbol -> signed quantity


class IBClient:
    """Thin synchronous wrapper around ib_async.IB.

    Do NOT call util.patchAsyncio() here — that's a Jupyter-only helper that
    breaks the event loop when running in a normal Python process / Streamlit.
    """

    def __init__(self, host: str, port: int, client_id: int, account: str = ""):
        self.host = host
        self.port = port
        self.client_id = client_id
        self.account = account
        self.ib = IB()

    # -------- connection --------

    def connect(self, timeout: float = 8.0) -> None:
        if self.ib.isConnected():
            return
        self.ib.connect(self.host, self.port, clientId=self.client_id, timeout=timeout)
        logger.info("Connected to IB at %s:%s (clientId=%s)", self.host, self.port, self.client_id)

    def disconnect(self) -> None:
        if self.ib.isConnected():
            self.ib.disconnect()

    def is_connected(self) -> bool:
        return self.ib.isConnected()

    # -------- account / positions --------

    def get_account_snapshot(self) -> AccountSnapshot:
        if not self.ib.isConnected():
            raise RuntimeError("IB not connected")
        # Resolve account
        account = self.account or (self.ib.managedAccounts() or [""])[0]
        # Account values
        nav = 0.0
        cash = 0.0
        bp = 0.0
        for av in self.ib.accountSummary(account):
            if av.tag == "NetLiquidation":
                nav = _safe_float(av.value)
            elif av.tag == "TotalCashValue":
                cash = _safe_float(av.value)
            elif av.tag == "BuyingPower":
                bp = _safe_float(av.value)
        # Positions
        positions: dict[str, float] = {}
        for pos in self.ib.positions(account):
            sym = (pos.contract.symbol or "").upper()
            if sym:
                positions[sym] = float(pos.position)
        return AccountSnapshot(
            account_id=account,
            net_liquidation=nav,
            cash=cash,
            buying_power=bp,
            positions=positions,
        )

    # -------- contracts --------

    def resolve_stock(self, symbol: str, exchange: str = "SMART",
                      primary_exchange: str = "NASDAQ",
                      currency: str = "USD") -> Stock:
        c = Stock(symbol, exchange, currency, primaryExchange=primary_exchange)
        try:
            self.ib.qualifyContracts(c)
        except Exception as e:  # noqa: BLE001
            logger.warning("Could not qualify %s: %s", symbol, e)
        return c

    # -------- order placement --------

    def build_order(self, no: NormalizedOrder, transmit: bool) -> Order:
        """Translate our NormalizedOrder into an ib_async Order object."""
        if no.order_type == IBOrderType.LMT:
            if no.limit_price is None:
                raise ValueError(f"LMT order for {no.symbol} requires limit_price")
            o = LimitOrder(
                action=no.action.value if no.action != IBAction.SSHORT else "SELL",
                totalQuantity=no.quantity,
                lmtPrice=no.limit_price,
                tif=no.tif,
                transmit=transmit,
            )
        elif no.order_type == IBOrderType.MOC:
            o = Order()
            o.action = no.action.value if no.action != IBAction.SSHORT else "SELL"
            o.totalQuantity = no.quantity
            o.orderType = "MOC"
            o.tif = no.tif
            o.transmit = transmit
        elif no.order_type == IBOrderType.MKT:
            o = MarketOrder(
                action=no.action.value if no.action != IBAction.SSHORT else "SELL",
                totalQuantity=no.quantity,
                tif=no.tif,
            )
            o.transmit = transmit
        else:
            raise ValueError(f"Unsupported order type: {no.order_type}")

        # Short-sale flag
        if no.action == IBAction.SSHORT:
            # IB supports a short-sale order via action="SSHORT" but only on
            # certain venues. SMART routing tolerates plain SELL + short-sale
            # short flag. We send SELL (set above) and let IB infer short from
            # position state. For explicit shorting on supported venues:
            o.action = "SSHORT"

        return o

    def place_order(self, no: NormalizedOrder, exchange: str, primary_exchange: str,
                    currency: str, transmit: bool = True) -> Trade:
        contract = self.resolve_stock(no.symbol, exchange, primary_exchange, currency)
        order = self.build_order(no, transmit=transmit)
        if self.account:
            order.account = self.account
        trade = self.ib.placeOrder(contract, order)
        # Allow ib_async to spin briefly so OrderStatus updates flow back
        self.ib.sleep(0.1)
        return trade


def _safe_float(s: str | float | None) -> float:
    try:
        return float(s) if s is not None and s != "" else 0.0
    except (TypeError, ValueError):
        return 0.0
