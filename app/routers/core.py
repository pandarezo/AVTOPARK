from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from ..db import get_db
from ..models import Organization, Vehicle, Driver, DriverCard, Tachograph, AuditLog, User
from ..schemas import OrganizationIn, OrganizationOut, VehicleIn, VehicleOut, DriverIn, DriverOut, CardIn, TachographIn
from ..security import current_user, require_permission

router = APIRouter(tags=["Справочники"])

@router.get("/organizations", response_model=list[OrganizationOut])
def organizations(db: Session = Depends(get_db), user: User = Depends(require_permission("organizations","view"))):
    return db.query(Organization).order_by(Organization.name).all()

@router.post("/organizations", response_model=OrganizationOut)
def add_organization(data: OrganizationIn, db: Session = Depends(get_db), user: User = Depends(require_permission("organizations","create"))):
    obj = Organization(**data.model_dump()); db.add(obj); db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="organization", entity_id=obj.id))
    db.commit(); db.refresh(obj); return obj

@router.get("/vehicles", response_model=list[VehicleOut])
def vehicles(db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles","view"))):
    q = db.query(Vehicle)
    if user.role.name != "Администратор" and user.organization_scope:
        q = q.filter(Vehicle.organization_id.in_(user.organization_scope))
    return q.order_by(Vehicle.plate_number).all()

@router.post("/vehicles", response_model=VehicleOut)
def add_vehicle(data: VehicleIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles","create"))):
    if user.role.name != "Администратор" and user.organization_scope and data.organization_id not in user.organization_scope:
        raise HTTPException(403, "Нет доступа к этому юридическому лицу")
    if not db.get(Organization, data.organization_id):
        raise HTTPException(400, "Организация не найдена")
    obj = Vehicle(**data.model_dump()); db.add(obj); db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="vehicle", entity_id=obj.id))
    db.commit(); db.refresh(obj); return obj

@router.get("/drivers", response_model=list[DriverOut])
def drivers(db: Session = Depends(get_db), user: User = Depends(require_permission("drivers","view"))):
    return db.query(Driver).order_by(Driver.full_name).all()

@router.post("/drivers", response_model=DriverOut)
def add_driver(data: DriverIn, db: Session = Depends(get_db), user: User = Depends(require_permission("drivers","create"))):
    obj = Driver(**data.model_dump()); db.add(obj); db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="driver", entity_id=obj.id))
    db.commit(); db.refresh(obj); return obj

@router.post("/cards")
def add_card(data: CardIn, db: Session = Depends(get_db), user: User = Depends(require_permission("cards","create"))):
    if not db.get(Driver, data.driver_id): raise HTTPException(400, "Водитель не найден")
    obj = DriverCard(**data.model_dump()); db.add(obj); db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="driver_card", entity_id=obj.id))
    db.commit(); return {"id": obj.id, "status": "created"}

@router.post("/tachographs")
def add_tachograph(data: TachographIn, db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs","create"))):
    if data.vehicle_id and not db.get(Vehicle, data.vehicle_id): raise HTTPException(400, "Автомобиль не найден")
    obj = Tachograph(**data.model_dump()); db.add(obj); db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="tachograph", entity_id=obj.id))
    db.commit(); return {"id": obj.id, "status": "created"}

@router.get("/cards")
def cards(db: Session = Depends(get_db), user: User = Depends(require_permission("cards","view"))):
    return db.query(DriverCard).order_by(DriverCard.expires_at).all()

@router.get("/tachographs")
def tachographs(db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs","view"))):
    return db.query(Tachograph).order_by(Tachograph.calibration_due).all()
