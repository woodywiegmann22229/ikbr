"""Runtime configuration. Read from .env / environment variables."""
from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # IB connection
    ib_host: str = "127.0.0.1"
    ib_port: int = 7497  # 7497 = TWS paper, 7496 = TWS live, 4002 = Gateway paper, 4001 = Gateway live
    ib_client_id: int = 7

    # Account
    ib_account: str = ""              # leave blank to use TWS default
    paper_mode: bool = True            # convenience flag for UI labeling

    # Strategy
    position_size_pct: float = 3.0     # 3% of NetLiquidation per new short
    exchange: str = "SMART"
    primary_exchange: str = "NASDAQ"   # fallback; SMART routing usually fine
    currency: str = "USD"

    # Paths
    email_folder: str = r"C:\Users\WoodyWiegmann\Documents\IB TRADES"
    log_dir: str = "logs"

    # Safety
    max_order_notional: float = 500_000.0  # reject any single order > this $ amount
    dry_run: bool = False                  # if True, never transmit (Streamlit toggles this)

    model_config = SettingsConfigDict(env_file=".env", env_prefix="IBT_", extra="ignore")


def get_settings() -> Settings:
    return Settings()
