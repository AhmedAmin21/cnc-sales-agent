"""Centralized configuration loader (reads .env without exposing secrets)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"

load_dotenv(ROOT_DIR / ".env", override=False)


@dataclass(frozen=True)
class Settings:
    # LLM
    llm_provider: str = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    llm_fallback_provider: str = os.getenv("LLM_FALLBACK_PROVIDER", "nous").strip().lower()
    llm_model: str = os.getenv("LLM_MODEL", "google/gemini-3.7-flash").strip()
    nous_api_key: str = os.getenv("NOUS_API_KEY", "").strip()
    nous_base_url: str = os.getenv(
        "NOUS_BASE_URL", "https://inference-api.nousresearch.com/v1"
    ).strip().rstrip("/")
    nous_model: str = os.getenv("NOUS_MODEL", "google/gemini-3.7-flash").strip()
    nous_reader_model: str = os.getenv("NOUS_READER_MODEL", "").strip()
    nous_writer_model: str = os.getenv("NOUS_WRITER_MODEL", "").strip()
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.7-flash").strip()
    gemini_timeout_seconds: float = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "8.0"))
    llm_timeout_seconds: float = float(os.getenv("LLM_TIMEOUT_SECONDS", "25.0"))

    # ERPNext (Read-Only in Phase 1-3 + Draft-Only Quotation in Phase 4)
    erpnext_url: str = os.getenv("ERPNEXT_URL", "").strip().rstrip("/")
    erpnext_api_key: str = os.getenv("ERPNEXT_API_KEY", "").strip()
    erpnext_api_secret: str = os.getenv("ERPNEXT_API_SECRET", "").strip()
    erpnext_write_api_key: str = os.getenv("ERPNEXT_WRITE_API_KEY", "").strip()
    erpnext_write_api_secret: str = os.getenv("ERPNEXT_WRITE_API_SECRET", "").strip()
    erpnext_company: str = os.getenv("ERPNEXT_COMPANY", "CNC Leaders").strip()
    erpnext_customer_group: str = os.getenv(
        "ERPNEXT_CUSTOMER_GROUP", "Local Customers (عملاء محليين)"
    ).strip()
    erpnext_territory: str = os.getenv("ERPNEXT_TERRITORY", "Egypt").strip()
    erpnext_retail_price_list: str = os.getenv(
        "ERPNEXT_RETAIL_PRICE_LIST", "سعر البيع القطاعي بالجنية"
    ).strip()
    erpnext_timeout_seconds: float = float(os.getenv("ERPNEXT_TIMEOUT_SECONDS", "15.0"))
    erpnext_verify_ssl: bool = (
        os.getenv("ERPNEXT_VERIFY_SSL", "true").strip().lower() != "false"
    )
    dry_run_erp_writes: bool = (
        os.getenv("DRY_RUN_ERP_WRITES", "true").strip().lower() != "false"
    )

    # Local App & Telemetry
    app_host: str = os.getenv("APP_HOST", "127.0.0.1").strip()
    app_port: int = int(os.getenv("APP_PORT", "8000"))
    telemetry_db_path: str = os.getenv(
        "TELEMETRY_DB_PATH", str(DATA_DIR / "telemetry.sqlite3")
    ).strip()

    @property
    def active_model(self) -> str:
        if self.llm_provider == "nous":
            return self.nous_model or self.llm_model
        return self.gemini_model or self.llm_model

    def model_for(self, provider: str) -> str:
        if provider == "nous":
            return self.nous_model or self.llm_model
        return self.gemini_model or self.llm_model

    def reader_model_for(self, provider: str) -> str:
        if provider == "nous":
            return self.nous_reader_model or self.nous_model or self.llm_model
        return self.gemini_model or self.llm_model

    def writer_model_for(self, provider: str) -> str:
        if provider == "nous":
            return self.nous_writer_model or self.nous_model or self.llm_model
        return self.gemini_model or self.llm_model


def get_settings() -> Settings:
    load_dotenv(ROOT_DIR / ".env", override=False)
    return Settings(
        llm_provider=os.getenv("LLM_PROVIDER", "gemini").strip().lower(),
        llm_fallback_provider=os.getenv("LLM_FALLBACK_PROVIDER", "nous").strip().lower(),
        llm_model=os.getenv("LLM_MODEL", "google/gemini-3.7-flash").strip(),
        nous_api_key=os.getenv("NOUS_API_KEY", "").strip(),
        nous_base_url=os.getenv(
            "NOUS_BASE_URL", "https://inference-api.nousresearch.com/v1"
        ).strip().rstrip("/"),
        nous_model=os.getenv("NOUS_MODEL", "google/gemini-3.7-flash").strip(),
        nous_reader_model=os.getenv("NOUS_READER_MODEL", "").strip(),
        nous_writer_model=os.getenv("NOUS_WRITER_MODEL", "").strip(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.7-flash").strip(),
        gemini_timeout_seconds=float(os.getenv("GEMINI_TIMEOUT_SECONDS", "8.0")),
        llm_timeout_seconds=float(os.getenv("LLM_TIMEOUT_SECONDS", "25.0")),
        erpnext_url=os.getenv("ERPNEXT_URL", "").strip().rstrip("/"),
        erpnext_api_key=os.getenv("ERPNEXT_API_KEY", "").strip(),
        erpnext_api_secret=os.getenv("ERPNEXT_API_SECRET", "").strip(),
        erpnext_write_api_key=os.getenv("ERPNEXT_WRITE_API_KEY", "").strip(),
        erpnext_write_api_secret=os.getenv("ERPNEXT_WRITE_API_SECRET", "").strip(),
        erpnext_company=os.getenv("ERPNEXT_COMPANY", "CNC Leaders").strip(),
        erpnext_customer_group=os.getenv(
            "ERPNEXT_CUSTOMER_GROUP", "Local Customers (عملاء محليين)"
        ).strip(),
        erpnext_territory=os.getenv("ERPNEXT_TERRITORY", "Egypt").strip(),
        erpnext_retail_price_list=os.getenv(
            "ERPNEXT_RETAIL_PRICE_LIST", "سعر البيع القطاعي بالجنية"
        ).strip(),
        erpnext_timeout_seconds=float(os.getenv("ERPNEXT_TIMEOUT_SECONDS", "15.0")),
        erpnext_verify_ssl=(
            os.getenv("ERPNEXT_VERIFY_SSL", "true").strip().lower() != "false"
        ),
        dry_run_erp_writes=(
            os.getenv("DRY_RUN_ERP_WRITES", "true").strip().lower() != "false"
        ),
        app_host=os.getenv("APP_HOST", "127.0.0.1").strip(),
        app_port=int(os.getenv("APP_PORT", "8000")),
        telemetry_db_path=os.getenv(
            "TELEMETRY_DB_PATH", str(DATA_DIR / "telemetry.sqlite3")
        ).strip(),
    )
