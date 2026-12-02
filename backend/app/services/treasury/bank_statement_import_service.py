import csv
import hashlib
import json
from datetime import date, datetime, timezone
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
from app.schemas.treasury.bank_statement_import import BankStatementSourceIntegrityStatus
from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates

CSV_V1_HEADERS = (
    "external_id",
    "transaction_date",
    "value_date",
    "amount",
    "description",
    "reference",
)

CSV_V2_HEADERS = (
    "record_type",
    "external_id",
    "transaction_date",
    "value_date",
    "amount",
    "running_balance",
    "description",
    "reference",
)


class BankStatementImportService:
    """Imports immutable bank statements and verifies CSV_V2 balance continuity."""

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
        # Preserve the historical CSV_V1 hash contract. CSV_V2 hashes the
        # bank-provided running balance so changed evidence is not a duplicate.
        if row.get("running_balance") is not None:
            canonical["running_balance"] = format(row["running_balance"], ".2f")
        encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @classmethod
    def _parse_money(
        cls,
        raw_value: str,
        line_number: int,
        field_name: str,
        *,
        allow_zero: bool,
    ) -> Decimal:
        try:
            amount = Decimal(raw_value.strip())
            if not amount.is_finite():
                raise ValueError("amount must be finite")
            normalized = amount.quantize(Decimal("0.01"))
        except (ArithmeticError, InvalidOperation, ValueError) as exc:
            message = (
                f"CSV line {line_number} contains an invalid date or amount"
                if field_name == "amount"
                else f"CSV line {line_number} contains an invalid {field_name}"
            )
            raise ValueError(message) from exc

        if normalized != amount or abs(normalized) > cls.MAX_AMOUNT:
            raise ValueError(
                f"CSV line {line_number} {field_name} must fit NUMERIC(20,2) without rounding"
            )
        if not allow_zero and normalized == 0:
            raise ValueError(f"CSV line {line_number} {field_name} must be non-zero")
        return normalized

    @classmethod
    def _parse_transaction_fields(
        cls,
        fields: list[str],
        line_number: int,
        *,
        offset: int,
        has_running_balance: bool,
    ) -> dict[str, object]:
        external_id = fields[offset].strip()
        transaction_date_text = fields[offset + 1].strip()
        value_date_text = fields[offset + 2].strip()
        amount_text = fields[offset + 3].strip()
        if has_running_balance:
            running_balance_text = fields[offset + 4].strip()
            description = fields[offset + 5].strip()
            reference = fields[offset + 6].strip() or None
        else:
            description = fields[offset + 4].strip()
            reference = fields[offset + 5].strip() or None

        if not external_id or not description:
            raise ValueError(f"CSV line {line_number} requires external_id and description")
        if len(external_id) > 100 or len(description) > 500:
            raise ValueError(f"CSV line {line_number} exceeds field length limits")
        if reference is not None and len(reference) > 100:
            raise ValueError(f"CSV line {line_number} reference exceeds 100 characters")
        if any(
            ord(char) < 32 and char not in "\t"
            for char in external_id + description + (reference or "")
        ):
            raise ValueError(f"CSV line {line_number} contains control characters")

        try:
            transaction_date = date.fromisoformat(transaction_date_text)
            value_date = date.fromisoformat(value_date_text) if value_date_text else None
        except ValueError as exc:
            raise ValueError(f"CSV line {line_number} contains an invalid date or amount") from exc

        amount = cls._parse_money(amount_text, line_number, "amount", allow_zero=False)
        row: dict[str, object] = {
            "external_id": external_id,
            "transaction_date": transaction_date,
            "value_date": value_date,
            "amount": amount,
            "description": description,
            "reference": reference,
            "line_number": line_number,
        }
        if has_running_balance:
            row["running_balance"] = cls._parse_money(
                running_balance_text,
                line_number,
                "running_balance",
                allow_zero=True,
            )
        row["row_hash"] = cls._row_hash(row)
        return row

    @classmethod
    def _parse_statement(
        cls,
        content: bytes,
    ) -> tuple[list[dict[str, object]], str, Decimal | None, Decimal | None]:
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

        if tuple(headers) == CSV_V1_HEADERS:
            rows: list[dict[str, object]] = []
            seen_external_ids: set[str] = set()
            try:
                for fields in reader:
                    line_number = reader.line_num
                    if len(rows) >= cls.MAX_ROWS:
                        raise ValueError("Bank statement exceeds the 10000 row limit")
                    if len(fields) != len(CSV_V1_HEADERS):
                        raise ValueError(f"CSV line {line_number} has an invalid column count")
                    row = cls._parse_transaction_fields(
                        fields, line_number, offset=0, has_running_balance=False
                    )
                    external_id = str(row["external_id"])
                    if external_id in seen_external_ids:
                        raise ValueError(f"CSV contains duplicate external_id {external_id}")
                    rows.append(row)
                    seen_external_ids.add(external_id)
            except csv.Error as exc:
                raise ValueError("Bank statement CSV is malformed") from exc

            if not rows:
                raise ValueError("Bank statement CSV must contain at least one transaction")
            return rows, "CSV_V1", None, None

        if tuple(headers) != CSV_V2_HEADERS:
            raise ValueError("CSV header must be exactly the CSV_V1 or CSV_V2 contract")

        rows = []
        seen_external_ids = set()
        opening_balance: Decimal | None = None
        closing_balance: Decimal | None = None
        expected_balance: Decimal | None = None
        try:
            for fields in reader:
                line_number = reader.line_num
                if len(fields) != len(CSV_V2_HEADERS):
                    raise ValueError(f"CSV line {line_number} has an invalid column count")
                record_type = fields[0].strip()

                if record_type == "OPENING_BALANCE":
                    if opening_balance is not None or rows or closing_balance is not None:
                        raise ValueError("CSV_V2 must contain one opening balance as its first record")
                    if any(value.strip() for index, value in enumerate(fields) if index not in {0, 4}):
                        raise ValueError(f"CSV line {line_number} has unexpected opening-balance fields")
                    opening_balance = cls._parse_money(
                        fields[4], line_number, "opening_balance", allow_zero=True
                    )
                    expected_balance = opening_balance
                    continue

                if record_type == "TRANSACTION":
                    if opening_balance is None or closing_balance is not None:
                        raise ValueError("CSV_V2 transactions must appear between opening and closing balances")
                    if len(rows) >= cls.MAX_ROWS:
                        raise ValueError("Bank statement exceeds the 10000 row limit")
                    row = cls._parse_transaction_fields(
                        fields, line_number, offset=1, has_running_balance=True
                    )
                    external_id = str(row["external_id"])
                    if external_id in seen_external_ids:
                        raise ValueError(f"CSV contains duplicate external_id {external_id}")
                    expected_balance = expected_balance + row["amount"]
                    if row["running_balance"] != expected_balance:
                        raise ValueError(
                            f"CSV line {line_number} running_balance does not equal the prior balance plus amount"
                        )
                    rows.append(row)
                    seen_external_ids.add(external_id)
                    continue

                if record_type == "CLOSING_BALANCE":
                    if opening_balance is None or closing_balance is not None:
                        raise ValueError("CSV_V2 must contain one closing balance after its transactions")
                    if any(value.strip() for index, value in enumerate(fields) if index not in {0, 4}):
                        raise ValueError(f"CSV line {line_number} has unexpected closing-balance fields")
                    closing_balance = cls._parse_money(
                        fields[4], line_number, "closing_balance", allow_zero=True
                    )
                    if closing_balance != expected_balance:
                        raise ValueError(
                            f"CSV line {line_number} closing_balance does not match the final running balance"
                        )
                    continue

                raise ValueError(f"CSV line {line_number} has an unsupported record_type")
        except csv.Error as exc:
            raise ValueError("Bank statement CSV is malformed") from exc

        if opening_balance is None:
            raise ValueError("CSV_V2 is missing its opening-balance record")
        if closing_balance is None:
            raise ValueError("CSV_V2 is missing its closing-balance record")
        if not rows:
            raise ValueError("CSV_V2 must contain at least one transaction")
        return rows, "CSV_V2", opening_balance, closing_balance

    @classmethod
    def _parse_rows(cls, content: bytes) -> list[dict[str, object]]:
        """Backward-compatible row-only parser used by existing parser callers."""
        rows, _, _, _ = cls._parse_statement(content)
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
            "source_available": statement_import.source_size_bytes is not None,
            "source_size_bytes": statement_import.source_size_bytes,
            "format_version": statement_import.format_version,
            "opening_balance": statement_import.opening_balance,
            "closing_balance": statement_import.closing_balance,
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
            rows, format_version, opening_balance, closing_balance = self._parse_statement(content)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

        try:
            # Acquire fiscal-period locks before advisory import-resource locks
            # and the bank-account row, matching the period-close lock order.
            await lock_open_fiscal_periods_for_dates(
                self.session,
                organization_id,
                [row["transaction_date"] for row in rows],
            )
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
                source_size_bytes=len(content),
                format_version=format_version,
                opening_balance=opening_balance,
                closing_balance=closing_balance,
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
                        running_balance=row.get("running_balance"),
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
                    line_number=int(row["line_number"]),
                    external_id=str(row["external_id"]),
                    bank_transaction_id=transaction.id,
                    row_hash=str(row["row_hash"]),
                    status=line_status,
                )
                for row, transaction, line_status in pending_lines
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
                    "format_version": format_version,
                    "opening_balance": str(opening_balance) if opening_balance is not None else None,
                    "closing_balance": str(closing_balance) if closing_balance is not None else None,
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

    @staticmethod
    def _inspect_source_integrity(
        statement_import: BankStatementImport,
    ) -> tuple[bytes | None, str | None, int | None, BankStatementSourceIntegrityStatus]:
        if statement_import.source_content is None:
            return (
                None,
                None,
                None,
                BankStatementSourceIntegrityStatus.SOURCE_UNAVAILABLE,
            )

        content = bytes(statement_import.source_content)
        actual_hash = hashlib.sha256(content).hexdigest()
        actual_size = len(content)
        if (
            actual_hash != statement_import.content_hash
            or actual_size != statement_import.source_size_bytes
        ):
            integrity_status = BankStatementSourceIntegrityStatus.INTEGRITY_MISMATCH
        else:
            integrity_status = BankStatementSourceIntegrityStatus.VERIFIED
        return content, actual_hash, actual_size, integrity_status

    async def verify_source_integrity(
        self,
        organization_id: str,
        actor_id: str,
        import_id: str,
    ) -> dict:
        statement_import = await self.repository.get_import_with_source(
            organization_id,
            import_id,
        )
        if statement_import is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank statement import not found",
            )

        content, actual_hash, actual_size, integrity_status = (
            self._inspect_source_integrity(statement_import)
        )
        checked_at = datetime.now(timezone.utc)
        result = {
            "import_id": statement_import.id,
            "organization_id": organization_id,
            "source_filename": statement_import.source_filename,
            "status": integrity_status,
            "source_available": content is not None,
            "expected_content_hash": statement_import.content_hash,
            "actual_content_hash": actual_hash,
            "expected_source_size_bytes": statement_import.source_size_bytes,
            "actual_source_size_bytes": actual_size,
            "checked_at": checked_at,
        }

        try:
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED",
                ),
                entity_type="bank_statement_import",
                entity_id=statement_import.id,
                payload={
                    "status": integrity_status.value,
                    "expected_content_hash": statement_import.content_hash,
                    "actual_content_hash": actual_hash,
                    "expected_source_size_bytes": statement_import.source_size_bytes,
                    "actual_source_size_bytes": actual_size,
                },
            )
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise

        return result

    async def get_source(
        self,
        organization_id: str,
        actor_id: str,
        import_id: str,
    ) -> tuple[str, bytes, str]:
        statement_import = await self.repository.get_import_with_source(organization_id, import_id)
        if statement_import is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank statement import not found",
            )
        content, actual_hash, _, integrity_status = self._inspect_source_integrity(
            statement_import
        )
        if integrity_status is BankStatementSourceIntegrityStatus.SOURCE_UNAVAILABLE:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Original source file is not available for this import",
            )
        if integrity_status is not BankStatementSourceIntegrityStatus.VERIFIED:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Stored bank statement source failed integrity verification",
            )

        filename = statement_import.source_filename
        assert content is not None
        assert actual_hash is not None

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

        return filename, content, actual_hash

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
