from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
import os

from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy import Date, DateTime
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_db, settings
from ..models import (
    AppSetting, TrashItem, Organization, Vehicle, Driver, DriverCard,
    Tachograph, SkziBlock, Document, AuditLog, User
)
from ..security import current_user

router = APIRouter(tags=["Корзина"])
ENTITY_MODELS = {
    "organization": Organization,
    "vehicle": Vehicle,
    "driver": Driver,
    "card": DriverCard,
    "tachograph": Tachograph,
    "skzi": SkziBlock,
    "document": Document,
}
MODULES = {
    "organization": "organizations", "vehicle": "vehicles", "driver": "drivers",
    "card": "cards", "tachograph": "tachographs", "skzi": "tachographs",
    "document": "documents",
}
DELETE_ORDER = {"document": 0, "skzi": 1, "card": 1, "tachograph": 2, "driver": 3, "vehicle": 3}
RESTORE_ORDER = {"organization": 0, "vehicle": 0, "driver": 0, "tachograph": 1, "card": 1, "skzi": 2, "document": 3}


def _admin(user):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Управлять корзиной может только администратор")


def _can_delete(user, entity_type):
    if user.role.name == "Администратор":
        return
    permissions = user.role.permissions or {}
    allowed = "delete" in permissions.get(MODULES[entity_type], [])
    # Удаление документов — обратимое действие через корзину; разрешаем его
    # сотрудникам, которым уже разрешено редактировать документы.
    if entity_type == "document":
        allowed = allowed or "update" in permissions.get("documents", [])
    if not allowed:
        raise HTTPException(403, "Недостаточно прав для удаления")



def _check_scope(db, user, entity_type, obj):
    if user.role.name == "Администратор":
        return
    scope = user.organization_scope or []
    if entity_type == "organization":
        allowed = obj.id in scope
    elif entity_type == "driver":
        allowed = (obj.organization_id in scope) if obj.organization_id is not None else obj.created_by_user_id == user.id
    elif entity_type == "vehicle":
        allowed = obj.organization_id in scope
    elif entity_type == "card":
        driver = db.get(Driver, obj.driver_id)
        if not driver:
            raise HTTPException(404, "Водитель для карты не найден")
        _check_scope(db, user, "driver", driver)
        return
    elif entity_type == "tachograph":
        vehicle = db.get(Vehicle, obj.vehicle_id) if obj.vehicle_id else None
        allowed = bool(vehicle and vehicle.organization_id in scope)
    elif entity_type == "skzi":
        tach = db.get(Tachograph, obj.tachograph_id)
        if not tach:
            raise HTTPException(404, "Тахограф для блока СКЗИ не найден")
        _check_scope(db, user, "tachograph", tach)
        return
    elif entity_type == "document":
        owner_type = obj.entity_type
        owner_model = ENTITY_MODELS.get(owner_type)
        owner = db.get(owner_model, obj.entity_id) if owner_model else None
        if not owner:
            allowed = False
        else:
            _check_scope(db, user, owner_type, owner)
            return
    else:
        allowed = False
    if not allowed:
        raise HTTPException(403, "Нет доступа к этой записи")


def _retention_days(db):
    item = db.get(AppSetting, "trash_retention_days")
    if not item:
        item = AppSetting(key="trash_retention_days", value="30")
        db.add(item)
        db.flush()
        return 30
    try:
        return max(1, min(3650, int(item.value)))
    except (TypeError, ValueError):
        return 30


def _snapshot(obj):
    payload = {}
    for column in obj.__table__.columns:
        value = getattr(obj, column.name)
        if isinstance(value, (date, datetime)):
            value = value.isoformat()
        payload[column.name] = value
    return payload


def _title(entity_type, obj):
    return (
        getattr(obj, "full_name", None) or getattr(obj, "plate_number", None)
        or getattr(obj, "card_number", None) or getattr(obj, "serial_number", None)
        or getattr(obj, "title", None) or getattr(obj, "name", None)
        or f"{entity_type} #{obj.id}"
    )


def _document_rows(db, entity_pairs):
    result = []
    for entity_type, entity_id in entity_pairs:
        result.extend(db.query(Document).filter(
            Document.entity_type == entity_type, Document.entity_id == entity_id
        ).all())
    return result


def _collect(db, entity_type, obj):
    rows = []
    if entity_type == "organization":
        linked = db.query(Vehicle).filter(Vehicle.organization_id == obj.id).count()
        linked += db.query(Driver).filter(Driver.organization_id == obj.id).count()
        linked += db.query(Document).filter(Document.entity_type == "organization", Document.entity_id == obj.id).count()
        if linked:
            raise HTTPException(409, "Нельзя удалить организацию: к ней привязаны автомобили, водители или документы. Сначала переназначьте или удалите связанные записи.")
    elif entity_type == "driver":
        cards = db.query(DriverCard).filter(DriverCard.driver_id == obj.id).all()
        docs = _document_rows(db, [("driver", obj.id)] + [("card", x.id) for x in cards])
        rows.extend(("document", x) for x in docs)
        rows.extend(("card", x) for x in cards)
    elif entity_type == "vehicle":
        tachographs = db.query(Tachograph).filter(Tachograph.vehicle_id == obj.id).all()
        blocks = []
        for tach in tachographs:
            blocks.extend(db.query(SkziBlock).filter(SkziBlock.tachograph_id == tach.id).all())
        pairs = [("vehicle", obj.id)]
        pairs += [("tachograph", x.id) for x in tachographs]
        pairs += [("skzi", x.id) for x in blocks]
        docs = _document_rows(db, pairs)
        rows.extend(("document", x) for x in docs)
        rows.extend(("skzi", x) for x in blocks)
        rows.extend(("tachograph", x) for x in tachographs)
    elif entity_type == "tachograph":
        blocks = db.query(SkziBlock).filter(SkziBlock.tachograph_id == obj.id).all()
        docs = _document_rows(db, [("tachograph", obj.id)] + [("skzi", x.id) for x in blocks])
        rows.extend(("document", x) for x in docs)
        rows.extend(("skzi", x) for x in blocks)
    elif entity_type == "card":
        docs = _document_rows(db, [("card", obj.id)])
        rows.extend(("document", x) for x in docs)
    elif entity_type == "skzi":
        docs = _document_rows(db, [("skzi", obj.id)])
        rows.extend(("document", x) for x in docs)
    rows.append((entity_type, obj))
    # Deduplicate records while preserving deletion order.
    seen, unique = set(), []
    for kind, row in rows:
        key = (kind, row.id)
        if key not in seen:
            seen.add(key)
            unique.append((kind, row))
    return unique


def _file_path(stored_name):
    root = Path(settings.storage_dir).resolve()
    candidate = (root / Path(stored_name).name).resolve()
    if candidate.parent != root:
        return None
    return candidate


def _purge_batches(db, batch_ids):
    if not batch_ids:
        return 0
    items = db.query(TrashItem).filter(TrashItem.batch_id.in_(list(batch_ids))).all()
    for item in items:
        if item.entity_type == "document":
            stored_name = item.payload.get("stored_name")
            path = _file_path(stored_name) if stored_name else None
            if path and path.is_file():
                try:
                    path.unlink()
                except OSError:
                    pass
        db.delete(item)
    return len(items)


def _purge_expired(db):
    now = datetime.utcnow()
    batch_ids = {x[0] for x in db.query(TrashItem.batch_id).filter(TrashItem.expires_at <= now).distinct().all()}
    _purge_batches(db, batch_ids)


@router.post("/trash/{entity_type}/{entity_id}")
def move_to_trash(entity_type: str, entity_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if entity_type not in ENTITY_MODELS:
        raise HTTPException(404, "Тип записи не поддерживается")
    _can_delete(user, entity_type)
    model = ENTITY_MODELS[entity_type]
    obj = db.get(model, entity_id)
    if not obj:
        raise HTTPException(404, "Запись не найдена")
    _check_scope(db, user, entity_type, obj)
    retention = _retention_days(db)
    batch_id = str(uuid4())
    now = datetime.utcnow()
    try:
        records = _collect(db, entity_type, obj)
        for sequence, (kind, row) in enumerate(records):
            db.add(TrashItem(
                batch_id=batch_id, entity_type=kind, entity_id=row.id,
                title=_title(kind, row), payload=_snapshot(row), sequence=sequence,
                deleted_by=user.id, deleted_at=now,
                expires_at=now + timedelta(days=retention),
            ))
        # Delete in the same child-first order in which snapshots were captured.
        for kind, row in records:
            db.delete(row)
        db.add(AuditLog(user_id=user.id, action="move_to_trash", entity_type=entity_type, entity_id=entity_id,
                        details={"batch_id": batch_id, "items": len(records)}))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"status": "trashed", "batch_id": batch_id, "items": len(records), "retention_days": retention}


@router.get("/trash")
def list_trash(db: Session = Depends(get_db), user: User = Depends(current_user)):
    _admin(user)
    _purge_expired(db)
    db.commit()
    batches = db.query(TrashItem).order_by(TrashItem.deleted_at.desc(), TrashItem.sequence).all()
    grouped = {}
    for item in batches:
        group = grouped.setdefault(item.batch_id, {
            "batch_id": item.batch_id, "title": item.title, "entity_type": item.entity_type,
            "deleted_at": item.deleted_at.isoformat(), "expires_at": item.expires_at.isoformat(),
            "items": 0, "contents": [],
        })
        group["items"] += 1
        group["contents"].append({"entity_type": item.entity_type, "title": item.title})
    return list(grouped.values())


def _restore_preflight(db, items):
    """Проверяет конфликты до вставки любой записи из группы."""
    batch_keys = {(item.entity_type, item.entity_id) for item in items}
    table_to_type = {model.__tablename__: kind for kind, model in ENTITY_MODELS.items()}
    field_labels = {
        "name": "название", "plate_number": "госномер",
        "card_number": "номер карты", "serial_number": "серийный номер",
        "stored_name": "имя файла",
    }
    for item in sorted(items, key=lambda x: (RESTORE_ORDER.get(x.entity_type, 9), x.sequence)):
        model = ENTITY_MODELS.get(item.entity_type)
        if model is None:
            raise HTTPException(409, f"Нельзя восстановить «{item.title}»: неизвестный тип записи.")
        payload = item.payload or {}
        if db.get(model, item.entity_id) is not None:
            raise HTTPException(409, f"Нельзя восстановить «{item.title}»: запись с таким ID уже существует.")
        for column in model.__table__.columns:
            value = payload.get(column.name)
            if value is None:
                continue
            if column.unique:
                existing = db.query(model).filter(getattr(model, column.name) == value).first()
                if existing is not None:
                    label = field_labels.get(column.name, column.name)
                    raise HTTPException(409, f"Нельзя восстановить «{item.title}»: {label} «{value}» уже используется записью «{_title(item.entity_type, existing)}».")
            for foreign_key in column.foreign_keys:
                target_table = foreign_key.column.table.name
                target_type = table_to_type.get(target_table)
                target_id = value
                if target_type and (target_type, target_id) in batch_keys:
                    continue
                target_model = next((m for m in ENTITY_MODELS.values() if m.__tablename__ == target_table), None)
                if target_model is not None and db.get(target_model, target_id) is None:
                    raise HTTPException(409, f"Нельзя восстановить «{item.title}»: связанная запись «{target_table} #{target_id}» отсутствует.")
    return True


@router.post("/trash/{batch_id}/restore")
def restore_trash(batch_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    _admin(user)
    items = db.query(TrashItem).filter(TrashItem.batch_id == batch_id).all()
    if not items:
        raise HTTPException(404, "Запись в корзине не найдена или срок хранения истёк")
    ordered = sorted(items, key=lambda x: (RESTORE_ORDER.get(x.entity_type, 9), x.sequence))
    try:
        _restore_preflight(db, ordered)
        current_item = None
        for item in ordered:
            current_item = item
            model = ENTITY_MODELS[item.entity_type]
            payload = dict(item.payload or {})
            for column in model.__table__.columns:
                value = payload.get(column.name)
                if value is not None and isinstance(column.type, DateTime):
                    payload[column.name] = datetime.fromisoformat(value)
                elif value is not None and isinstance(column.type, Date):
                    payload[column.name] = date.fromisoformat(value)
            db.add(model(**payload))
            db.flush()
        for item in items:
            db.delete(item)
        db.add(AuditLog(user_id=user.id, action="restore_from_trash", entity_type="trash_batch", details={"batch_id": batch_id}))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        title = current_item.title if "current_item" in locals() and current_item else "связанную запись"
        raise HTTPException(409, f"Не удалось восстановить «{title}»: конфликт ограничений базы данных. Корзина и существующие записи не изменены.")
    except Exception:
        db.rollback()
        raise
    return {"status": "restored", "items": len(items)}

@router.delete("/trash/{batch_id}")
def permanently_delete(batch_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    _admin(user)
    items = db.query(TrashItem).filter(TrashItem.batch_id == batch_id).all()
    if not items:
        raise HTTPException(404, "Запись в корзине не найдена")
    count = _purge_batches(db, {batch_id})
    db.add(AuditLog(user_id=user.id, action="permanently_delete", entity_type="trash_batch", details={"batch_id": batch_id, "items": count}))
    db.commit()
    return {"status": "deleted", "items": count}


@router.get("/trash/settings")
def get_trash_settings(db: Session = Depends(get_db), user: User = Depends(current_user)):
    _admin(user)
    return {"retention_days": _retention_days(db)}


@router.put("/trash/settings")
def update_trash_settings(data: dict = Body(...), db: Session = Depends(get_db), user: User = Depends(current_user)):
    _admin(user)
    try:
        days = int(data.get("retention_days"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Укажите срок хранения в днях")
    if not 1 <= days <= 3650:
        raise HTTPException(400, "Срок хранения должен быть от 1 до 3650 дней")
    item = db.get(AppSetting, "trash_retention_days")
    if not item:
        item = AppSetting(key="trash_retention_days", value=str(days))
        db.add(item)
    else:
        item.value = str(days)
    db.commit()
    return {"retention_days": days}
