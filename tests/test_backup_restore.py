import tempfile
import unittest
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base
from app.models import Organization, Vehicle, Driver, Document
from app.backup_restore import create_archive, inspect_archive, restore_archive


class BackupRestoreTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.temp = tempfile.TemporaryDirectory()
        self.storage = Path(self.temp.name)

    def tearDown(self):
        self.engine.dispose()
        self.temp.cleanup()

    def test_export_inspect_and_append_import(self):
        with self.Session() as source:
            org = Organization(name="Тестовая организация", inn="1234567890")
            source.add(org)
            source.flush()
            source.add(Vehicle(plate_number="А123АА", organization_id=org.id, vehicle_type="truck"))
            driver = Driver(full_name="Тестовый водитель", organization_id=None, created_by_user_id=7)
            source.add(driver)
            source.flush()
            self.storage.joinpath("driver.pdf").write_bytes(b"test document")
            source.add(Document(title="ВУ", original_name="driver.pdf", stored_name="driver.pdf",
                                mime_type="application/pdf", size_bytes=14, entity_type="driver",
                                entity_id=driver.id, uploaded_by=1))
            source.commit()
            archive = create_archive(source, self.storage)

        info = inspect_archive(archive)
        self.assertEqual(info["counts"]["organizations"], 1)
        self.assertEqual(info["counts"]["vehicles"], 1)
        self.assertEqual(info["counts"]["drivers"], 1)

        target_engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(target_engine)
        TargetSession = sessionmaker(bind=target_engine)
        try:
            with TargetSession() as target:
                existing_org = Organization(name="Другая организация")
                target.add(existing_org)
                target.flush()
                target.add(Driver(full_name="Уже существующий водитель", organization_id=existing_org.id, created_by_user_id=1))
                target.commit()
                result = restore_archive(target, archive, self.storage, user_id=1, mode="append")
                self.assertEqual(result["counts"]["organizations"], 1)
                self.assertEqual(target.query(Organization).count(), 2)
                self.assertEqual(target.query(Vehicle).count(), 1)
                imported_driver = target.query(Driver).filter_by(full_name="Тестовый водитель").one()
                self.assertEqual(imported_driver.created_by_user_id, 1)
                imported_doc = target.query(Document).one()
                self.assertEqual(imported_doc.entity_id, imported_driver.id)
                with self.assertRaises(ValueError):
                    restore_archive(target, archive, self.storage, user_id=1, mode="append")
                target.rollback()
        finally:
            target_engine.dispose()

    def test_replace_creates_backup_archive(self):
        with self.Session() as db:
            db.add(Organization(name="Старая организация"))
            db.commit()
            archive = create_archive(db, self.storage)
            db.add(Organization(name="Лишняя организация"))
            db.commit()
            restore_archive(db, archive, self.storage, user_id=1, mode="replace")
            self.assertEqual(db.query(Organization).count(), 1)
            backups = list((self.storage / "backups").glob("before_import_*.zip"))
            self.assertEqual(len(backups), 1)
            self.assertTrue(inspect_archive(backups[0].read_bytes()))


if __name__ == "__main__":
    unittest.main()
