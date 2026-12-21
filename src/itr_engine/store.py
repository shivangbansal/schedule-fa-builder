"""Constrained SQLite working store with deterministic canonical export."""

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List

from .canonical import canonical_json_bytes


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS evidence_files (
    evidence_id TEXT PRIMARY KEY,
    content_sha256 TEXT NOT NULL,
    source_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    accessibility TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_records (
    assertion_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL REFERENCES evidence_files(evidence_id),
    locator TEXT NOT NULL,
    fact_type TEXT NOT NULL,
    value_json TEXT NOT NULL,
    parser_id TEXT NOT NULL,
    parser_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS economic_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    event_date TEXT,
    reporting_period TEXT,
    institution TEXT,
    income_asset_type TEXT,
    currency TEXT,
    gross_amount TEXT,
    cost_basis TEXT,
    transfer_expense TEXT,
    tax_withheld TEXT,
    quantity TEXT,
    security_id TEXT,
    lot_id TEXT,
    exchange_rate TEXT,
    exchange_rate_date TEXT,
    holding_period_days INTEGER,
    indian_tax_classification TEXT,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_assertions (
    event_id TEXT NOT NULL REFERENCES economic_events(event_id),
    assertion_id TEXT NOT NULL,
    PRIMARY KEY (event_id, assertion_id)
);

CREATE TABLE IF NOT EXISTS blockers (
    blocker_id TEXT PRIMARY KEY,
    ay TEXT NOT NULL,
    section TEXT NOT NULL,
    severity TEXT NOT NULL,
    requirement TEXT NOT NULL,
    reason TEXT NOT NULL,
    resolution_kind TEXT NOT NULL DEFAULT 'human-review',
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliations (
    reconciliation_id TEXT PRIMARY KEY,
    fact_type TEXT NOT NULL,
    assertion_ids_json TEXT NOT NULL,
    status TEXT NOT NULL,
    resolution TEXT
);

CREATE TABLE IF NOT EXISTS capital_gain_records (
    record_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    acquisition_date TEXT,
    sale_date TEXT,
    sale_quarter TEXT,
    gross_sale TEXT NOT NULL,
    cost_basis TEXT NOT NULL,
    transfer_expense TEXT,
    disallowed_losses TEXT,
    reported_gain TEXT
);

CREATE TABLE IF NOT EXISTS schedule_fa_asset_records (
    record_id TEXT PRIMARY KEY,
    section TEXT NOT NULL,
    country_code TEXT,
    country_name TEXT,
    entity_identity TEXT,
    acquisition_date TEXT,
    initial_value TEXT,
    peak_value TEXT,
    closing_value TEXT,
    gross_income TEXT,
    gross_proceeds TEXT
);

CREATE TABLE IF NOT EXISTS foreign_tax_records (
    record_id TEXT PRIMARY KEY,
    schedule TEXT NOT NULL,
    country_code TEXT,
    country_name TEXT,
    income_head TEXT,
    income TEXT,
    income_stated_nil INTEGER NOT NULL,
    foreign_tax TEXT,
    foreign_tax_stated_nil INTEGER NOT NULL,
    indian_tax TEXT,
    indian_tax_stated_nil INTEGER NOT NULL,
    relief_claimed TEXT,
    relief_claimed_stated_nil INTEGER NOT NULL,
    status TEXT,
    currency TEXT
);
"""

EVENT_COLUMNS = {
    "reporting_period": "TEXT",
    "institution": "TEXT",
    "income_asset_type": "TEXT",
    "cost_basis": "TEXT",
    "transfer_expense": "TEXT",
    "tax_withheld": "TEXT",
    "quantity": "TEXT",
    "security_id": "TEXT",
    "lot_id": "TEXT",
    "exchange_rate": "TEXT",
    "exchange_rate_date": "TEXT",
    "holding_period_days": "INTEGER",
    "indian_tax_classification": "TEXT",
}

BLOCKER_COLUMNS = {
    "resolution_kind": "TEXT NOT NULL DEFAULT 'human-review'",
}

FOREIGN_TAX_COLUMNS = {
    "currency": "TEXT",
}

SCHEDULE_FA_COLUMNS = {
    "account_id": "TEXT",
    "account_status": "TEXT",
    "account_opened_on": "TEXT",
    "nature_of_amount": "TEXT",
    "nature_of_entity": "TEXT",
}


class EngineStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA)
            existing = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(economic_events)"
                ).fetchall()
            }
            for column, column_type in EVENT_COLUMNS.items():
                if column not in existing:
                    connection.execute(
                        "ALTER TABLE economic_events ADD COLUMN %s %s"
                        % (column, column_type)
                    )
            blocker_existing = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(blockers)"
                ).fetchall()
            }
            for column, column_type in BLOCKER_COLUMNS.items():
                if column not in blocker_existing:
                    connection.execute(
                        "ALTER TABLE blockers ADD COLUMN %s %s"
                        % (column, column_type)
                    )
            foreign_tax_existing = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(foreign_tax_records)"
                ).fetchall()
            }
            for column, column_type in FOREIGN_TAX_COLUMNS.items():
                if column not in foreign_tax_existing:
                    connection.execute(
                        "ALTER TABLE foreign_tax_records ADD COLUMN %s %s"
                        % (column, column_type)
                    )
            schedule_fa_existing = {
                row[1]
                for row in connection.execute(
                    "PRAGMA table_info(schedule_fa_asset_records)"
                ).fetchall()
            }
            for column, column_type in SCHEDULE_FA_COLUMNS.items():
                if column not in schedule_fa_existing:
                    connection.execute(
                        "ALTER TABLE schedule_fa_asset_records ADD COLUMN %s %s"
                        % (column, column_type)
                    )

    def upsert_evidence(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO evidence_files (
                    evidence_id, content_sha256, source_type, size_bytes, accessibility
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(evidence_id) DO UPDATE SET
                    content_sha256=excluded.content_sha256,
                    source_type=excluded.source_type,
                    size_bytes=excluded.size_bytes,
                    accessibility=excluded.accessibility
                """,
                (
                    record["evidence_id"],
                    record["content_sha256"],
                    record["source_type"],
                    record["size_bytes"],
                    record["accessibility"],
                ),
            )

    def upsert_event(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO economic_events (
                    event_id, event_type, event_date, reporting_period,
                    institution, income_asset_type, currency, gross_amount,
                    cost_basis, transfer_expense, tax_withheld, quantity,
                    security_id, lot_id, exchange_rate, exchange_rate_date,
                    holding_period_days, indian_tax_classification, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    event_type=excluded.event_type,
                    event_date=excluded.event_date,
                    reporting_period=excluded.reporting_period,
                    institution=excluded.institution,
                    income_asset_type=excluded.income_asset_type,
                    currency=excluded.currency,
                    gross_amount=excluded.gross_amount,
                    cost_basis=excluded.cost_basis,
                    transfer_expense=excluded.transfer_expense,
                    tax_withheld=excluded.tax_withheld,
                    quantity=excluded.quantity,
                    security_id=excluded.security_id,
                    lot_id=excluded.lot_id,
                    exchange_rate=excluded.exchange_rate,
                    exchange_rate_date=excluded.exchange_rate_date,
                    holding_period_days=excluded.holding_period_days,
                    indian_tax_classification=excluded.indian_tax_classification,
                    status=excluded.status
                """,
                (
                    record["event_id"],
                    record["event_type"],
                    record.get("event_date"),
                    record.get("reporting_period"),
                    record.get("institution"),
                    record.get("income_asset_type"),
                    record.get("currency"),
                    record.get("gross_amount"),
                    record.get("cost_basis"),
                    record.get("transfer_expense"),
                    record.get("tax_withheld"),
                    record.get("quantity"),
                    record.get("security_id"),
                    record.get("lot_id"),
                    record.get("exchange_rate"),
                    record.get("exchange_rate_date"),
                    record.get("holding_period_days"),
                    record.get("indian_tax_classification"),
                    record["status"],
                ),
            )

    def upsert_source_record(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO source_records (
                    assertion_id, evidence_id, locator, fact_type, value_json,
                    parser_id, parser_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(assertion_id) DO UPDATE SET
                    evidence_id=excluded.evidence_id,
                    locator=excluded.locator,
                    fact_type=excluded.fact_type,
                    value_json=excluded.value_json,
                    parser_id=excluded.parser_id,
                    parser_version=excluded.parser_version
                """,
                (
                    record["assertion_id"],
                    record["evidence_id"],
                    record["locator"],
                    record["fact_type"],
                    record["value_json"],
                    record["parser_id"],
                    record["parser_version"],
                ),
            )

    def upsert_blocker(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO blockers (
                    blocker_id, ay, section, severity, requirement, reason,
                    resolution_kind, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(blocker_id) DO UPDATE SET
                    ay=excluded.ay,
                    section=excluded.section,
                    severity=excluded.severity,
                    requirement=excluded.requirement,
                    reason=excluded.reason,
                    resolution_kind=excluded.resolution_kind,
                    status=excluded.status
                """,
                (
                    record["blocker_id"],
                    record["ay"],
                    record["section"],
                    record["severity"],
                    record["requirement"],
                    record["reason"],
                    record.get("resolution_kind", "human-review"),
                    record["status"],
                ),
            )

    def upsert_capital_gain_record(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO capital_gain_records (
                    record_id, category, acquisition_date, sale_date, sale_quarter,
                    gross_sale, cost_basis, transfer_expense, disallowed_losses,
                    reported_gain
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    category=excluded.category,
                    acquisition_date=excluded.acquisition_date,
                    sale_date=excluded.sale_date,
                    sale_quarter=excluded.sale_quarter,
                    gross_sale=excluded.gross_sale,
                    cost_basis=excluded.cost_basis,
                    transfer_expense=excluded.transfer_expense,
                    disallowed_losses=excluded.disallowed_losses,
                    reported_gain=excluded.reported_gain
                """,
                (
                    record["record_id"],
                    record["category"],
                    record.get("acquisition_date"),
                    record.get("sale_date"),
                    record.get("sale_quarter"),
                    record["gross_sale"],
                    record["cost_basis"],
                    record.get("transfer_expense"),
                    record.get("disallowed_losses"),
                    record.get("reported_gain"),
                ),
            )

    def upsert_schedule_fa_asset_record(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO schedule_fa_asset_records (
                    record_id, section, country_code, country_name, entity_identity,
                    acquisition_date, initial_value, peak_value, closing_value,
                    gross_income, gross_proceeds, account_id, account_status,
                    account_opened_on, nature_of_amount, nature_of_entity
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    section=excluded.section,
                    country_code=excluded.country_code,
                    country_name=excluded.country_name,
                    entity_identity=excluded.entity_identity,
                    acquisition_date=excluded.acquisition_date,
                    initial_value=excluded.initial_value,
                    peak_value=excluded.peak_value,
                    closing_value=excluded.closing_value,
                    gross_income=excluded.gross_income,
                    gross_proceeds=excluded.gross_proceeds,
                    account_id=excluded.account_id,
                    account_status=excluded.account_status,
                    account_opened_on=excluded.account_opened_on,
                    nature_of_amount=excluded.nature_of_amount,
                    nature_of_entity=excluded.nature_of_entity
                """,
                (
                    record["record_id"],
                    record["section"],
                    record.get("country_code"),
                    record.get("country_name"),
                    record.get("entity_identity"),
                    record.get("acquisition_date"),
                    record.get("initial_value"),
                    record.get("peak_value"),
                    record.get("closing_value"),
                    record.get("gross_income"),
                    record.get("gross_proceeds"),
                    record.get("account_id"),
                    record.get("account_status"),
                    record.get("account_opened_on"),
                    record.get("nature_of_amount"),
                    record.get("nature_of_entity"),
                ),
            )

    def upsert_foreign_tax_record(self, record: Dict[str, Any]) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO foreign_tax_records (
                    record_id, schedule, country_code, country_name, income_head,
                    income, income_stated_nil, foreign_tax, foreign_tax_stated_nil,
                    indian_tax, indian_tax_stated_nil, relief_claimed,
                    relief_claimed_stated_nil, status, currency
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(record_id) DO UPDATE SET
                    schedule=excluded.schedule,
                    country_code=excluded.country_code,
                    country_name=excluded.country_name,
                    income_head=excluded.income_head,
                    income=excluded.income,
                    income_stated_nil=excluded.income_stated_nil,
                    foreign_tax=excluded.foreign_tax,
                    foreign_tax_stated_nil=excluded.foreign_tax_stated_nil,
                    indian_tax=excluded.indian_tax,
                    indian_tax_stated_nil=excluded.indian_tax_stated_nil,
                    relief_claimed=excluded.relief_claimed,
                    relief_claimed_stated_nil=excluded.relief_claimed_stated_nil,
                    status=excluded.status,
                    currency=excluded.currency
                """,
                (
                    record["record_id"],
                    record["schedule"],
                    record.get("country_code"),
                    record.get("country_name"),
                    record.get("income_head"),
                    record.get("income"),
                    bool(record["income_stated_nil"]),
                    record.get("foreign_tax"),
                    bool(record["foreign_tax_stated_nil"]),
                    record.get("indian_tax"),
                    bool(record["indian_tax_stated_nil"]),
                    record.get("relief_claimed"),
                    bool(record["relief_claimed_stated_nil"]),
                    record.get("status"),
                    record.get("currency"),
                ),
            )

    def link_assertion(self, event_id: str, assertion_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO event_assertions (event_id, assertion_id)
                VALUES (?, ?)
                """,
                (event_id, assertion_id),
            )

    def count(self, table: str) -> int:
        if table not in {
            "evidence_files",
            "source_records",
            "economic_events",
            "event_assertions",
            "blockers",
            "reconciliations",
            "capital_gain_records",
            "schedule_fa_asset_records",
            "foreign_tax_records",
        }:
            raise ValueError("Unknown table")
        with self._connect() as connection:
            return int(connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])

    def _rows(self, connection: sqlite3.Connection, table: str, order_by: str) -> List[Dict[str, Any]]:
        rows = connection.execute(
            "SELECT * FROM %s ORDER BY %s" % (table, order_by)
        ).fetchall()
        return [dict(row) for row in rows]

    def canonical_export(self) -> bytes:
        with self._connect() as connection:
            content = {
                "blockers": self._rows(connection, "blockers", "blocker_id"),
                "capital_gain_records": self._rows(
                    connection, "capital_gain_records", "record_id"
                ),
                "economic_events": self._rows(connection, "economic_events", "event_id"),
                "event_assertions": self._rows(
                    connection,
                    "event_assertions",
                    "event_id, assertion_id",
                ),
                "evidence_files": self._rows(connection, "evidence_files", "evidence_id"),
                "foreign_tax_records": self._rows(
                    connection, "foreign_tax_records", "record_id"
                ),
                "reconciliations": self._rows(
                    connection,
                    "reconciliations",
                    "reconciliation_id",
                ),
                "schedule_fa_asset_records": self._rows(
                    connection, "schedule_fa_asset_records", "record_id"
                ),
                "source_records": self._rows(
                    connection,
                    "source_records",
                    "assertion_id",
                ),
            }
        return canonical_json_bytes(content)
