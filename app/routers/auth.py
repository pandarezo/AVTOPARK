from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from ..db import get_db
from ..models import User, LoginSecurity, Notification
from ..security import verify_password, create_access_token
from ..schemas import LoginOut

router = APIRouter(prefix="/auth", tags=["Авторизация"])

@router.post("/token", response_model=LoginOut)
def login(
    request: Request,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    login_name = form.username.strip()
    ip_address = request.client.host if request.client else "unknown"
    now = datetime.utcnow()

    security = (
        db.query(LoginSecurity)
        .filter_by(login=login_name.lower())
        .with_for_update()
        .first()
    )

    if security and security.locked_until and security.locked_until > now:
        seconds = max(1, int((security.locked_until - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail=f"Слишком много неверных попыток. Повторите вход через {seconds // 60 + 1} мин."
        )

    if security and now - security.window_started_at >= timedelta(minutes=30):
        security.failed_attempts = 0
        security.window_started_at = now
        security.locked_until = None
        security.notification_sent = False

    user = db.query(User).filter(User.login == login_name).first()
    if not user or not user.is_active or not verify_password(form.password, user.password_hash):
        if not security:
            security = LoginSecurity(
                login=login_name.lower(),
                ip_address=ip_address,
                failed_attempts=0,
                window_started_at=now,
            )
            db.add(security)
            db.flush()

        security.ip_address = ip_address
        security.failed_attempts += 1

        if security.failed_attempts >= 3 and not security.notification_sent:
            admins = (
                db.query(User)
                .join(User.role)
                .filter(User.is_active.is_(True), User.role.has(name="Администратор"))
                .all()
            )
            for admin in admins:
                db.add(Notification(
                    user_id=admin.id,
                    title="Подозрительные попытки входа",
                    message=(
                        f"Зафиксировано {security.failed_attempts} неверных попытки входа "
                        f"для логина «{login_name}» с IP-адреса {ip_address}."
                    ),
                    category="security",
                ))
            security.notification_sent = True

        if security.failed_attempts >= 5:
            security.locked_until = now + timedelta(minutes=30)

        db.commit()
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    if security:
        security.failed_attempts = 0
        security.window_started_at = now
        security.locked_until = None
        security.notification_sent = False
        db.commit()

    return LoginOut(access_token=create_access_token(user.id))
