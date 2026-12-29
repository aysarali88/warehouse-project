import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook
from sqlalchemy.orm import close_all_sessions

TEST_DB_PATH = Path(tempfile.gettempdir()) / f"warehouse-mr-import-auth-{os.getpid()}.db"
try:
    TEST_DB_PATH.unlink()
except FileNotFoundError:
    pass

os.environ["FTTH_DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH}"
os.environ["SR_DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH}"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH}"
os.environ["SESSION_SECRET"] = "isolated-mr-import-test-session-secret-32chars"

import main
from database import SessionLocal
from models import (
    AppUser,
    AuditLog,
    IssueOrder,
    MaterialRequisition,
    Product,
    StockBalance,
    StockMovement,
    TechnicianBalance,
    Warehouse,
)


class MaterialRequisitionExcelWarehouseAuthorizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if main.engine.dialect.name != "sqlite" or str(main.engine.url.database) != str(TEST_DB_PATH):
            raise RuntimeError("Tests must use their isolated SQLite database, never a production database.")

    @classmethod
    def tearDownClass(cls):
        close_all_sessions()
        main.engine.dispose()
        try:
            TEST_DB_PATH.unlink()
        except FileNotFoundError:
            pass

    def setUp(self):
        self.db = SessionLocal()
        self.test_key = self.id().rsplit(".", 1)[-1]
        self.tripoli = Warehouse(program="FTTH", name=f"Tripoli {self.test_key}")
        self.misurata = Warehouse(program="FTTH", name=f"Misurata {self.test_key}")
        self.freezone = Warehouse(program="FTTH", name=f"Misurata Free Zone {self.test_key}")
        self.damage = Warehouse(
            program="FTTH",
            name=f"Damage {self.test_key}",
            status=main.VIRTUAL_DAMAGE_WAREHOUSE_STATUS,
        )
        self.product = Product(
            program="FTTH",
            sku=f"MR-AUTH-{self.test_key}",
            part_number=f"MR-AUTH-{self.test_key}",
            name="Authorization test material",
            item_detail="Authorization test material",
            status="active",
        )
        self.db.add_all([self.tripoli, self.misurata, self.freezone, self.damage, self.product])
        self.db.flush()
        self.db.add_all([
            StockBalance(program="FTTH", warehouse_id=self.tripoli.id, product_id=self.product.id, quantity=10),
            StockBalance(program="FTTH", warehouse_id=self.misurata.id, product_id=self.product.id, quantity=10),
        ])
        self.db.commit()
        self.request = SimpleNamespace(state=SimpleNamespace(current_user=SimpleNamespace(
            role="Warehouse Manager",
            name="Tripoli manager",
            username="tripoli-manager",
            warehouse_name="Tripoli",
        )))

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def make_sheet(self, warehouse_name):
        sheet = Workbook().active
        sheet.append(["Warehouse name", warehouse_name])
        sheet.append(["Part #", "Model", "Description", "Quantity", "UOM"])
        sheet.append([self.product.sku, self.product.sku, self.product.name, 2, "PCS"])
        return sheet

    def test_manager_cannot_import_and_issue_from_workbook_warehouse_outside_scope(self):
        with self.assertRaises(HTTPException) as raised:
            main.import_mr_sheet(
                self.db,
                self.make_sheet(self.misurata.name),
                "materials.xlsx",
                self.tripoli.id,
                "Tripoli manager",
                self.request,
            )

        self.assertEqual(raised.exception.status_code, 403)
        self.db.expire_all()
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.tripoli.id, product_id=self.product.id).one().quantity,
            10,
        )
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.misurata.id, product_id=self.product.id).one().quantity,
            10,
        )
        self.assertEqual(self.db.query(MaterialRequisition).filter_by(warehouse_id=self.misurata.id).count(), 0)
        self.assertEqual(self.db.query(IssueOrder).filter_by(warehouse_id=self.misurata.id).count(), 0)
        self.assertEqual(
            self.db.query(StockMovement).filter_by(warehouse_id=self.misurata.id, product_id=self.product.id).count(),
            0,
        )

    def test_import_rejects_form_program_that_differs_from_session_scope(self):
        self.request.state.session_program = "FTTH"
        self.request.state.program = "FTTH"

        with self.assertRaises(HTTPException) as raised:
            main.material_requisition_import_program(self.request, "SINGLE_RAN")

        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(self.db.query(MaterialRequisition).count(), 0)
        self.assertEqual(self.db.query(IssueOrder).count(), 0)
        self.assertEqual(self.db.query(StockMovement).count(), 0)

    def test_management_can_still_import_from_another_warehouse(self):
        self.request.state.current_user.role = "Management"
        row = main.import_mr_sheet(
            self.db,
            self.make_sheet(self.misurata.name),
            "materials.xlsx",
            self.tripoli.id,
            "Management user",
            self.request,
        )
        self.db.commit()
        self.db.refresh(row)

        self.assertEqual(row.warehouse_id, self.misurata.id)
        self.assertEqual(row.status, "issued")
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.misurata.id, product_id=self.product.id).one().quantity,
            8,
        )
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.tripoli.id, product_id=self.product.id).one().quantity,
            10,
        )

    def test_manager_can_still_import_and_issue_from_their_authorized_warehouse(self):
        row = main.import_mr_sheet(
            self.db,
            self.make_sheet(self.tripoli.name),
            "materials.xlsx",
            self.tripoli.id,
            "Tripoli manager",
            self.request,
        )
        self.db.commit()
        self.db.refresh(row)

        self.assertEqual(row.warehouse_id, self.tripoli.id)
        self.assertEqual(row.status, "issued")
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.tripoli.id, product_id=self.product.id).one().quantity,
            8,
        )
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.misurata.id, product_id=self.product.id).one().quantity,
            10,
        )
        self.assertEqual(self.db.query(TechnicianBalance).filter_by(product_id=self.product.id).count(), 1)
        self.assertEqual(self.db.query(IssueOrder).filter_by(warehouse_id=self.tripoli.id).count(), 1)
        self.assertEqual(
            self.db.query(StockMovement).filter_by(warehouse_id=self.tripoli.id, product_id=self.product.id).count(),
            1,
        )

    def test_warehouse_manager_request_permission_works_for_ftth_when_enabled(self):
        user = SimpleNamespace(role="Warehouse Manager", can_request_materials=True)
        request = SimpleNamespace(state=SimpleNamespace(current_user=user, session_program="SINGLE_RAN"))

        self.assertIs(main.require_material_request_access(request, "SINGLE_RAN"), user)
        request.state.session_program = "FTTH"
        self.assertIs(main.require_material_request_access(request, "FTTH"), user)
        self.assertTrue(main.can_manager_view_own_requisitions(user, "FTTH"))
        self.assertTrue(main.session_user_payload(
            SimpleNamespace(
                id=1, program="FTTH", username="A.Gallay", name="A.Gallay",
                role="Warehouse Manager", warehouse_name="All Warehouses",
                area_builder_access=False, can_request_materials=True,
            ),
            "FTTH",
        )["can_request_materials"])

    def test_warehouse_manager_request_permission_still_requires_matching_session_program(self):
        user = SimpleNamespace(role="Warehouse Manager", can_request_materials=True)
        request = SimpleNamespace(state=SimpleNamespace(current_user=user, session_program="SINGLE_RAN"))

        with self.assertRaises(HTTPException) as raised:
            main.require_material_request_access(request, "FTTH")
        self.assertEqual(raised.exception.status_code, 403)

    def test_all_warehouses_scope_covers_regular_warehouses_but_not_virtual_damage(self):
        user = SimpleNamespace(
            role="Warehouse Manager", warehouse_name="All Warehouses",
            username="A.Gallay", name="A.Gallay",
        )
        request = SimpleNamespace(state=SimpleNamespace(current_user=user, session_program="FTTH"))

        allowed_ids = main.allowed_warehouse_ids(request, self.db, "FTTH")
        expected_ids = [
            row.id
            for row in self.db.query(Warehouse).filter(
                Warehouse.program == "FTTH",
                (Warehouse.status.is_(None) | (Warehouse.status != main.VIRTUAL_DAMAGE_WAREHOUSE_STATUS)),
            )
        ]

        self.assertCountEqual(allowed_ids, expected_ids)
        self.assertTrue(main.user_can_access_warehouse(user, self.tripoli))
        self.assertTrue(main.user_can_access_warehouse(user, self.misurata))
        self.assertTrue(main.user_can_access_warehouse(user, self.freezone))
        self.assertFalse(main.user_can_access_warehouse(user, self.damage))
        self.assertFalse(main.warehouse_scope_matches("All Warehouses", self.damage.name))

    def test_all_warehouses_notification_scope_is_limited_to_the_request_program(self):
        self.db.add_all([
            AppUser(
                program="FTTH", username=f"ftth-{self.test_key}", name="FTTH manager",
                role="Warehouse Manager", email="ftth@example.com", warehouse_name="All Warehouses",
                password_hash="test", status="active",
            ),
            AppUser(
                program="SINGLE_RAN", username=f"sr-{self.test_key}", name="SR manager",
                role="Warehouse Manager", email="sr@example.com", warehouse_name="All Warehouses",
                password_hash="test", status="active",
            ),
        ])
        self.db.commit()

        recipients = main.active_user_emails(
            self.db, "warehouse manager", [self.tripoli.name], program="FTTH"
        )

        self.assertEqual(recipients, ["ftth@example.com"])

    def test_unflagged_warehouse_manager_cannot_create_mr(self):
        user = SimpleNamespace(role="Warehouse Manager", can_request_materials=False)
        request = SimpleNamespace(state=SimpleNamespace(current_user=user, session_program="SINGLE_RAN"))

        with self.assertRaises(HTTPException) as raised:
            main.require_material_request_access(request, "SINGLE_RAN")
        self.assertEqual(raised.exception.status_code, 403)

    def test_flagged_manager_can_only_view_own_pending_mr_and_warehouse_queue(self):
        own_pending = SimpleNamespace(status="pending_approval", created_by="A.Gallay", warehouse=self.tripoli)
        another_pending = SimpleNamespace(status="pending_approval", created_by="Other user", warehouse=self.tripoli)
        approved_for_warehouse = SimpleNamespace(status="approved", created_by="Other user", warehouse=self.tripoli)

        self.assertTrue(main.user_can_view_requisition(own_pending, "Tripoli", "Warehouse Manager", "A.Gallay", True))
        self.assertFalse(main.user_can_view_requisition(another_pending, "Tripoli", "Warehouse Manager", "A.Gallay", True))
        self.assertTrue(main.user_can_view_requisition(approved_for_warehouse, "Tripoli", "Warehouse Manager", "A.Gallay", False))

    def test_warehouse_manager_can_return_approved_mr_for_edit_in_own_warehouse(self):
        row = MaterialRequisition(
            program="FTTH",
            order_number=f"MR-RETURN-{self.test_key}",
            warehouse_id=self.tripoli.id,
            requester_name="Request user",
            created_by="Request user",
            status="approved",
        )
        self.db.add(row)
        self.db.commit()

        with patch.object(main, "notify_mr_returned_for_edit"):
            result = main.return_material_requisition_for_edit(
                row.id,
                main.MaterialRequisitionActionIn(program="FTTH", comment="Correct quantities"),
                self.request,
                self.db,
            )

        self.assertEqual(result["requisition"]["status"], "returned_for_edit")
        self.assertEqual(result["requisition"]["return_reason"], "Correct quantities")
        self.assertEqual(
            self.db.query(StockBalance).filter_by(warehouse_id=self.tripoli.id, product_id=self.product.id).one().quantity,
            10,
        )
        self.assertEqual(self.db.query(StockMovement).count(), 0)
        self.assertEqual(
            self.db.query(AuditLog).filter_by(action="return_material_requisition_for_edit").count(),
            1,
        )

    def test_warehouse_manager_cannot_return_approved_mr_from_another_warehouse(self):
        row = MaterialRequisition(
            program="FTTH",
            order_number=f"MR-RETURN-OUTSIDE-{self.test_key}",
            warehouse_id=self.misurata.id,
            requester_name="Request user",
            created_by="Request user",
            status="approved",
        )
        self.db.add(row)
        self.db.commit()

        with self.assertRaises(HTTPException) as raised:
            main.return_material_requisition_for_edit(
                row.id,
                main.MaterialRequisitionActionIn(program="FTTH", comment="Correct quantities"),
                self.request,
                self.db,
            )

        self.assertEqual(raised.exception.status_code, 403)
        self.db.refresh(row)
        self.assertEqual(row.status, "approved")
        self.assertEqual(self.db.query(AuditLog).filter_by(action="return_material_requisition_for_edit").count(), 0)

    def test_warehouse_manager_cannot_return_mr_pending_approval(self):
        row = MaterialRequisition(
            program="FTTH",
            order_number=f"MR-RETURN-PENDING-{self.test_key}",
            warehouse_id=self.tripoli.id,
            requester_name="Request user",
            created_by="Request user",
            status="pending_approval",
        )
        self.db.add(row)
        self.db.commit()

        with self.assertRaises(HTTPException) as raised:
            main.return_material_requisition_for_edit(
                row.id,
                main.MaterialRequisitionActionIn(program="FTTH", comment="Correct quantities"),
                self.request,
                self.db,
            )

        self.assertEqual(raised.exception.status_code, 400)
        self.db.refresh(row)
        self.assertEqual(row.status, "pending_approval")


if __name__ == "__main__":
    unittest.main()
