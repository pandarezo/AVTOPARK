from datetime import date
from pydantic import BaseModel, ConfigDict

class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"

class OrganizationIn(BaseModel):
    name: str
    inn: str | None = None
    note: str | None = None

class OrganizationOut(OrganizationIn):
    id: int
    is_active: bool
    model_config = ConfigDict(from_attributes=True)

class VehicleTypeIn(BaseModel):
    name: str

class VehicleTypeOut(BaseModel):
    code: str
    name: str
    model_config = ConfigDict(from_attributes=True)

class VehicleIn(BaseModel):
    plate_number: str
    make_model: str | None = None
    vehicle_type: str | None = None
    vin: str | None = None
    sts_series: str | None = None
    sts_number: str | None = None
    manufacture_year: int | None = None
    status: str = "Активен"
    organization_id: int | None = None
    note: str | None = None

class VehicleOut(VehicleIn):
    id: int
    is_active: bool
    model_config = ConfigDict(from_attributes=True)

class DriverIn(BaseModel):
    full_name: str
    phone: str | None = None
    license_number: str | None = None
    license_series: str | None = None
    license_expires_at: date | None = None
    organization_id: int | None = None
    note: str | None = None

class DriverOut(DriverIn):
    id: int
    is_active: bool
    model_config = ConfigDict(from_attributes=True)

class CardIn(BaseModel):
    driver_id: int
    card_number: str
    issued_at: date | None = None
    expires_at: date | None = None

class TachographIn(BaseModel):
    serial_number: str
    model: str | None = None
    calibration_due: date | None = None
    vehicle_id: int | None = None


class SkziBlockIn(BaseModel):
    tachograph_id: int
    serial_number: str
    installed_at: date | None = None
    expires_at: date | None = None


class SkziFailureIn(BaseModel):
    failure_date: date
    failure_reason: str


class SkziResolveIn(BaseModel):
    resolution_note: str
    replaced: bool = False
