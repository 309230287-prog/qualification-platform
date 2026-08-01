from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class CatalogSummary:
    available: bool
    state: str
    document_count: int
    merged_count: int
    stamped_count: int
    product_count: int
    last_indexed_at: str | None
    stamp_names: list[str]


@dataclass(frozen=True)
class CatalogDocumentRecord:
    document_id: int
    source_type: str
    stamp_name: str | None
    batch_name: str
    file_name: str
    display_name: str
    normalized_name: str
    product_code: str | None
    file_path: str
    indexed_at: str


class CatalogRepository:
    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)

    def ensure_schema(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database_path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS catalog_documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL,
                    stamp_name TEXT,
                    batch_name TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    normalized_name TEXT NOT NULL,
                    product_code TEXT,
                    file_path TEXT NOT NULL,
                    indexed_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_catalog_documents_name "
                "ON catalog_documents(normalized_name)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_catalog_documents_type "
                "ON catalog_documents(source_type)"
            )

    def replace_documents(self, documents: list[dict[str, str | None]]) -> str:
        indexed_at = datetime.now().isoformat(timespec="seconds")
        self.ensure_schema()
        with sqlite3.connect(self.database_path) as connection:
            connection.execute("DELETE FROM catalog_documents")
            connection.executemany(
                """
                INSERT INTO catalog_documents (
                    source_type,
                    stamp_name,
                    batch_name,
                    file_name,
                    display_name,
                    normalized_name,
                    product_code,
                    file_path,
                    indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        document["source_type"],
                        document["stamp_name"],
                        document["batch_name"],
                        document["file_name"],
                        document["display_name"],
                        document["normalized_name"],
                        document["product_code"],
                        document["file_path"],
                        indexed_at,
                    )
                    for document in documents
                ],
            )
        return indexed_at

    def summary(self) -> CatalogSummary:
        if not self.database_path.is_file():
            return CatalogSummary(
                available=False,
                state="empty",
                document_count=0,
                merged_count=0,
                stamped_count=0,
                product_count=0,
                last_indexed_at=None,
                stamp_names=[],
            )

        with sqlite3.connect(self.database_path) as connection:
            cursor = connection.execute(
                """
                SELECT
                    COUNT(*) AS document_count,
                    SUM(CASE WHEN source_type='merged' THEN 1 ELSE 0 END) AS merged_count,
                    SUM(CASE WHEN source_type='stamped' THEN 1 ELSE 0 END) AS stamped_count,
                    COUNT(DISTINCT normalized_name) AS product_count,
                    MAX(indexed_at) AS last_indexed_at
                FROM catalog_documents
                """
            )
            row = cursor.fetchone()

        document_count = int(row[0] or 0)
        merged_count = int(row[1] or 0)
        stamped_count = int(row[2] or 0)
        product_count = int(row[3] or 0)
        last_indexed_at = row[4]
        return CatalogSummary(
            available=document_count > 0,
            state="ready" if document_count > 0 else "empty",
            document_count=document_count,
            merged_count=merged_count,
            stamped_count=stamped_count,
            product_count=product_count,
            last_indexed_at=last_indexed_at,
            stamp_names=self.list_stamp_names(),
        )

    def list_stamp_names(self) -> list[str]:
        if not self.database_path.is_file():
            return []
        with sqlite3.connect(self.database_path) as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT stamp_name
                FROM catalog_documents
                WHERE source_type='stamped' AND stamp_name IS NOT NULL AND stamp_name <> ''
                ORDER BY stamp_name
                """
            ).fetchall()
        return [str(row[0]) for row in rows]

    def get_documents_by_ids(self, document_ids: list[int]) -> list[CatalogDocumentRecord]:
        unique_ids = list(dict.fromkeys(document_ids))
        if not unique_ids or not self.database_path.is_file():
            return []

        placeholders = ", ".join("?" for _ in unique_ids)
        sql = (
            "SELECT id, source_type, stamp_name, batch_name, file_name, display_name, "
            "normalized_name, product_code, file_path, indexed_at "
            f"FROM catalog_documents WHERE id IN ({placeholders})"
        )
        with sqlite3.connect(self.database_path) as connection:
            rows = connection.execute(sql, unique_ids).fetchall()

        records = {
            int(row[0]): CatalogDocumentRecord(
                document_id=int(row[0]),
                source_type=str(row[1]),
                stamp_name=row[2],
                batch_name=str(row[3]),
                file_name=str(row[4]),
                display_name=str(row[5]),
                normalized_name=str(row[6]),
                product_code=row[7],
                file_path=str(row[8]),
                indexed_at=str(row[9]),
            )
            for row in rows
        }
        return [records[document_id] for document_id in unique_ids if document_id in records]

    def find_document_by_source_and_path(
        self, *, source_type: str, file_path: str
    ) -> CatalogDocumentRecord | None:
        if not file_path or not self.database_path.is_file():
            return None

        target = str(Path(file_path).resolve(strict=False))
        sql = (
            "SELECT id, source_type, stamp_name, batch_name, file_name, display_name, "
            "normalized_name, product_code, file_path, indexed_at "
            "FROM catalog_documents WHERE source_type = ? AND file_path = ? "
            "ORDER BY id DESC LIMIT 1"
        )
        with sqlite3.connect(self.database_path) as connection:
            row = connection.execute(sql, (source_type, target)).fetchone()

        if row is None:
            return None
        return CatalogDocumentRecord(
            document_id=int(row[0]),
            source_type=str(row[1]),
            stamp_name=row[2],
            batch_name=str(row[3]),
            file_name=str(row[4]),
            display_name=str(row[5]),
            normalized_name=str(row[6]),
            product_code=row[7],
            file_path=str(row[8]),
            indexed_at=str(row[9]),
        )

    def list_documents(
        self, source_type: str, stamp_name: str | None = None
    ) -> list[CatalogDocumentRecord]:
        if not self.database_path.is_file():
            return []

        sql = (
            "SELECT id, source_type, stamp_name, batch_name, file_name, display_name, "
            "normalized_name, product_code, file_path, indexed_at "
            "FROM catalog_documents WHERE source_type = ?"
        )
        params: list[str] = [source_type]
        if source_type == "stamped" and stamp_name:
            sql += " AND stamp_name = ?"
            params.append(stamp_name)
        sql += " ORDER BY display_name, batch_name, file_name"

        with sqlite3.connect(self.database_path) as connection:
            rows = connection.execute(sql, params).fetchall()

        return [
            CatalogDocumentRecord(
                document_id=int(row[0]),
                source_type=str(row[1]),
                stamp_name=row[2],
                batch_name=str(row[3]),
                file_name=str(row[4]),
                display_name=str(row[5]),
                normalized_name=str(row[6]),
                product_code=row[7],
                file_path=str(row[8]),
                indexed_at=str(row[9]),
            )
            for row in rows
        ]
