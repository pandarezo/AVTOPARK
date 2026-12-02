from pathlib import Path
from fastapi import FastAPI, Depends, UploadFile, File, HTTPException, Body
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from datetime import date, datetime, timedelta
from io import BytesIO
from PIL import Image, ExifTags
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except Exception:
    pass
from sqlalchemy.orm import Session
from sqlalchemy import inspect, text
from .db import Base, engine, get_db, settings, SessionLocal
from .models import Role, User, Document, AuditLog, Organization, Vehicle, Driver, DriverCard, Tachograph, SkziBlock, Notification, WarningRule
from .security import hash_password, current_user, require_permission
from .routers import auth, core, trash
from .version import APP_NAME, APP_VERSION, VERSION_DATE
from .ocr import recognize_license
import uuid
import hashlib
import json
import queue
import threading
from .backup_restore import create_archive, inspect_archive, restore_archive

app = FastAPI(title=APP_NAME, version=APP_VERSION, description=f"AVTOPARK · версия {APP_VERSION}")
Base.metadata.create_all(bind=engine)

# Безопасные аддитивные изменения схемы для уже существующей БД версии 0.2.1.
# Существующие строки и значения не удаляются и не пересоздаются.
def ensure_compat_schema():
    inspector = inspect(engine)
    with engine.begin() as connection:
        document_columns = {column["name"] for column in inspector.get_columns("documents")}
        if "document_group_id" not in document_columns:
            connection.execute(text("ALTER TABLE documents ADD COLUMN document_group_id VARCHAR(64)"))
        vehicle_columns = {column["name"] for column in inspector.get_columns("vehicles")}
        if engine.dialect.name == "postgresql":
            organization_column = next((column for column in inspector.get_columns("vehicles") if column["name"] == "organization_id"), None)
            if organization_column and not organization_column.get("nullable", True):
                connection.execute(text("ALTER TABLE vehicles ALTER COLUMN organization_id DROP NOT NULL"))
            vehicle_type_column = next((column for column in inspector.get_columns("vehicles") if column["name"] == "vehicle_type"), None)
            if vehicle_type_column and not vehicle_type_column.get("nullable", True):
                connection.execute(text("ALTER TABLE vehicles ALTER COLUMN vehicle_type DROP NOT NULL"))
        if "vehicle_type" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN vehicle_type VARCHAR(40) DEFAULT 'truck'"))
        if "sts_series" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN sts_series VARCHAR(10)"))
        if "sts_number" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN sts_number VARCHAR(20)"))
        if "manufacture_year" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN manufacture_year INTEGER"))
        if "status" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN status VARCHAR(80) NOT NULL DEFAULT 'Активен'"))
        status_columns = {column["name"] for column in inspector.get_columns("vehicle_statuses")}
        if "is_default" not in status_columns:
            connection.execute(text("ALTER TABLE vehicle_statuses ADD COLUMN is_default BOOLEAN NOT NULL DEFAULT FALSE"))
        notification_columns = {column["name"] for column in inspector.get_columns("notifications")}
        additions = {
            "entity_type": "VARCHAR(40)",
            "entity_id": "INTEGER",
            "due_date": "DATE",
            "rule_id": "INTEGER",
            "reminder_days": "INTEGER",
            "assigned_to": "INTEGER",
            "postpone_until": "DATE",
            "is_hidden": "BOOLEAN NOT NULL DEFAULT FALSE",
        }
        for column_name, column_type in additions.items():
            if column_name not in notification_columns:
                connection.execute(text(f"ALTER TABLE notifications ADD COLUMN {column_name} {column_type}"))
        driver_columns = {column["name"] for column in inspector.get_columns("drivers")}
        if "organization_id" not in driver_columns:
            connection.execute(text("ALTER TABLE drivers ADD COLUMN organization_id INTEGER REFERENCES organizations(id)"))
        if "license_series" not in driver_columns:
            connection.execute(text("ALTER TABLE drivers ADD COLUMN license_series VARCHAR(10)"))
        if "license_expires_at" not in driver_columns:
            connection.execute(text("ALTER TABLE drivers ADD COLUMN license_expires_at DATE"))
        if "created_by_user_id" not in driver_columns:
            connection.execute(text("ALTER TABLE drivers ADD COLUMN created_by_user_id INTEGER REFERENCES users(id)"))

ensure_compat_schema()
Path(settings.storage_dir).mkdir(parents=True, exist_ok=True)

def bootstrap():
    db = SessionLocal()
    try:
        defaults = {
            "Администратор": {"*": ["view","create","update","delete","download","export","history"]},
            "Менеджер": {
                "organizations":["view"], "vehicles":["view","create","update"],
                "drivers":["view","create","update"], "cards":["view","create","update"],
                "tachographs":["view","create","update"], "documents":["view","create","download"],
                "dashboard":["view"], "history":["view"]
            },
            "Наблюдатель": {k:["view"] for k in ["organizations","vehicles","drivers","cards","tachographs","documents","dashboard"]}
        }
        roles = {}
        for name, perms in defaults.items():
            role = db.query(Role).filter_by(name=name).first()
            if not role:
                role = Role(name=name, is_system=True, permissions=perms); db.add(role)
            # Существующие системные роли не перезаписываем: администратор мог настроить права.
            roles[name] = role
        db.flush()
        for entity_type in ("card", "tachograph", "skzi", "document"):
            if not db.query(WarningRule).filter_by(entity_type=entity_type, days_before=30).first():
                db.add(WarningRule(entity_type=entity_type, days_before=30, repeat_every_days=7, is_active=True))
        if not db.query(User).filter_by(login=settings.bootstrap_admin_login).first():
            db.add(User(login=settings.bootstrap_admin_login, full_name="Главный администратор",
                        password_hash=hash_password(settings.bootstrap_admin_password),
                        role_id=roles["Администратор"].id))
        db.commit()
    finally:
        db.close()

bootstrap()
app.include_router(auth.router)
app.include_router(core.router)
app.include_router(trash.router)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

@app.get("/app", response_class=HTMLResponse)
def web_app():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/me")
def who_am_i(user=Depends(current_user)):
    return {"id": user.id, "login": user.login, "full_name": user.full_name, "role": user.role.name, "permissions": user.role.permissions or {}, "organization_scope": user.organization_scope or []}

def process_due_warnings(db: Session, user):
    today = date.today()
    is_admin = user.role.name == "Администратор"
    candidates = []

    card_query = db.query(DriverCard).join(Driver, Driver.id == DriverCard.driver_id)
    tach_query = db.query(Tachograph).outerjoin(Vehicle, Vehicle.id == Tachograph.vehicle_id)
    skzi_query = db.query(SkziBlock).filter(SkziBlock.status.in_(["active", "faulty"])).join(
        Tachograph, Tachograph.id == SkziBlock.tachograph_id
    ).outerjoin(Vehicle, Vehicle.id == Tachograph.vehicle_id)
    doc_query = db.query(Document)

    allowed_docs = doc_query.all()

    for item in card_query.all():
        driver = db.get(Driver, item.driver_id)
        if item.expires_at:
            candidates.append(("card", item.id, item.expires_at, f"Карта водителя · {driver.full_name if driver else item.card_number}", item.card_number))
    for item in tach_query.all():
        vehicle = db.get(Vehicle, item.vehicle_id) if item.vehicle_id else None
        if item.calibration_due:
            candidates.append(("tachograph", item.id, item.calibration_due, f"Поверка тахографа · {vehicle.plate_number if vehicle else item.serial_number}", item.serial_number))
    for item in skzi_query.all():
        if item.expires_at and item.status in {"active", "faulty"}:
            candidates.append(("skzi", item.id, item.expires_at, f"Блок СКЗИ · {item.serial_number}", item.serial_number))
    for item in allowed_docs:
        if item.expires_at:
            candidates.append(("document", item.id, item.expires_at, f"Документ · {item.title}", item.original_name))

    rules = db.query(WarningRule).filter(WarningRule.is_active.is_(True)).all()
    admins = db.query(User).join(User.role).filter(
        User.is_active.is_(True), User.role.has(name="Администратор")
    ).all()
    now = datetime.utcnow()
    for entity_type, entity_id, due_date, title, detail in candidates:
        days_left = (due_date - today).days
        for rule in rules:
            if rule.entity_type != entity_type or days_left > rule.days_before:
                continue
            recipients = []
            if rule.responsible_user_id:
                responsible = db.get(User, rule.responsible_user_id)
                if responsible and responsible.is_active:
                    recipients = [responsible]
            else:
                recipients = admins
            for recipient in recipients:
                last = db.query(Notification).filter(
                    Notification.user_id == recipient.id,
                    Notification.rule_id == rule.id,
                    Notification.entity_type == entity_type,
                    Notification.entity_id == entity_id,
                    Notification.due_date == due_date,
                ).order_by(Notification.created_at.desc()).first()
                if last:
                    if last.is_hidden:
                        continue
                    if last.postpone_until and last.postpone_until >= today:
                        continue
                    if last.postpone_until and last.postpone_until < today:
                        last.postpone_until = None
                        last.is_read = False
                        continue
                    if last.created_at and last.created_at >= now - timedelta(days=max(1, rule.repeat_every_days)):
                        continue
                db.add(Notification(
                    user_id=recipient.id,
                    assigned_to=recipient.id,
                    title=title,
                    message=f"{detail}. Срок: {due_date.isoformat()}. " + (
                        f"Просрочено на {abs(days_left)} дн." if days_left < 0 else f"Осталось {days_left} дн."
                    ),
                    category="deadline",
                    entity_type=entity_type,
                    entity_id=entity_id,
                    due_date=due_date,
                    rule_id=rule.id,
                    reminder_days=rule.days_before,
                ))
    db.flush()


@app.get("/dashboard")
def dashboard(db: Session = Depends(get_db), user=Depends(require_permission("dashboard", "view"))):
    process_due_warnings(db, user)
    db.commit()
    today = date.today()
    scope = user.organization_scope or []
    is_admin = user.role.name == "Администратор"

    vehicle_query = db.query(Vehicle)
    driver_query = db.query(Driver)
    card_query = db.query(DriverCard).join(Driver, Driver.id == DriverCard.driver_id)
    tachograph_query = db.query(Tachograph).outerjoin(Vehicle, Vehicle.id == Tachograph.vehicle_id)

    if not is_admin:
        if not scope:
            vehicle_query = vehicle_query.filter(False)
            driver_query = driver_query.filter(Driver.organization_id.is_(None) & (Driver.created_by_user_id == user.id))
            card_query = card_query.filter(Driver.organization_id.is_(None) & (Driver.created_by_user_id == user.id))
            tachograph_query = tachograph_query.filter(False)
        else:
            vehicle_query = vehicle_query.filter(Vehicle.organization_id.in_(scope))
            driver_query = driver_query.filter((Driver.organization_id.in_(scope)) | ((Driver.organization_id.is_(None)) & (Driver.created_by_user_id == user.id)))
            card_query = card_query.filter((Driver.organization_id.in_(scope)) | ((Driver.organization_id.is_(None)) & (Driver.created_by_user_id == user.id)))
            tachograph_query = tachograph_query.filter(Vehicle.organization_id.in_(scope))

    vehicles = vehicle_query.all()
    drivers_count = driver_query.count()
    cards = card_query.all()
    tachographs = tachograph_query.all()
    deadlines = []
    attention = []

    for driver in driver_query.all():
        if driver.license_expires_at:
            days = (driver.license_expires_at - today).days
            if -3650 <= days <= 60:
                deadlines.append({"name": driver.full_name, "type": "Водительское удостоверение", "date": driver.license_expires_at.isoformat(), "days": days, "entity_type": "driver", "entity_id": driver.id})

    for card in cards:
        if card.expires_at:
            days = (card.expires_at - today).days
            if -3650 <= days <= 60:
                driver = db.get(Driver, card.driver_id)
                deadlines.append({"name": driver.full_name if driver else f"Карта #{card.id}", "type": "Карта водителя", "date": card.expires_at.isoformat(), "days": days, "entity_type": "card", "entity_id": card.id})

    for tachograph in tachographs:
        if tachograph.calibration_due:
            days = (tachograph.calibration_due - today).days
            if -3650 <= days <= 60:
                vehicle = db.get(Vehicle, tachograph.vehicle_id) if tachograph.vehicle_id else None
                deadlines.append({"name": vehicle.plate_number if vehicle else tachograph.serial_number, "type": "Поверка тахографа", "date": tachograph.calibration_due.isoformat(), "days": days, "entity_type": "tachograph", "entity_id": tachograph.id})

    skzi_query = db.query(SkziBlock).filter(SkziBlock.status.in_(["active", "faulty"])).join(Tachograph, Tachograph.id == SkziBlock.tachograph_id).outerjoin(
        Vehicle, Vehicle.id == Tachograph.vehicle_id
    )
    if not is_admin:
        skzi_query = skzi_query.filter(Vehicle.organization_id.in_(scope)) if scope else skzi_query.filter(False)
    for block in skzi_query.all():
        if block.status == "faulty":
            attention.append({
                "name": block.serial_number,
                "type": "Блок СКЗИ",
                "message": block.failure_reason or "Зарегистрирована неисправность",
            })
        if block.expires_at:
            days = (block.expires_at - today).days
            if -3650 <= days <= 60:
                tachograph = db.get(Tachograph, block.tachograph_id)
                vehicle = db.get(Vehicle, tachograph.vehicle_id) if tachograph and tachograph.vehicle_id else None
                deadlines.append({
                    "name": vehicle.plate_number if vehicle else block.serial_number,
                    "type": "Срок действия блока СКЗИ",
                    "date": block.expires_at.isoformat(),
                    "days": days,
                    "entity_type": "skzi",
                    "entity_id": block.id,
                })

    deadlines.sort(key=lambda item: item["days"])
    return {
        "vehicles": len(vehicles),
        "drivers": drivers_count,
        "cards": len(cards),
        "tachographs": len(tachographs),
        "deadlines": deadlines,
        "attention": attention,
    }

@app.get("/")
def root():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/api-info")
def api_info():
    return {"service": APP_NAME, "version": APP_VERSION, "version_date": VERSION_DATE, "docs":"/docs"}

@app.get("/health")
def health():
    return {"status":"ok"}


def document_is_accessible(db: Session, entity_type: str, entity_id: int, user) -> bool:
    organization_id = None
    created_by_user_id = None
    if entity_type == "vehicle":
        entity = db.get(Vehicle, entity_id)
        organization_id = entity.organization_id if entity else None
    elif entity_type == "driver":
        entity = db.get(Driver, entity_id)
        organization_id = entity.organization_id if entity else None
        created_by_user_id = entity.created_by_user_id if entity else None
    elif entity_type == "card":
        entity = db.get(DriverCard, entity_id)
        driver = db.get(Driver, entity.driver_id) if entity else None
        organization_id = driver.organization_id if driver else None
        created_by_user_id = driver.created_by_user_id if driver else None
    elif entity_type == "tachograph":
        entity = db.get(Tachograph, entity_id)
        vehicle = db.get(Vehicle, entity.vehicle_id) if entity and entity.vehicle_id else None
        organization_id = vehicle.organization_id if vehicle else None
    else:
        return False

    if organization_id is None:
        return user.role.name == "Администратор" or created_by_user_id == user.id
    if user.role.name == "Администратор":
        return True
    return organization_id in (user.organization_scope or [])



@app.post("/drivers/{driver_id}/license/recognize")
async def recognize_driver_license(driver_id: int, file: UploadFile = File(...),
                                   db: Session = Depends(get_db),
                                   user=Depends(require_permission("drivers", "update"))):
    driver = db.get(Driver, driver_id)
    if not driver:
        raise HTTPException(404, "Водитель не найден")
    if driver.organization_id is not None:
        if user.role.name != "Администратор" and driver.organization_id not in (user.organization_scope or []):
            raise HTTPException(403, "Нет доступа к этому водителю")
    elif user.role.name != "Администратор" and driver.created_by_user_id != user.id:
        raise HTTPException(403, "Нет доступа к этому водителю")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".heif"}:
        raise HTTPException(400, "Поддерживаются PDF, JPG, JPEG, PNG, HEIC и HEIF")
    content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "Файл превышает допустимый размер")
    try:
        result = recognize_license(content, suffix)
    except Exception as exc:
        raise HTTPException(422, "Не удалось распознать файл. Проверьте формат и качество скана.") from exc
    return result


@app.post("/drivers/{driver_id}/license/recognize-stream")
async def recognize_driver_license_stream(driver_id: int, file: UploadFile = File(...),
                                          db: Session = Depends(get_db),
                                          user=Depends(require_permission("drivers", "update"))):
    driver = db.get(Driver, driver_id)
    if not driver:
        raise HTTPException(404, "Водитель не найден")
    if driver.organization_id is not None:
        if user.role.name != "Администратор" and driver.organization_id not in (user.organization_scope or []):
            raise HTTPException(403, "Нет доступа к этому водителю")
    elif user.role.name != "Администратор" and driver.created_by_user_id != user.id:
        raise HTTPException(403, "Нет доступа к этому водителю")
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".heif"}:
        raise HTTPException(400, "Поддерживаются PDF, JPG, JPEG, PNG, HEIC и HEIF")
    content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "Файл превышает допустимый размер")
    events = queue.Queue()
    def worker():
        try:
            result = recognize_license(content, suffix, progress_callback=lambda item: events.put(("progress", item)))
            events.put(("result", result))
        except Exception:
            events.put(("error", {"message": "Не удалось распознать файл. Проверьте формат и качество скана."}))
        finally:
            events.put((None, None))
    def stream():
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        while True:
            kind, payload = events.get()
            if kind is None:
                break
            yield f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        thread.join()
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/admin/data-export")
def export_business_data(db: Session = Depends(get_db), user=Depends(require_permission("settings", "export"))):
    payload = create_archive(db, settings.storage_dir)
    filename = f"avtopark_export_{datetime.utcnow():%Y%m%d_%H%M%S}.zip"
    return StreamingResponse(iter([payload]), media_type="application/zip",
                              headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.post("/admin/data-import/inspect")
async def inspect_business_data(file: UploadFile = File(...),
                                user=Depends(require_permission("settings", "import"))):
    payload = await file.read(512 * 1024 * 1024 + 1)
    if len(payload) > 512 * 1024 * 1024:
        raise HTTPException(413, "Архив превышает допустимый размер 512 МБ")
    try:
        info = inspect_archive(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"counts": info["counts"], "file_count": info["file_count"],
            "created_at": info["manifest"].get("created_at"), "format_version": info["manifest"].get("format_version")}


@app.post("/admin/data-import")
async def import_business_data(file: UploadFile = File(...), mode: str = "append",
                               db: Session = Depends(get_db),
                               user=Depends(require_permission("settings", "import"))):
    payload = await file.read(512 * 1024 * 1024 + 1)
    if len(payload) > 512 * 1024 * 1024:
        raise HTTPException(413, "Архив превышает допустимый размер 512 МБ")
    try:
        result = restore_archive(db, payload, settings.storage_dir, user.id, mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return result


@app.get("/documents/check-similar")
def check_similar_document(entity_type: str, entity_id: int, title: str, original_name: str,
                           size_bytes: int, expires_at: str | None = None,
                           db: Session = Depends(get_db), user=Depends(require_permission("documents", "create"))):
    if not document_is_accessible(db, entity_type, entity_id, user):
        raise HTTPException(403, "Нет доступа к объекту, к которому прикрепляется документ")
    try:
        document_date = date.fromisoformat(expires_at) if expires_at else None
    except ValueError:
        raise HTTPException(400, "Некорректная дата документа")
    matches = db.query(Document).filter(
        Document.entity_type == entity_type,
        Document.entity_id == entity_id,
        Document.title == title,
        Document.original_name == original_name,
        Document.size_bytes == size_bytes,
        Document.expires_at == document_date,
    ).order_by(Document.created_at.desc()).limit(5).all()
    return {"matches": [{
        "id": d.id, "title": d.title, "original_name": d.original_name,
        "mime_type": d.mime_type, "size_bytes": d.size_bytes,
        "expires_at": d.expires_at.isoformat() if d.expires_at else None,
        "created_at": d.created_at.isoformat(),
    } for d in matches]}


@app.get("/documents/{document_id}/preview")
def preview_document(document_id: int, db: Session = Depends(get_db),
                     user=Depends(require_permission("documents", "view"))):
    doc = db.get(Document, document_id)
    if not doc:
        raise HTTPException(404, "Документ не найден")
    if not document_is_accessible(db, doc.entity_type, doc.entity_id, user):
        raise HTTPException(403, "Нет доступа к этому документу")
    path = Path(settings.storage_dir, doc.stored_name)
    if not path.is_file():
        raise HTTPException(404, "Файл отсутствует в хранилище")
    return FileResponse(path, media_type=doc.mime_type, headers={"Content-Disposition": "inline"})


def is_camera_photo(content: bytes, suffix: str) -> bool:
    """Detect a camera-originated document photo from EXIF; scanner exports are excluded."""
    if suffix not in {".jpg", ".jpeg", ".png", ".heic", ".heif"}:
        return False
    try:
        with Image.open(BytesIO(content)) as image:
            exif = image.getexif()
            tags = {ExifTags.TAGS.get(key, str(key)): value for key, value in exif.items()}
            software = str(tags.get("Software", "")).casefold()
            scanner_markers = ("camscanner", "adobe scan", "microsoft lens", "office lens", "genius scan", "scanner pro", "turboscan", "clear scan", "vflat")
            if any(marker in software for marker in scanner_markers):
                return False
            camera_keys = {"LensModel", "DateTimeOriginal", "ExposureTime", "FNumber", "ISOSpeedRatings", "GPSInfo", "CameraOwnerName"}
            if camera_keys.intersection(tags):
                return True
            try:
                exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
                nested = {ExifTags.TAGS.get(key, str(key)): value for key, value in exif_ifd.items()}
                return bool(camera_keys.intersection(nested))
            except Exception:
                return False
    except Exception:
        return False


def notify_photo_document(db: Session, document: Document, user, driver_name: str | None = None):
    # Уведомляем только о фотографиях документов, а не о портретах водителей.
    recipients = db.query(User).all()
    for recipient in recipients:
        if recipient.role.name not in {"Администратор", "Менеджер"}:
            continue
        db.add(Notification(
            user_id=recipient.id,
            assigned_to=recipient.id,
            title="Загружена фотография документа",
            message=f"Вместо скана прикреплена фотография документа «{document.title}» ({document.original_name})."
                    + (f" Водитель: {driver_name}." if driver_name else ""),
            category="document_photo",
            entity_type="document",
            entity_id=document.id,
        ))


@app.post("/documents", dependencies=[Depends(require_permission("documents","create"))])
async def upload_document(entity_type: str, entity_id: int, title: str,
                          expires_at: date | None = None, document_group_id: str | None = None,
                          file: UploadFile = File(...), db: Session = Depends(get_db),
                          user=Depends(current_user)):
    if not document_is_accessible(db, entity_type, entity_id, user):
        raise HTTPException(403, "Нет доступа к объекту, к которому прикрепляется документ")
    suffix = Path(file.filename or "").suffix.lower()
    mime_by_suffix = {".pdf":"application/pdf",".jpg":"image/jpeg",".jpeg":"image/jpeg",".png":"image/png",".heic":"image/heic",".heif":"image/heif"}
    if suffix not in mime_by_suffix:
        raise HTTPException(400, "Разрешены PDF, JPG, JPEG, PNG, HEIC и HEIF")
    content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "Файл превышает допустимый размер")
    mime_type = mime_by_suffix[suffix]
    is_photo = is_camera_photo(content, suffix) and title.casefold() != "фото водителя"
    stored = f"{uuid.uuid4().hex}{suffix}"
    Path(settings.storage_dir, stored).write_bytes(content)
    doc = Document(title=title, original_name=file.filename or stored, stored_name=stored,
                   mime_type=mime_type, size_bytes=len(content), entity_type=entity_type,
                   entity_id=entity_id, document_group_id=document_group_id, expires_at=expires_at, uploaded_by=user.id)
    db.add(doc); db.flush()
    db.add(AuditLog(user_id=user.id, action="upload", entity_type="document", entity_id=doc.id))
    if is_photo:
        driver_name = None
        if entity_type == "driver":
            driver = db.get(Driver, entity_id)
            driver_name = driver.full_name if driver else None
        notify_photo_document(db, doc, user, driver_name)
    db.commit()
    return {"id":doc.id,"title":doc.title,"filename":doc.original_name,"photo_detected":is_photo}


@app.put("/documents/{document_id}")
def update_document(document_id: int, data: dict = Body(...), db: Session = Depends(get_db),
                    user=Depends(require_permission("documents", "update"))):
    doc = db.get(Document, document_id)
    if not doc:
        raise HTTPException(404, "Документ не найден")
    if not document_is_accessible(db, doc.entity_type, doc.entity_id, user):
        raise HTTPException(403, "Нет доступа к этому документу")
    if "title" in data:
        title = str(data["title"]).strip()
        if not title or len(title) > 255:
            raise HTTPException(400, "Название документа должно содержать от 1 до 255 символов")
        doc.title = title
    if "expires_at" in data:
        value = data["expires_at"]
        try:
            doc.expires_at = date.fromisoformat(value) if value else None
        except (TypeError, ValueError):
            raise HTTPException(400, "Некорректная дата срока действия")
    db.add(AuditLog(user_id=user.id, action="update", entity_type="document", entity_id=doc.id))
    db.commit()
    return {"id": doc.id, "title": doc.title, "expires_at": doc.expires_at.isoformat() if doc.expires_at else None}


@app.get("/documents/{document_id}/download")
def download_document(document_id: int, db: Session = Depends(get_db),
                      user=Depends(require_permission("documents","download"))):
    doc = db.get(Document, document_id)
    if not doc: raise HTTPException(404, "Документ не найден")
    if not document_is_accessible(db, doc.entity_type, doc.entity_id, user):
        raise HTTPException(403, "Нет доступа к этому документу")
    path = Path(settings.storage_dir, doc.stored_name)
    if not path.is_file(): raise HTTPException(404, "Файл отсутствует в хранилище")
    return FileResponse(path, media_type=doc.mime_type, filename=doc.original_name)

@app.get("/documents")
def list_documents(db: Session = Depends(get_db), user=Depends(require_permission("documents", "view"))):
    docs = db.query(Document).order_by(Document.created_at.asc(), Document.id.asc()).all()
    docs = [d for d in docs if document_is_accessible(db, d.entity_type, d.entity_id, user)]
    hashes = {}
    duplicate_of = {}
    for doc in docs:
        path = Path(settings.storage_dir, doc.stored_name)
        if not path.is_file():
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        key = (doc.entity_type, doc.entity_id, digest)
        if key in hashes:
            duplicate_of[doc.id] = hashes[key]
        else:
            hashes[key] = doc.id
    duplicate_counts = {}
    for original_id in duplicate_of.values():
        duplicate_counts[original_id] = duplicate_counts.get(original_id, 0) + 1
    return [{
        "id": d.id, "title": d.title, "original_name": d.original_name,
        "entity_type": d.entity_type, "entity_id": d.entity_id,
        "document_group_id": d.document_group_id,
        "mime_type": d.mime_type, "size_bytes": d.size_bytes,
        "duplicate_of_id": duplicate_of.get(d.id),
        "duplicate_count": duplicate_counts.get(d.id, 0),
        "expires_at": d.expires_at.isoformat() if d.expires_at else None,
        "created_at": d.created_at.isoformat()
    } for d in docs]


def notification_is_accessible(db: Session, notification: Notification, user) -> bool:
    if user.role.name == "Администратор":
        return True
    if notification.assigned_to != user.id or not notification.entity_type or notification.entity_id is None:
        return False
    if notification.category == "document_photo":
        return True
    if notification.entity_type == "document":
        doc = db.get(Document, notification.entity_id)
        return bool(doc and document_is_accessible(db, doc.entity_type, doc.entity_id, user))
    if notification.entity_type == "card":
        item = db.get(DriverCard, notification.entity_id)
        driver = db.get(Driver, item.driver_id) if item else None
        return bool(driver and (driver.organization_id in (user.organization_scope or []) or (driver.organization_id is None and driver.created_by_user_id == user.id)))
    if notification.entity_type == "tachograph":
        item = db.get(Tachograph, notification.entity_id)
        vehicle = db.get(Vehicle, item.vehicle_id) if item and item.vehicle_id else None
        return bool(vehicle and vehicle.organization_id in (user.organization_scope or []))
    if notification.entity_type == "skzi":
        item = db.get(SkziBlock, notification.entity_id)
        tach = db.get(Tachograph, item.tachograph_id) if item else None
        vehicle = db.get(Vehicle, tach.vehicle_id) if tach and tach.vehicle_id else None
        return bool(vehicle and vehicle.organization_id in (user.organization_scope or []))
    return False


@app.get("/notifications")
def list_notifications(db: Session = Depends(get_db), user=Depends(current_user)):
    today = date.today()
    q = db.query(Notification).filter(Notification.is_hidden.is_(False))
    if user.role.name != "Администратор":
        q = q.filter(Notification.assigned_to == user.id)
    q = q.filter((Notification.postpone_until.is_(None)) | (Notification.postpone_until < today))
    items = [item for item in q.order_by(Notification.created_at.desc()).limit(500).all() if notification_is_accessible(db, item, user)][:200]
    return [{
        "id": item.id, "title": item.title, "message": item.message,
        "category": item.category, "is_read": item.is_read,
        "created_at": item.created_at.isoformat(),
        "due_date": item.due_date.isoformat() if item.due_date else None,
        "entity_type": item.entity_type, "entity_id": item.entity_id,
        "assigned_to": item.assigned_to,
    } for item in items]


@app.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    item = db.get(Notification, notification_id)
    if not item or (user.role.name != "Администратор" and item.assigned_to != user.id):
        raise HTTPException(404, "Уведомление не найдено")
    item.is_read = True
    db.commit()
    return {"status": "ok"}


@app.post("/notifications/{notification_id}/postpone")
def postpone_notification(
    notification_id: int,
    days: int = Body(embed=True),
    db: Session = Depends(get_db),
    user=Depends(current_user),
):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Откладывать уведомления может только администратор")
    if days not in {1, 3, 7}:
        raise HTTPException(400, "Можно отложить предупреждение только на 1, 3 или 7 дней")
    item = db.get(Notification, notification_id)
    if not item or item.is_hidden:
        raise HTTPException(404, "Уведомление не найдено")
    item.postpone_until = date.today() + timedelta(days=days)
    item.is_read = True
    db.commit()
    return {"status": "ok", "postpone_until": item.postpone_until.isoformat()}


@app.post("/notifications/{notification_id}/hide")
def hide_notification(notification_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Скрывать уведомления может только администратор")
    item = db.get(Notification, notification_id)
    if not item:
        raise HTTPException(404, "Уведомление не найдено")
    item.is_hidden = True
    db.commit()
    return {"status": "ok"}


def require_admin(user):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Доступно только администратору")


@app.get("/warning-rules")
def list_warning_rules(db: Session = Depends(get_db), user=Depends(current_user)):
    require_admin(user)
    rules = db.query(WarningRule).order_by(WarningRule.entity_type, WarningRule.days_before.desc()).all()
    return [{
        "id": r.id, "entity_type": r.entity_type, "days_before": r.days_before,
        "repeat_every_days": r.repeat_every_days, "responsible_user_id": r.responsible_user_id,
        "is_active": r.is_active,
    } for r in rules]


@app.get("/warning-users")
def warning_users(db: Session = Depends(get_db), user=Depends(current_user)):
    require_admin(user)
    return [{"id": u.id, "full_name": u.full_name, "login": u.login}
            for u in db.query(User).filter(User.is_active.is_(True)).order_by(User.full_name).all()]


@app.post("/warning-rules")
def create_warning_rule(data: dict = Body(...), db: Session = Depends(get_db), user=Depends(current_user)):
    require_admin(user)
    entity_type = str(data.get("entity_type", ""))
    days_before = int(data.get("days_before", -1))
    repeat_every_days = int(data.get("repeat_every_days", 7))
    responsible_id = data.get("responsible_user_id")
    if entity_type not in {"card", "tachograph", "skzi", "document"}:
        raise HTTPException(400, "Неизвестный тип объекта")
    if not 0 <= days_before <= 3650 or not 1 <= repeat_every_days <= 365:
        raise HTTPException(400, "Проверьте срок предупреждения и интервал повторения")
    if responsible_id is not None and not db.get(User, int(responsible_id)):
        raise HTTPException(400, "Ответственный сотрудник не найден")
    if db.query(WarningRule).filter_by(entity_type=entity_type, days_before=days_before).first():
        raise HTTPException(409, "Для этого типа объекта и срока правило уже существует")
    rule = WarningRule(entity_type=entity_type, days_before=days_before,
                       repeat_every_days=repeat_every_days,
                       responsible_user_id=int(responsible_id) if responsible_id else None,
                       is_active=True)
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return {"id": rule.id, "status": "created"}


@app.put("/warning-rules/{rule_id}")
def update_warning_rule(rule_id: int, data: dict = Body(...), db: Session = Depends(get_db), user=Depends(current_user)):
    require_admin(user)
    rule = db.get(WarningRule, rule_id)
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    if "entity_type" in data:
        entity_type = str(data["entity_type"])
        if entity_type not in {"card", "tachograph", "skzi", "document"}:
            raise HTTPException(400, "Неизвестный тип объекта")
        if db.query(WarningRule).filter(
            WarningRule.entity_type == entity_type,
            WarningRule.days_before == rule.days_before,
            WarningRule.id != rule_id
        ).first():
            raise HTTPException(409, "Для этого типа объекта и срока правило уже существует")
        rule.entity_type = entity_type
    if "days_before" in data:
        value = int(data["days_before"])
        if not 0 <= value <= 3650:
            raise HTTPException(400, "Срок должен быть от 0 до 3650 дней")
        rule.days_before = value
    if "repeat_every_days" in data:
        value = int(data["repeat_every_days"])
        if not 1 <= value <= 365:
            raise HTTPException(400, "Повторение должно быть от 1 до 365 дней")
        rule.repeat_every_days = value
    if "responsible_user_id" in data:
        value = data["responsible_user_id"]
        if value is not None and not db.get(User, int(value)):
            raise HTTPException(400, "Ответственный сотрудник не найден")
        rule.responsible_user_id = int(value) if value else None
    if "is_active" in data:
        rule.is_active = bool(data["is_active"])
    conflict = db.query(WarningRule).filter(
        WarningRule.entity_type == rule.entity_type,
        WarningRule.days_before == rule.days_before,
        WarningRule.id != rule_id
    ).first()
    if conflict:
        raise HTTPException(409, "Для этого типа объекта и срока правило уже существует")
    db.commit()
    return {"status": "ok"}


@app.delete("/warning-rules/{rule_id}")
def delete_warning_rule(rule_id: int, db: Session = Depends(get_db), user=Depends(current_user)):
    require_admin(user)
    rule = db.get(WarningRule, rule_id)
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    db.delete(rule)
    db.commit()
    return {"status": "deleted"}
