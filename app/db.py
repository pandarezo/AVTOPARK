from pydantic_settings import BaseSettings
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

class Settings(BaseSettings):
    database_url: str = "sqlite:///./dev.db"
    jwt_secret: str = "development-only-change-me"
    access_token_minutes: int = 480
    bootstrap_admin_login: str = "admin"
    bootstrap_admin_password: str = "ChangeMe-Immediately-123!"
    storage_dir: str = "./storage"
    max_upload_mb: int = 20

    class Config:
        env_file = ".env"

settings = Settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

class Base(DeclarativeBase):
    pass

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
