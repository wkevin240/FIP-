import csv
import hashlib
import json
from datetime import date
from decimal import Decimal, InvalidOperation
from io import StringIO

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.treasury.bank_statement_import_repository import BankStatementImportRepository

CSV_HEADERS = (
    "external_id",
    "transaction_date",
    "value_date",
    "amount",
    "description",
    "reference",
)


class BankStatementImportService:
    """Imports strict CSV_V1 bank statements without creating accounting entries."""

    MAX_CONTENT_BYTES = 5 * 1024 * 1024
    MAX_ROWS = 10_000
    MAX_AMOUNT = Decimal("999999999999999999.99")

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = BankStatementImportRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _row_hash(row: dict[str, object]) -> str:
        canonical = {
            "external_id": row["external_id"],
            "transaction_date": row["transaction_date"].isoformat(),
            "value_date": row["value_date"].isoformat() if row["value_date"] else None,
            "amount": format(row["amount"], ".2f"),
            "description": row["description"],
            "reference": row["reference"],
        }
        encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def _parse_rows(cls, content: bytes) -> list[dict[str, object]]:
        if not content:
            raise ValueError("Bank statement file must not be empty")
        if len(content) > cls.MAX_CONTENT_BYTES:
            raise ValueError("Bank statement file exceeds the 5 MiB limit")
        try:
            text_content = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("Bank statement file must be UTF-8 encoded") from exc

        reader = csv.reader(StringIO(text_content, newline=""), strict=True)
        try:
            headers = next(reader)
        except StopIteration as exc:
            raise ValueError("Bank statement CSV is missing its header") from exc
        except csv.Error as exc:
            raise ValueError("Bank statement CSV is malformed") from exc
        if tuple(headers) != CSV_HEADERS:
            raise ValueError(
                "CSV header must be exactly external_id,transaction_date,value_date,amount,description,reference"
            )

        rows: list[dict[str, object]] = []
        seen_external_ids: set[str] = set()
        try:
            for line_number, fields in enumerate(reader, start=2):
                if len(rows) >= cls.MAX_ROWS:
                    raise ValueError("Bank statement exceeds the 10000 row limit")
                if len(fields) != len(CSV_HEADERS):
                    raise ValueError(f"CSV line {line_number} has an invalid column count")

                external_id = fields[0].strip()
                transaction_date_text = fields[1].strip()
                value_date_text = fields[2].strip()
                amount_text = fields[3].strip()
                description = fields[4].strip()
                reference = fields[5].strip() or None

                if not external_id or not description:
                    raise ValueError(
                        f"CSV line {line_number} requires external_id and description"
                    )
                if external_id in seen_external_ids:
                    raise ValueError(f"CSV contains duplicate external_id {external_id}")
                if len(external_id) > 100 or len(description) > 500:
                    raise ValueError(f"CSV line {line_number} exceeds field length limits")
                if reference is not None and len(reference) > 100:
                    raise ValueError(f"CSV line {line_number} reference exceeds 100 characters")
                if any(ord(char) < 32 and char not in "\t" for char in external_id + description + (reference or "")):
                    raise ValueError(f"CSV line {line_number} contains control characters")

                try:
                    transaction_date = date.fromisoformat(transaction_date_text)
                    value_date = date.fromisoformat(value_date_text) if value_date_text else None
                    amount = Decimal(amount_text)
                    if not amount.is_finite():
                        raise ValueError("amount must be finite")
                    normalized_amount = amount.quantize(Decimal("0.01"))
                except (ArithmeticError, InvalidOperation, ValueError) as exc:
                    raise ValueError(
                        f"CSV line {line_number} contains an invalid date or amount"
                    ) from exc

                if amount == 0:
                    raise ValueError(f"CSV line {line_number} amount must be non-zero")
                if normalized_amount != amount or abs(normalized_amount) > cls.MAX_AMOUNT:
                    raise ValueError(
                        f"CSV line {line_number} amount must fit NUMERIC(20,2) without rounding"
                    )

                row: dict[str, object] = {
                    "external_id": external_id,
                    "transaction_date": transaction_date,
                    "value_date": value_date,
                    "amount": normalized_amount,
                    "description": description,
                    "reference": reference,
                }
                row["row_hash"] = cls._row_hash(row)
                rows.append(row)
                seen_external_ids.add(external_id)
        except csv.Error as exc:
            raise ValueError("Bank statement CSV is malformed") from exc

        if not rows:
            raise ValueError("Bank statement CSV must contain at least one transaction")
        return rows

    @staticmethod
    def _ensure_same_request(
        existing: BankStatementImport,
        bank_account_id: str,
        content_hash: str,
    ) -> None:
        if (
            existing.treasury_bank_account_id != bank_account_id
            or existing.content_hash != content_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency key was already used for a different bank statement import",
            )

    async def _serialize_import(
        self,
        organization_id: str,
        statement_import: BankStatementImport,
    ) -> dict:
        lines = await self.repository.list_lines(organization_id, statement_import.id)
        return {
            "id": statement_import.id,
            "organization_id": statement_import.organization_id,
            "treasury_bank_account_id": statement_import.treasury_bank_account_id,
            "imported_by_user_id": statement_import.imported_by_user_id,
            "idempotency_key": statement_import.idempotency_key,
            "content_hash": statement_import.content_hash,
            "source_filename": statement_import.source_filename,
            "source_available": statement_import.source_content is not None,
            "source_size_bytes": (
                len(statement_import.source_content)
                if statement_import.source_content is not None
                else None
            ),
            "format_version": statement_import.format_version,
            "row_count": statement_import.row_count,
            "imported_count": statement_import.imported_count,
            "duplicate_count": statement_import.duplicate_count,
            "status": statement_import.status,
            "created_at": statement_import.created_at,
            "updated_at": statement_import.updated_at,
            "lines": lines,
        }

    async def import_csv(
        self,
        organization_id: str,
        actor_id: str,
        bank_account_id: str,
        idempotency_key: str,
        source_filename: str,
        content: bytes,
    ) -> dict:
        idempotency_key = idempotency_key.strip()
        filename = source_filename.replace("\\", "/").split("/")[-1].strip()
        if not idempotency_key or len(idempotency_key) > 255:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid Idempotency-Key")
        if not filename or len(filename) > 255:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source filename")
        if any(ord(char) < 32 for char in filename):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source filename")

        content_hash = hashlib.sha256(content).hexdigest()
        existing = await self.repository.get_import_by_key(organization_id, idempotency_key)
        if existing is not None:
            self._ensure_same_request(existing, bank_account_id, content_hash)
            return await self._serialize_import(organization_id, existing)

        try:
            rows = self._parse_rows(content)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

        try:
            lock_resources = {
                f"import-key:{organization_id}:{idempotency_key}",
                *{
                    f"bank-external:{organization_id}:{bank_account_id}:{row['external_id']}"
                    for row in rows
                },
            }
            await self.repository.lock_resources(lock_resources)

            existing = await self.repository.get_import_by_key(organization_id, idempotency_key)
            if existing is not None:
                self._ensure_same_request(existing, bank_account_id, content_hash)
                return await self._serialize_import(organization_id, existing)

            bank_account = await self.repository.get_bank_account(
                organization_id,
                bank_account_id,
                for_update=True,
            )
            if bank_account is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Treasury bank account not found")
            if not bank_account.is_active:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Treasury bank account is inactive")

            existing_transactions = await self.repository.get_transactions_by_external_ids(
                organization_id,
                bank_account_id,
                {str(row["external_id"]) for row in rows},
            )
            for row in rows:
                previous = existing_transactions.get(str(row["external_id"]))
                if previous is not None and previous.row_hash != row["row_hash"]:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"External bank transaction ID {row['external_id']} already exists with different source content",
                    )

            duplicate_count = sum(
                str(row["external_id"]) in existing_transactions for row in rows
            )
            statement_import = BankStatementImport(
                organization_id=organization_id,
                treasury_bank_account_id=bank_account_id,
                imported_by_user_id=actor_id,
                idempotency_key=idempotency_key,
                content_hash=content_hash,
                source_filename=filename,
                source_content=content,
                format_version="CSV_V1",
                row_count=len(rows),
                imported_count=len(rows) - duplicate_count,
                duplicate_count=duplicate_count,
                status="COMPLETED",
            )
            self.repository.add_import(statement_import)
            await self.session.flush()

            pending_lines: list[tuple[dict[str, object], BankTransaction, str]] = []
            for row in rows:
                external_id = str(row["external_id"])
                transaction = existing_transactions.get(external_id)
                if transaction is None:
                    transaction = BankTransaction(
                        organization_id=organization_id,
                        treasury_bank_account_id=bank_account_id,
                        source_import_id=statement_import.id,
                        transaction_date=row["transaction_date"],
                        value_date=row["value_date"],
                        amount=row["amount"],
                        description=row["description"],
                        reference=row["reference"],
                        external_id=external_id,
                        row_hash=str(row["row_hash"]),
                    )
                    self.repository.add_transaction(transaction)
                    existing_transactions[external_id] = transaction
                    line_status = "IMPORTED"
                else:
                    line_status = "DUPLICATE"
                pending_lines.append((row, transaction, line_status))

            await self.session.flush()
            lines = [
                BankStatementImportLine(
                    organization_id=organization_id,
                    statement_import_id=statement_import.id,
                    line_number=index + 2,
                    external_id=str(row["external_id"]),
                    bank_transaction_id=transaction.id,
                    row_hash=str(row["row_hash"]),
                    status=line_status,
                )
                for index, (row, transaction, line_status) in enumerate(pending_lines)
            ]
            self.repository.add_lines(lines)
            await self.session.flush()

            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="BANK_STATEMENT_IMPORTED",
                    request_id=idempotency_key,
                ),
                entity_type="bank_statement_import",
                entity_id=statement_import.id,
                payload={
                    "treasury_bank_account_id": bank_account_id,
                    "content_hash": content_hash,
                    "source_filename": filename,
                    "format_version": "CSV_V1",
                    "row_count": len(rows),
                    "imported_count": len(rows) - duplicate_count,
                    "duplicate_count": duplicate_count,
                },
            )
            await self.session.commit()
        except HTTPException:
            await self.session.rollback()
            raise
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.repository.get_import_by_key(organization_id, idempotency_key)
            if existing is not None:
                self._ensure_same_request(existing, bank_account_id, content_hash)
                return await self._serialize_import(organization_id, existing)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Bank statement import conflicts with current treasury data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        persisted = await self.repository.get_import(organization_id, statement_import.id)
        if persisted is None:
            raise RuntimeError("Committed bank statement import could not be reloaded")
        return await self._serialize_import(organization_id, persisted)

    async def get_import(self, organization_id: str, import_id: str) -> dict:
        statement_import = await self.repository.get_import(organization_id, import_id)
        if statement_import is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank statement import not found")
        return await self._serialize_import(organization_id, statement_import)

    async def get_source(
        self,
        organization_id: str,
        actor_id: str,
        import_id: str,
    ) -> tuple[str, bytes, str]:
        statement_import = await self.repository.get_import(organization_id, import_id)
        if statement_import is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank statement import not found",
            )
        if statement_import.source_content is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Original source file is not available for this import",
            )

        content = bytes(statement_import.source_content)
        actual_hash = hashlib.sha256(content).hexdigest()
        if actual_hash != statement_import.content_hash:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Stored bank statement source failed integrity verification",
            )

        try:
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="BANK_STATEMENT_SOURCE_ACCESSED",
                ),
                entity_type="bank_statement_import",
                entity_id=statement_import.id,
                payload={
                    "content_hash": actual_hash,
                    "source_filename": statement_import.source_filename,
                    "source_size_bytes": len(content),
                },
            )
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        return statement_import.source_filename, content, actual_hash

    async def list_transactions(
        self,
        organization_id: str,
        bank_account_id: str,
        *,
        skip: int,
        limit: int,
    ) -> list[BankTransaction]:
        bank_account = await self.repository.get_bank_account(organization_id, bank_account_id)
        if bank_account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Treasury bank account not found")
        return await self.repository.list_transactions(
            organization_id,
            bank_account_id,
            skip=skip,
            limit=limit,
        )
