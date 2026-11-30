"""Portable business-data backup and restore helpers for AVTOPARK."""
from __future__ import annotations

import json
import zipfile
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import delete, UniqueConstraint
from sqlalchemy.orm import Session

from .models import (
    Organization, Vehicle, VehicleType, VehicleMakeModel, VehicleStatus, Driver, DriverCard, Tachograph, SkziBlock,
    Document, WarningRule, Notification, AuditLog,
)

FORMAT = "avtopark-data"
FORMAT_VERSION = 1
MODELS = [
    Organization, VehicleType, VehicleMakeModel, VehicleStatus, Vehicle, Driver, DriverCard, Tachograph, SkziBlock,
    WarningRule, Document,
]
TABLES = [m.__tablename__ for m in MODELS]
DATE_FIELDS = {
    "vehicles": set(),
    "drivers": {"license_expires_at"},
    "driver_cards": {"issued_at", "expires_at"},
    "tachographs": {"calibration_due"},
    "skzi_blocks": {"installed_at", "expires_at", "failure_date", "resolved_at"},
    "documents": {"expires_at", "created_at"},
}


def _json_value(value: Any):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def create_archive(db: Session, storage_dir: str | Path) -> bytes:
    storage = Path(storage_dir)
    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": datetime.utcnow().isoformat() + "Z",
        "tables": {},
        "files": [],
        "excluded": ["users", "roles", "login_security", "JWT secrets", "password hashes", "audit_logs", "notifications"],
    }
    files: dict[str, bytes] = {}
    for model in MODELS:
        records = db.query(model).all()
        rows = []
        for obj in records:
            row = {column.name: _json_value(getattr(obj, column.name)) for column in model.__table__.columns}
            # User references are intentionally not portable between installations.
            if model is Driver:
                row["created_by_user_id"] = None
            elif model is WarningRule:
                row["responsible_user_id"] = None
            elif model is Document:
                row["uploaded_by"] = None
                path = storage / obj.stored_name
                if not path.is_file():
                    raise ValueError(f"Файл документа отсутствует в хранилище: {obj.stored_name}")
                archive_path = f"files/{obj.stored_name}"
                files[archive_path] = path.read_bytes()
                manifest["files"].append(archive_path)
            rows.append(row)
        manifest["tables"][model.__tablename__] = rows

    import io
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, payload in files.items():
            archive.writestr(name, payload)
    return output.getvalue()


def inspect_archive(payload: bytes) -> dict:
    import io
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = archive.namelist()
            if "manifest.json" not in names or len(names) > 10000 or len(names) != len(set(names)):
                raise ValueError("Архив не содержит корректный manifest.json или содержит повторяющиеся файлы")
            if any(PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or "\\\\" in name for name in names):
                raise ValueError("В архиве обнаружен недопустимый путь")
            if sum(item.file_size for item in archive.infolist()) > 512 * 1024 * 1024:
                raise ValueError("Распакованный размер архива превышает 512 МБ")
            manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("format") != FORMAT or manifest.get("format_version") != FORMAT_VERSION:
                raise ValueError("Неподдерживаемый формат или версия архива AVTOPARK")
            tables = manifest.get("tables")
            allowed_tables = set(TABLES)
            legacy_optional = {"vehicle_types", "vehicle_makes", "vehicle_statuses"}
            if not isinstance(tables, dict) or not (allowed_tables - legacy_optional).issubset(tables) or set(tables) - allowed_tables:
                raise ValueError("Архив содержит неполный или неизвестный набор таблиц")
            # Backward compatibility: older archives may not contain the editable vehicle directories.
            tables.setdefault("vehicle_types", [])
            tables.setdefault("vehicle_makes", [])
            tables.setdefault("vehicle_statuses", [])
            models = {model.__tablename__: model for model in MODELS}
            for table, rows in tables.items():
                allowed_columns = {column.name for column in models[table].__table__.columns}
                if not isinstance(rows, list) or len(rows) > 1_000_000 or any(not isinstance(row, dict) for row in rows):
                    raise ValueError(f"Некорректные данные таблицы {table}")
                for row in rows:
                    if set(row) - allowed_columns:
                        raise ValueError(f"В таблице {table} обнаружены неизвестные поля")
            listed_files = manifest.get("files", [])
            if not isinstance(listed_files, list) or len(listed_files) != len(set(listed_files)):
                raise ValueError("Некорректный список файлов в архиве")
            expected_files = {"files/" + Path(str(row.get("stored_name", ""))).name
                              for row in tables["documents"]}
            if set(listed_files) != expected_files:
                raise ValueError("Список файлов архива не совпадает с прикреплёнными документами")
            for name in listed_files:
                if name not in names or not name.startswith("files/") or Path(name).name != name[6:]:
                    raise ValueError("В архиве отсутствует файл документа или имя файла некорректно")
            if set(names) != {"manifest.json", *listed_files}:
                raise ValueError("Архив содержит посторонние файлы")
            return {
                "manifest": manifest,
                "counts": {table: len(rows) for table, rows in tables.items()},
                "file_count": len(manifest.get("files", [])),
            }
    except (zipfile.BadZipFile, json.JSONDecodeError, KeyError) as exc:
        raise ValueError("Не удалось прочитать архив AVTOPARK") from exc


def _parse_value(table: str, column: str, value):
    if value is None:
        return None
    if column in DATE_FIELDS.get(table, set()):
        if column == "created_at":
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
        return date.fromisoformat(value)
    return value


def restore_archive(db: Session, payload: bytes, storage_dir: str | Path, user_id: int, mode: str) -> dict:
    import io
    info = inspect_archive(payload)
    if mode not in {"append", "replace"}:
        raise ValueError("Неизвестный режим импорта")
    manifest = info["manifest"]
    storage = Path(storage_dir)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        # Keep a complete rollback copy before any destructive operation.
        if mode == "replace":
            backup = create_archive(db, storage)
            backup_dir = storage / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S_%f")
            (backup_dir / f"before_import_{stamp}.zip").write_bytes(backup)

        models = {model.__tablename__: model for model in MODELS}
        id_maps: dict[str, dict[int, int]] = {table: {} for table in TABLES}
        counts = {}
        if mode == "replace":
            for model in (Document, SkziBlock, DriverCard, WarningRule, Tachograph, Driver, Vehicle, VehicleStatus, VehicleMakeModel, VehicleType, Organization):
                db.execute(delete(model))
            db.execute(delete(Notification))
            db.execute(delete(AuditLog))
            db.flush()

        fk_map = {
            "vehicles": {"organization_id": "organizations"},
            "drivers": {"organization_id": "organizations"},
            "driver_cards": {"driver_id": "drivers"},
            "tachographs": {"vehicle_id": "vehicles"},
            "skzi_blocks": {"tachograph_id": "tachographs"},
        }
        for table in TABLES:
            model = models[table]
            inserted = 0
            for source in manifest["tables"][table]:
                row = dict(source)
                old_id = row.pop("id", None)
                for field, parent_table in fk_map.get(table, {}).items():
                    old_fk = row.get(field)
                    if old_fk is not None:
                        mapped = id_maps[parent_table].get(int(old_fk))
                        if mapped is None:
                            raise ValueError(f"Невозможно восстановить связь {table}.{field}: запись не найдена")
                        row[field] = mapped
                if table == "drivers" and row.get("organization_id") is None:
                    row["created_by_user_id"] = user_id
                if table == "warning_rules":
                    row["responsible_user_id"] = None
                if table == "documents":
                    row["uploaded_by"] = user_id
                    entity_table = {"vehicle": "vehicles", "driver": "drivers", "card": "driver_cards",
                                    "tachograph": "tachographs"}.get(row.get("entity_type"))
                    if entity_table and row.get("entity_id") is not None:
                        mapped_entity_id = id_maps[entity_table].get(int(row["entity_id"]))
                        if mapped_entity_id is None:
                            raise ValueError(f"Невозможно восстановить связь документа с объектом {row.get('entity_type')}")
                        row["entity_id"] = mapped_entity_id
                    old_name = row.get("stored_name")
                    safe_name = Path(str(old_name or "")).name
                    if not safe_name or safe_name != old_name:
                        raise ValueError("Недопустимое имя файла в документе")
                    archive_name = f"files/{safe_name}"
                    if archive_name not in archive.namelist():
                        raise ValueError(f"В архиве отсутствует файл документа: {safe_name}")
                    target = storage / safe_name
                    if target.exists() and mode == "append":
                        import uuid
                        suffix = target.suffix
                        safe_name = f"{uuid.uuid4().hex}{suffix}"
                        row["stored_name"] = safe_name
                        target = storage / safe_name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(archive_name))
                if mode == "append":
                    unique_sets = []
                    for constraint in model.__table__.constraints:
                        if isinstance(constraint, UniqueConstraint):
                            unique_sets.append([column.name for column in constraint.columns])
                    for index in model.__table__.indexes:
                        if getattr(index, "unique", False):
                            unique_sets.append([column.name for column in index.columns])
                    for fields in unique_sets:
                        values = {field: row.get(field) for field in fields}
                        if all(value is not None for value in values.values()):
                            if db.query(model).filter_by(**values).first() is not None:
                                raise ValueError(f"Конфликт: запись {table} с такими значениями уже существует ({', '.join(fields)}). Выберите полную замену или исправьте исходные данные.")
                clean = {key: _parse_value(table, key, value) for key, value in row.items()}
                obj = model(**clean)
                db.add(obj)
                db.flush()
                if old_id is not None:
                    id_maps[table][int(old_id)] = obj.id
                inserted += 1
            counts[table] = inserted
        db.commit()
        return {"mode": mode, "counts": counts, "file_count": info["file_count"]}
