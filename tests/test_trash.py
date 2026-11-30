import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import Base, settings
from app.models import (
    Role, User, Organization, Vehicle, Driver, DriverCard, Tachograph,
    SkziBlock, Document, TrashItem
)
from app.routers.trash import move_to_trash, restore_trash, permanently_delete, list_trash


class TrashTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.temp = tempfile.TemporaryDirectory()
        self.storage = Path(self.temp.name)
        self.old_storage = settings.storage_dir
        settings.storage_dir = str(self.storage)
        self.db = self.Session()
        role = Role(name="Администратор", is_system=True, permissions={"*": ["view", "create", "update", "delete"]})
        self.db.add(role)
        self.db.flush()
        self.user = User(login="trash-admin", full_name="Администратор", password_hash="x", role_id=role.id)
        self.db.add(self.user)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        settings.storage_dir = self.old_storage
        self.temp.cleanup()

    def test_driver_and_related_documents_restore_as_one_batch(self):
        org = Organization(name="Тестовая организация")
        self.db.add(org)
        self.db.flush()
        driver = Driver(full_name="Тестовый водитель", organization_id=org.id, created_by_user_id=self.user.id)
        self.db.add(driver)
        self.db.flush()
        card = DriverCard(driver_id=driver.id, card_number="CARD-001")
        self.db.add(card)
        self.db.flush()
        scan = self.storage / "license.pdf"
        scan.write_bytes(b"test scan")
        document = Document(title="ВУ", original_name="license.pdf", stored_name="license.pdf",
                            mime_type="application/pdf", size_bytes=9, entity_type="driver",
                            entity_id=driver.id, uploaded_by=self.user.id)
        self.db.add(document)
        self.db.commit()

        result = move_to_trash("driver", driver.id, self.db, self.user)
        self.assertEqual(result["items"], 3)
        self.assertIsNone(self.db.get(Driver, driver.id))
        self.assertIsNone(self.db.get(DriverCard, card.id))
        self.assertIsNone(self.db.get(Document, document.id))
        self.assertTrue(scan.exists())

        restored = restore_trash(result["batch_id"], self.db, self.user)
        self.assertEqual(restored["items"], 3)
        self.assertIsNotNone(self.db.get(Driver, driver.id))
        self.assertIsNotNone(self.db.get(DriverCard, card.id))
        self.assertIsNotNone(self.db.get(Document, document.id))
        self.assertTrue(scan.exists())

    def test_vehicle_deletion_includes_tachograph_skzi_and_documents(self):
        org = Organization(name="Организация ТС")
        self.db.add(org)
        self.db.flush()
        vehicle = Vehicle(plate_number="А111АА", organization_id=org.id, vehicle_type="truck")
        self.db.add(vehicle)
        self.db.flush()
        tach = Tachograph(serial_number="TACH-001", vehicle_id=vehicle.id)
        self.db.add(tach)
        self.db.flush()
        block = SkziBlock(tachograph_id=tach.id, serial_number="SKZI-001")
        self.db.add(block)
        self.db.flush()
        self.db.add(Document(title="СТС", original_name="sts.pdf", stored_name="sts.pdf",
                             mime_type="application/pdf", size_bytes=1, entity_type="vehicle",
                             entity_id=vehicle.id, uploaded_by=self.user.id))
        self.db.commit()

        result = move_to_trash("vehicle", vehicle.id, self.db, self.user)
        self.assertEqual(result["items"], 4)
        self.assertIsNone(self.db.get(Vehicle, vehicle.id))
        self.assertIsNone(self.db.get(Tachograph, tach.id))
        self.assertIsNone(self.db.get(SkziBlock, block.id))
        restore_trash(result["batch_id"], self.db, self.user)
        self.assertIsNotNone(self.db.get(Vehicle, vehicle.id))
        self.assertIsNotNone(self.db.get(Tachograph, tach.id))
        self.assertIsNotNone(self.db.get(SkziBlock, block.id))

    def test_driver_without_documents_restores_with_related_card(self):
        org = Organization(name="Организация без документов")
        self.db.add(org)
        self.db.flush()
        driver = Driver(full_name="Водитель без документов", organization_id=org.id, created_by_user_id=self.user.id)
        self.db.add(driver)
        self.db.flush()
        card = DriverCard(driver_id=driver.id, card_number="CARD-NODOC-001")
        self.db.add(card)
        self.db.commit()

        result = move_to_trash("driver", driver.id, self.db, self.user)
        self.assertEqual(result["items"], 2)
        restored = restore_trash(result["batch_id"], self.db, self.user)
        self.assertEqual(restored["items"], 2)
        self.assertIsNotNone(self.db.get(Driver, driver.id))
        self.assertIsNotNone(self.db.get(DriverCard, card.id))
        self.assertEqual(self.db.query(TrashItem).filter_by(batch_id=result["batch_id"]).count(), 0)

    def test_restore_unique_conflict_keeps_entire_batch_in_trash(self):
        org = Organization(name="Организация конфликта")
        self.db.add(org)
        self.db.flush()
        driver = Driver(full_name="Водитель с конфликтом", organization_id=org.id, created_by_user_id=self.user.id)
        self.db.add(driver)
        self.db.flush()
        card = DriverCard(driver_id=driver.id, card_number="CARD-CONFLICT-001")
        self.db.add(card)
        self.db.commit()

        result = move_to_trash("driver", driver.id, self.db, self.user)
        replacement_driver = Driver(id=driver.id + 100, full_name="Другой водитель", organization_id=org.id, created_by_user_id=self.user.id)
        self.db.add(replacement_driver)
        self.db.flush()
        self.db.add(DriverCard(id=card.id + 100, driver_id=replacement_driver.id, card_number="CARD-CONFLICT-001"))
        self.db.commit()

        with self.assertRaises(HTTPException) as error:
            restore_trash(result["batch_id"], self.db, self.user)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("номер карты", error.exception.detail)
        self.assertEqual(self.db.query(TrashItem).filter_by(batch_id=result["batch_id"]).count(), 2)
        self.assertIsNone(self.db.get(Driver, driver.id))
        self.assertIsNotNone(self.db.get(Driver, replacement_driver.id))

    def test_organization_with_linked_records_cannot_be_deleted(self):
        org = Organization(name="Связанная организация")
        self.db.add(org)
        self.db.flush()
        self.db.add(Driver(full_name="Связанный водитель", organization_id=org.id, created_by_user_id=self.user.id))
        self.db.commit()
        with self.assertRaises(HTTPException) as error:
            move_to_trash("organization", org.id, self.db, self.user)
        self.assertEqual(error.exception.status_code, 409)
        self.assertIsNotNone(self.db.get(Organization, org.id))

    def test_permanent_delete_removes_document_file(self):
        scan = self.storage / "old.pdf"
        scan.write_bytes(b"old")
        doc = Document(title="Архив", original_name="old.pdf", stored_name="old.pdf",
                       mime_type="application/pdf", size_bytes=3, entity_type="driver",
                       entity_id=99, uploaded_by=self.user.id)
        self.db.add(doc)
        self.db.commit()
        result = move_to_trash("document", doc.id, self.db, self.user)
        self.assertTrue(scan.exists())
        permanently_delete(result["batch_id"], self.db, self.user)
        self.assertFalse(scan.exists())
        self.assertEqual(self.db.query(TrashItem).count(), 0)


if __name__ == "__main__":
    unittest.main()
