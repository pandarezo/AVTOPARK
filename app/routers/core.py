from fastapi import APIRouter, Depends, HTTPException
import uuid
from sqlalchemy.orm import Session
from ..db import get_db
from ..models import Organization, Vehicle, VehicleType, VehicleMakeModel, VehicleStatus, Driver, DriverCard, Tachograph, SkziBlock, Notification, AuditLog, User
from ..schemas import OrganizationIn, OrganizationOut, VehicleTypeIn, VehicleTypeOut, VehicleIn, VehicleOut, DriverIn, DriverOut, CardIn, TachographIn, SkziBlockIn, SkziFailureIn, SkziResolveIn
from ..security import require_permission

router = APIRouter(tags=["Справочники"])


def scoped_to_user(query, user: User, organization_column):
    if user.role.name == "Администратор":
        return query
    if not user.organization_scope:
        return query.filter(False)
    return query.filter(organization_column.in_(user.organization_scope))


def check_driver_access(user: User, driver: Driver):
    if user.role.name == "Администратор":
        return
    if driver.organization_id is None:
        if driver.created_by_user_id != user.id:
            raise HTTPException(403, "Нет доступа к этому водителю")
    else:
        check_organization_access(user, driver.organization_id)


def check_organization_access(user: User, organization_id: int | None):
    if user.role.name == "Администратор":
        return
    if organization_id is None:
        return
    if organization_id not in (user.organization_scope or []):
        raise HTTPException(403, "Нет доступа к этому юридическому лицу")


@router.get("/organizations", response_model=list[OrganizationOut])
def organizations(db: Session = Depends(get_db), user: User = Depends(require_permission("organizations", "view"))):
    q = db.query(Organization)
    if user.role.name != "Администратор":
        q = q.filter(Organization.id.in_(user.organization_scope or []))
    return q.order_by(Organization.name).all()


DEFAULT_VEHICLE_TYPES = {
    "truck": "Грузовой",
    "tractor": "Тягач",
    "car": "Легковой",
    "van": "Газель / фургон",
    "milk_tanker": "Молоковоз",
    "excavator": "Экскаватор",
    "bus": "Автобус",
    "trailer": "Прицеп",
    "other": "Другое",
}


def ensure_vehicle_type_defaults(db: Session):
    for code, name in DEFAULT_VEHICLE_TYPES.items():
        if not db.query(VehicleType).filter_by(code=code).first():
            db.add(VehicleType(code=code, name=name))
    db.commit()

DEFAULT_VEHICLE_STATUSES = ("Активен", "Продан", "Списан")


def ensure_vehicle_status_defaults(db: Session):
    # Заполняем стартовый набор только один раз: пользователь может переименовывать статусы.
    if db.query(VehicleStatus).count() == 0:
        for name in DEFAULT_VEHICLE_STATUSES:
            db.add(VehicleStatus(name=name, is_default=(name == "Активен")))
        db.commit()


@router.get("/vehicle-statuses")
def list_vehicle_statuses(db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "view"))):
    ensure_vehicle_status_defaults(db)
    return [{"id": item.id, "name": item.name, "is_default": item.is_default} for item in db.query(VehicleStatus).order_by(VehicleStatus.name).all()]


@router.post("/vehicle-statuses")
def add_vehicle_status(data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "create"))):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите название статуса автомобиля")
    if db.query(VehicleStatus).filter(VehicleStatus.name.ilike(name)).first():
        raise HTTPException(409, "Такой статус автомобиля уже существует")
    obj = VehicleStatus(name=name)
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="vehicle_status", entity_id=obj.id, details={"name": name}))
    db.commit()
    db.refresh(obj)
    return {"id": obj.id, "name": obj.name, "is_default": obj.is_default}


@router.put("/vehicle-statuses/{item_id}")
def update_vehicle_status(item_id: int, data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "update"))):
    obj = db.get(VehicleStatus, item_id)
    if not obj:
        raise HTTPException(404, "Статус автомобиля не найден")
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите название статуса автомобиля")
    duplicate = db.query(VehicleStatus).filter(VehicleStatus.name.ilike(name), VehicleStatus.id != item_id).first()
    if duplicate:
        raise HTTPException(409, "Такой статус автомобиля уже существует")
    old_name = obj.name
    obj.name = name
    db.query(Vehicle).filter(Vehicle.status == old_name).update({Vehicle.status: name}, synchronize_session=False)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="vehicle_status", entity_id=obj.id, details={"old_name": old_name, "name": name}))
    db.commit()
    db.refresh(obj)
    return {"id": obj.id, "name": obj.name}


@router.get("/vehicle-makes")
def list_vehicle_makes(db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "view"))):
    # Подхватываем ранее введённые вручную значения, чтобы они появились в справочнике.
    existing_names = {item.name.casefold() for item in db.query(VehicleMakeModel).all()}
    legacy_names = db.query(Vehicle.make_model).filter(Vehicle.make_model.is_not(None), Vehicle.make_model != "").distinct().all()
    for (legacy_name,) in legacy_names:
        name = legacy_name.strip()
        if name and name.casefold() not in existing_names:
            db.add(VehicleMakeModel(name=name))
            existing_names.add(name.casefold())
    db.commit()
    return [{"id": item.id, "name": item.name} for item in db.query(VehicleMakeModel).order_by(VehicleMakeModel.name).all()]


@router.post("/vehicle-makes")
def add_vehicle_make(data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "create"))):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите марку и модель автомобиля")
    existing = db.query(VehicleMakeModel).filter(VehicleMakeModel.name.ilike(name)).first()
    if existing:
        raise HTTPException(409, "Такая марка/модель уже существует")
    obj = VehicleMakeModel(name=name)
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="vehicle_make", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return {"id": obj.id, "name": obj.name}


@router.put("/vehicle-makes/{item_id}")
def update_vehicle_make(item_id: int, data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "update"))):
    obj = db.get(VehicleMakeModel, item_id)
    if not obj:
        raise HTTPException(404, "Марка/модель не найдена")
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите марку и модель автомобиля")
    duplicate = db.query(VehicleMakeModel).filter(VehicleMakeModel.name.ilike(name), VehicleMakeModel.id != item_id).first()
    if duplicate:
        raise HTTPException(409, "Такая марка/модель уже существует")
    old_name = obj.name
    obj.name = name
    # Синхронизируем ранее введённые автомобили с переименованной записью справочника.
    # Марка/модель — общий справочник. Обновляем все автомобили,
    # использующие старое название, независимо от организации, чтобы старое
    # значение не появлялось снова при синхронизации legacy-значений.
    vehicle_query = db.query(Vehicle).filter(Vehicle.make_model == old_name)
    vehicle_query.update({Vehicle.make_model: name}, synchronize_session=False)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="vehicle_make", entity_id=obj.id, details={"old_name": old_name, "name": name}))
    db.commit()
    db.refresh(obj)
    return {"id": obj.id, "name": obj.name}


@router.get("/vehicle-types", response_model=list[VehicleTypeOut])
def list_vehicle_types(db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "view"))):
    ensure_vehicle_type_defaults(db)
    return db.query(VehicleType).order_by(VehicleType.name).all()


@router.post("/vehicle-types", response_model=VehicleTypeOut)
def add_vehicle_type(data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "create"))):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите название типа транспортного средства")
    if db.query(VehicleType).filter(VehicleType.name.ilike(name)).first():
        raise HTTPException(409, "Такой тип транспортного средства уже существует")
    obj = VehicleType(code="custom_" + uuid.uuid4().hex[:12], name=name)
    db.add(obj)
    db.add(AuditLog(user_id=user.id, action="create", entity_type="vehicle_type", details={"name": name}))
    db.commit()
    db.refresh(obj)
    return obj


@router.put("/vehicle-types/{code}", response_model=VehicleTypeOut)
def update_vehicle_type(code: str, data: VehicleTypeIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "update"))):
    obj = db.query(VehicleType).filter_by(code=code).first()
    if not obj:
        raise HTTPException(404, "Тип транспортного средства не найден")
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите название типа транспортного средства")
    duplicate = db.query(VehicleType).filter(VehicleType.name.ilike(name), VehicleType.code != code).first()
    if duplicate:
        raise HTTPException(409, "Такой тип транспортного средства уже существует")
    obj.name = name
    db.add(AuditLog(user_id=user.id, action="update", entity_type="vehicle_type", details={"code": code, "name": name}))
    db.commit()
    db.refresh(obj)
    return obj


@router.post("/organizations", response_model=OrganizationOut)
def add_organization(data: OrganizationIn, db: Session = Depends(get_db), user: User = Depends(require_permission("organizations", "create"))):
    obj = Organization(**data.model_dump())
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="organization", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj



@router.post("/organizations/quick", response_model=OrganizationOut)
def add_quick_organization(data: OrganizationIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "create"))):
    name = data.name.strip()
    if not name:
        raise HTTPException(400, "Введите название организации")
    existing = db.query(Organization).filter(Organization.name.ilike(name)).first()
    if existing:
        raise HTTPException(409, "Организация с таким названием уже существует")
    obj = Organization(name=name, inn=data.inn, note=data.note)
    db.add(obj)
    db.flush()
    if user.role.name != "Администратор":
        scope = list(user.organization_scope or [])
        scope.append(obj.id)
        user.organization_scope = scope
    db.add(AuditLog(user_id=user.id, action="create", entity_type="organization", entity_id=obj.id, details={"source": "vehicle_card"}))
    db.commit()
    db.refresh(obj)
    return obj


@router.put("/organizations/{item_id}", response_model=OrganizationOut)
def update_organization(item_id: int, data: OrganizationIn, db: Session = Depends(get_db), user: User = Depends(require_permission("organizations", "update"))):
    obj = db.get(Organization, item_id)
    if not obj:
        raise HTTPException(404, "Организация не найдена")
    if user.role.name != "Администратор" and item_id not in (user.organization_scope or []):
        raise HTTPException(403, "Нет доступа к этой организации")
    for key, value in data.model_dump().items():
        setattr(obj, key, value)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="organization", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj


@router.put("/drivers/{item_id}", response_model=DriverOut)
def update_driver(item_id: int, data: DriverIn, db: Session = Depends(get_db), user: User = Depends(require_permission("drivers", "update"))):
    obj = db.get(Driver, item_id)
    if not obj:
        raise HTTPException(404, "Водитель не найден")
    check_driver_access(user, obj)
    driver_data = data.model_dump()
    driver_data["organization_id"] = None
    for key, value in driver_data.items():
        setattr(obj, key, value)
    if obj.organization_id is None:
        obj.created_by_user_id = user.id
    db.add(AuditLog(user_id=user.id, action="update", entity_type="driver", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj


@router.put("/vehicles/{item_id}", response_model=VehicleOut)
def update_vehicle(item_id: int, data: VehicleIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "update"))):
    obj = db.get(Vehicle, item_id)
    if not obj:
        raise HTTPException(404, "Автомобиль не найден")
    check_organization_access(user, obj.organization_id)
    if data.organization_id is None and user.role.name != "Администратор":
        raise HTTPException(400, "Для вашей роли необходимо выбрать организацию")
    if data.organization_id is not None:
        check_organization_access(user, data.organization_id)
        if not db.get(Organization, data.organization_id):
            raise HTTPException(400, "Организация не найдена")
    ensure_vehicle_type_defaults(db)
    ensure_vehicle_status_defaults(db)
    allowed_types = {item.code for item in db.query(VehicleType).all()}
    if data.vehicle_type is not None and data.vehicle_type not in allowed_types:
        raise HTTPException(400, "Неизвестный тип транспортного средства")
    allowed_statuses = {item.name for item in db.query(VehicleStatus).all()}
    if data.status not in allowed_statuses:
        raise HTTPException(400, "Неизвестный статус автомобиля")
    for key, value in data.model_dump().items():
        setattr(obj, key, value)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="vehicle", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj

@router.get("/vehicles", response_model=list[VehicleOut])
def vehicles(db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "view"))):
    q = scoped_to_user(db.query(Vehicle), user, Vehicle.organization_id)
    return q.order_by(Vehicle.plate_number).all()


@router.post("/vehicles", response_model=VehicleOut)
def add_vehicle(data: VehicleIn, db: Session = Depends(get_db), user: User = Depends(require_permission("vehicles", "create"))):
    if data.organization_id is None and user.role.name != "Администратор":
        raise HTTPException(400, "Для вашей роли необходимо выбрать организацию")
    if data.organization_id is not None:
        check_organization_access(user, data.organization_id)
        if not db.get(Organization, data.organization_id):
            raise HTTPException(400, "Организация не найдена")
    ensure_vehicle_type_defaults(db)
    ensure_vehicle_status_defaults(db)
    allowed_types = {item.code for item in db.query(VehicleType).all()}
    if data.vehicle_type is not None and data.vehicle_type not in allowed_types:
        raise HTTPException(400, "Неизвестный тип транспортного средства")
    allowed_statuses = {item.name for item in db.query(VehicleStatus).all()}
    if data.status not in allowed_statuses:
        raise HTTPException(400, "Неизвестный статус автомобиля")
    obj = Vehicle(**data.model_dump())
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="vehicle", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj


@router.get("/drivers", response_model=list[DriverOut])
def drivers(db: Session = Depends(get_db), user: User = Depends(require_permission("drivers", "view"))):
    q = db.query(Driver)
    if user.role.name != "Администратор":
        q = q.filter((Driver.organization_id.in_(user.organization_scope or [])) | ((Driver.organization_id.is_(None)) & (Driver.created_by_user_id == user.id)))
    return q.order_by(Driver.full_name).all()


@router.post("/drivers", response_model=DriverOut)
def add_driver(data: DriverIn, db: Session = Depends(get_db), user: User = Depends(require_permission("drivers", "create"))):
    # Водители не закрепляются за организациями; область видимости определяется создавшим пользователем.
    driver_data = data.model_dump()
    driver_data["organization_id"] = None
    obj = Driver(**driver_data, created_by_user_id=user.id)
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="driver", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj


@router.post("/cards")
def add_card(data: CardIn, db: Session = Depends(get_db), user: User = Depends(require_permission("cards", "create"))):
    driver = db.get(Driver, data.driver_id)
    if not driver:
        raise HTTPException(400, "Водитель не найден")
    check_driver_access(user, driver)
    obj = DriverCard(**data.model_dump())
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="driver_card", entity_id=obj.id))
    db.commit()
    return {"id": obj.id, "status": "created"}


@router.post("/tachographs")
def add_tachograph(data: TachographIn, db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs", "create"))):
    vehicle = db.get(Vehicle, data.vehicle_id) if data.vehicle_id else None
    if data.vehicle_id and not vehicle:
        raise HTTPException(400, "Автомобиль не найден")
    if user.role.name != "Администратор" and not vehicle:
        raise HTTPException(400, "Для тахографа необходимо выбрать автомобиль")
    if vehicle:
        check_organization_access(user, vehicle.organization_id)
    obj = Tachograph(**data.model_dump())
    db.add(obj)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="tachograph", entity_id=obj.id))
    db.commit()
    return {"id": obj.id, "status": "created"}



@router.put("/cards/{item_id}")
def update_card(item_id: int, data: CardIn, db: Session = Depends(get_db), user: User = Depends(require_permission("cards", "update"))):
    obj = db.get(DriverCard, item_id)
    if not obj:
        raise HTTPException(404, "Карта водителя не найдена")
    old_driver = db.get(Driver, obj.driver_id)
    new_driver = db.get(Driver, data.driver_id)
    if not new_driver:
        raise HTTPException(400, "Водитель не найден")
    if old_driver:
        check_driver_access(user, old_driver)
    check_driver_access(user, new_driver)
    for key, value in data.model_dump().items():
        setattr(obj, key, value)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="driver_card", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj


@router.put("/tachographs/{item_id}")
def update_tachograph(item_id: int, data: TachographIn, db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs", "update"))):
    obj = db.get(Tachograph, item_id)
    if not obj:
        raise HTTPException(404, "Тахограф не найден")
    old_vehicle = db.get(Vehicle, obj.vehicle_id) if obj.vehicle_id else None
    new_vehicle = db.get(Vehicle, data.vehicle_id) if data.vehicle_id else None
    if data.vehicle_id and not new_vehicle:
        raise HTTPException(400, "Автомобиль не найден")
    if user.role.name != "Администратор" and not new_vehicle:
        raise HTTPException(400, "Для тахографа необходимо выбрать автомобиль")
    if old_vehicle:
        check_organization_access(user, old_vehicle.organization_id)
    if new_vehicle:
        check_organization_access(user, new_vehicle.organization_id)
    for key, value in data.model_dump().items():
        setattr(obj, key, value)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="tachograph", entity_id=obj.id))
    db.commit()
    db.refresh(obj)
    return obj

@router.get("/cards")
def cards(db: Session = Depends(get_db), user: User = Depends(require_permission("cards", "view"))):
    q = db.query(DriverCard).join(Driver, Driver.id == DriverCard.driver_id)
    if user.role.name != "Администратор":
        q = q.filter((Driver.organization_id.in_(user.organization_scope or [])) | ((Driver.organization_id.is_(None)) & (Driver.created_by_user_id == user.id)))
    return q.order_by(DriverCard.expires_at).all()


@router.get("/tachographs")
def tachographs(db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs", "view"))):
    q = db.query(Tachograph).outerjoin(Vehicle, Vehicle.id == Tachograph.vehicle_id)
    if user.role.name != "Администратор":
        if not user.organization_scope:
            return []
        q = q.filter(Vehicle.organization_id.in_(user.organization_scope))
    return q.order_by(Tachograph.calibration_due).all()


def check_tachograph_access(db: Session, user: User, tachograph_id: int):
    tachograph = db.get(Tachograph, tachograph_id)
    if not tachograph:
        raise HTTPException(404, "Тахограф не найден")
    vehicle = db.get(Vehicle, tachograph.vehicle_id) if tachograph.vehicle_id else None
    if user.role.name != "Администратор":
        if not vehicle:
            raise HTTPException(403, "У тахографа не указан автомобиль")
        check_organization_access(user, vehicle.organization_id)
    return tachograph


def check_skzi_access(db: Session, user: User, block: SkziBlock):
    check_tachograph_access(db, user, block.tachograph_id)


@router.get("/skzi")
def skzi_blocks(db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs", "view"))):
    q = db.query(SkziBlock).join(Tachograph, Tachograph.id == SkziBlock.tachograph_id).outerjoin(
        Vehicle, Vehicle.id == Tachograph.vehicle_id
    )
    if user.role.name != "Администратор":
        if not user.organization_scope:
            return []
        q = q.filter(Vehicle.organization_id.in_(user.organization_scope))
    return q.order_by(SkziBlock.expires_at).all()


@router.post("/skzi")
def add_skzi_block(data: SkziBlockIn, db: Session = Depends(get_db), user: User = Depends(require_permission("tachographs", "create"))):
    check_tachograph_access(db, user, data.tachograph_id)
    block = SkziBlock(**data.model_dump())
    db.add(block)
    db.flush()
    db.add(AuditLog(user_id=user.id, action="create", entity_type="skzi_block", entity_id=block.id))
    db.commit()
    return {"id": block.id, "status": "created"}



@router.put("/skzi/{block_id}")
def update_skzi_block(block_id: int, data: SkziBlockIn, db: Session = Depends(get_db),
                      user: User = Depends(require_permission("tachographs", "update"))):
    block = db.get(SkziBlock, block_id)
    if not block:
        raise HTTPException(404, "Блок СКЗИ не найден")
    check_skzi_access(db, user, block)
    check_tachograph_access(db, user, data.tachograph_id)
    for key, value in data.model_dump().items():
        setattr(block, key, value)
    db.add(AuditLog(user_id=user.id, action="update", entity_type="skzi_block", entity_id=block.id))
    db.commit()
    db.refresh(block)
    return {"id": block.id, "status": block.status}


@router.post("/skzi/{block_id}/failure")
def report_skzi_failure(
    block_id: int,
    data: SkziFailureIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("tachographs", "update")),
):
    block = db.get(SkziBlock, block_id)
    if not block:
        raise HTTPException(404, "Блок СКЗИ не найден")
    check_skzi_access(db, user, block)
    if block.status != "active":
        raise HTTPException(400, "Неисправность можно зарегистрировать только для активного блока")
    block.status = "faulty"
    block.failure_date = data.failure_date
    block.failure_reason = data.failure_reason.strip()
    admins = db.query(User).join(User.role).filter(
        User.is_active.is_(True), User.role.has(name="Администратор")
    ).all()
    for admin in admins:
        db.add(Notification(
            user_id=admin.id,
            title="Неисправность блока СКЗИ",
            message=f"Блок СКЗИ {block.serial_number}: {block.failure_reason}",
            category="maintenance",
        ))
    db.add(AuditLog(user_id=user.id, action="report_failure", entity_type="skzi_block", entity_id=block.id))
    db.commit()
    return {"id": block.id, "status": block.status}


@router.post("/skzi/{block_id}/resolve")
def resolve_skzi_issue(
    block_id: int,
    data: SkziResolveIn,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("tachographs", "update")),
):
    block = db.get(SkziBlock, block_id)
    if not block:
        raise HTTPException(404, "Блок СКЗИ не найден")
    check_skzi_access(db, user, block)
    if block.status != "faulty":
        raise HTTPException(400, "У блока нет открытой неисправности")
    block.status = "replaced" if data.replaced else "resolved"
    block.resolved_at = date.today()
    block.resolution_note = data.resolution_note.strip()
    db.add(AuditLog(user_id=user.id, action="resolve_failure", entity_type="skzi_block", entity_id=block.id))
    db.commit()
    return {"id": block.id, "status": block.status, "resolved_at": block.resolved_at.isoformat()}
