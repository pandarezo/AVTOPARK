from pathlib import Path
from fastapi import FastAPI, Depends, UploadFile, File, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from datetime import date
from sqlalchemy.orm import Session
from sqlalchemy import inspect, text
from .db import Base, engine, get_db, settings, SessionLocal
from .models import Role, User, Document, AuditLog, Organization, Vehicle, Driver, DriverCard, Tachograph, SkziBlock, Notification
from .security import hash_password, current_user, require_permission
from .routers import auth, core
from .version import APP_NAME, APP_VERSION, VERSION_DATE
import uuid

app = FastAPI(title=APP_NAME, version=APP_VERSION, description=f"AVTOPARK · версия {APP_VERSION}")
Base.metadata.create_all(bind=engine)

# Безопасные аддитивные изменения схемы для уже существующей БД версии 0.2.1.
# Существующие строки и значения не удаляются и не пересоздаются.
def ensure_compat_schema():
    inspector = inspect(engine)
    with engine.begin() as connection:
        vehicle_columns = {column["name"] for column in inspector.get_columns("vehicles")}
        if "vehicle_type" not in vehicle_columns:
            connection.execute(text("ALTER TABLE vehicles ADD COLUMN vehicle_type VARCHAR(40) DEFAULT 'truck'"))
        driver_columns = {column["name"] for column in inspector.get_columns("drivers")}
        if "organization_id" not in driver_columns:
            connection.execute(text("ALTER TABLE drivers ADD COLUMN organization_id INTEGER REFERENCES organizations(id)"))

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
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

@app.get("/app", response_class=HTMLResponse)
def web_app():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/me")
def who_am_i(user=Depends(current_user)):
    return {"id": user.id, "login": user.login, "full_name": user.full_name, "role": user.role.name, "permissions": user.role.permissions or {}, "organization_scope": user.organization_scope or []}

@app.get("/dashboard")
def dashboard(db: Session = Depends(get_db), user=Depends(require_permission("dashboard", "view"))):
    def scoped(q):
        if user.role.name != "Администратор" and user.organization_scope:
            return q.filter(Vehicle.organization_id.in_(user.organization_scope))
        return q
    vehicles = scoped(db.query(Vehicle)).all()
    vehicle_ids = [v.id for v in vehicles]
    deadlines = []
    today = date.today()
    for c in db.query(DriverCard).filter(DriverCard.expires_at != None).all():
        days = (c.expires_at - today).days
        if -3650 <= days <= 60:
            d = db.get(Driver, c.driver_id)
            deadlines.append({"name": d.full_name if d else f"Карта #{c.id}", "type": "Карта водителя", "date": c.expires_at.isoformat(), "days": days})
    for t in db.query(Tachograph).filter(Tachograph.calibration_due != None).all():
        days = (t.calibration_due - today).days
        if -3650 <= days <= 60 and (t.vehicle_id is None or t.vehicle_id in vehicle_ids):
            v = db.get(Vehicle, t.vehicle_id) if t.vehicle_id else None
            deadlines.append({"name": v.plate_number if v else t.serial_number, "type": "Поверка тахографа", "date": t.calibration_due.isoformat(), "days": days})
    deadlines.sort(key=lambda x: x["days"])
    return {"vehicles": len(vehicles), "drivers": db.query(Driver).count(), "cards": db.query(DriverCard).count(), "tachographs": db.query(Tachograph).count(), "deadlines": deadlines}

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
    if user.role.name == "Администратор":
        return True
    scope = user.organization_scope or []
    if not scope:
        return False
    if entity_type == "vehicle":
        entity = db.get(Vehicle, entity_id)
        return bool(entity and entity.organization_id in scope)
    if entity_type == "driver":
        entity = db.get(Driver, entity_id)
        return bool(entity and entity.organization_id in scope)
    if entity_type == "card":
        entity = db.get(DriverCard, entity_id)
        driver = db.get(Driver, entity.driver_id) if entity else None
        return bool(driver and driver.organization_id in scope)
    if entity_type == "tachograph":
        entity = db.get(Tachograph, entity_id)
        vehicle = db.get(Vehicle, entity.vehicle_id) if entity and entity.vehicle_id else None
        return bool(vehicle and vehicle.organization_id in scope)
    return False

@app.post("/documents", dependencies=[Depends(require_permission("documents","create"))])
async def upload_document(entity_type: str, entity_id: int, title: str,
                          file: UploadFile = File(...), db: Session = Depends(get_db),
                          user=Depends(current_user)):
    if not document_is_accessible(db, entity_type, entity_id, user):
        raise HTTPException(403, "Нет доступа к объекту, к которому прикрепляется документ")
    allowed = {"application/pdf","image/jpeg","image/png"}
    if file.content_type not in allowed:
        raise HTTPException(400, "Разрешены только PDF, JPG и PNG")
    content = await file.read()
    if len(content) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, "Файл превышает допустимый размер")
    suffix = {"application/pdf":".pdf","image/jpeg":".jpg","image/png":".png"}[file.content_type]
    stored = f"{uuid.uuid4().hex}{suffix}"
    Path(settings.storage_dir, stored).write_bytes(content)
    doc = Document(title=title, original_name=file.filename or stored, stored_name=stored,
                   mime_type=file.content_type, size_bytes=len(content), entity_type=entity_type,
                   entity_id=entity_id, uploaded_by=user.id)
    db.add(doc); db.flush()
    db.add(AuditLog(user_id=user.id, action="upload", entity_type="document", entity_id=doc.id))
    db.commit()
    return {"id":doc.id,"title":doc.title,"filename":doc.original_name}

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
    docs = db.query(Document).order_by(Document.created_at.desc()).all()
    docs = [d for d in docs if document_is_accessible(db, d.entity_type, d.entity_id, user)]
    return [{"id": d.id, "title": d.title, "original_name": d.original_name, "entity_type": d.entity_type, "entity_id": d.entity_id, "created_at": d.created_at.isoformat()} for d in docs]


@app.get("/notifications")
def list_notifications(
    db: Session = Depends(get_db),
    user=Depends(require_permission("settings", "view")),
):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Уведомления безопасности доступны только администратору")
    items = (
        db.query(Notification)
        .filter(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(100)
        .all()
    )
    return [{
        "id": item.id,
        "title": item.title,
        "message": item.message,
        "category": item.category,
        "is_read": item.is_read,
        "created_at": item.created_at.isoformat(),
    } for item in items]


@app.post("/notifications/{notification_id}/read")
def mark_notification_read(
    notification_id: int,
    db: Session = Depends(get_db),
    user=Depends(require_permission("settings", "view")),
):
    if user.role.name != "Администратор":
        raise HTTPException(403, "Уведомления безопасности доступны только администратору")
    item = db.query(Notification).filter_by(id=notification_id, user_id=user.id).first()
    if not item:
        raise HTTPException(404, "Уведомление не найдено")
    item.is_read = True
    db.commit()
    return {"status": "ok"}
