import os
import unittest
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

os.environ["APP_ENV"] = "test"
os.environ["TEST_DATABASE_URL"] = "sqlite://"
os.environ["SESSION_SECRET"] = "site-transfer-local-test-secret-at-least-32-characters"
os.environ["SITE_INVENTORY_TRANSFER_ENABLED"] = "false"
os.environ.pop("SITE_INVENTORY_CUTOVER_PROGRAMS", None)

from fastapi import HTTPException, Request
from sqlalchemy import inspect
from sqlalchemy.exc import DBAPIError

import main
import site_inventory_api
import site_transfer_api
import site_transfer_service as transfers
from database import SessionLocal, engine, normalize_program
from migrations.site_inventory_foundation import migrate as migrate_foundation
from migrations.site_inventory_transfers import migrate as migrate_transfers
from models import (
    Product,
    AppUser,
    Site,
    SiteBalance,
    SiteMaterialMovement,
    SiteOpeningBalanceRequest,
    SiteTransfer,
    SiteTransferCorrection,
    SiteTransferDispatch,
    SiteTransferItem,
    SiteTransferReceipt,
    SiteTransferReceiptItem,
    SiteTransferApproval,
)
from site_inventory_service import approve_opening_balance, create_opening_balance_request


class SiteTransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.getenv("APP_ENV") != "test" or engine.dialect.name != "sqlite":
            raise RuntimeError("Local transfer tests require an isolated SQLite test database")
        if inspect(engine).has_table("site_transfers"):
            raise RuntimeError("Transfer tables must not be created by application startup")
        if inspect(engine).has_table("site_transfer_approvals"):
            raise RuntimeError("Transfer approval table must not be created by application startup")
        migrate_foundation(engine, schema=None)
        cls.migration = migrate_transfers(engine, schema=None)
        cls.repeat_migration = migrate_transfers(engine, schema=None)
        SiteTransferApproval.__table__.create(bind=engine, checkfirst=False)

    @classmethod
    def tearDownClass(cls):
        engine.dispose(close=True)

    def setUp(self):
        suffix = uuid4().hex[:12]
        with SessionLocal() as db:
            with db.begin():
                self.source = Site(program="FTTH", name=f"Transfer Source {suffix}", site_inventory_enabled=True)
                self.destination = Site(program="FTTH", name=f"Transfer Destination {suffix}", site_inventory_enabled=True)
                self.other_program_site = Site(program="SINGLE_RAN", name=f"Other Program {suffix}")
                self.product = Product(program="FTTH", sku=f"TR-{suffix}", name="Transfer cable", unit="M")
                self.admin_user = AppUser(
                    program="FTTH", username=f"admin-{suffix}", name="Transfer Admin",
                    role="Admin", status="active", password_hash="synthetic-test-hash",
                )
                self.manager_user = AppUser(
                    program="FTTH", username=f"manager-{suffix}", name="Regional Manager",
                    role="Requester", status="active", password_hash="synthetic-test-hash",
                )
                self.other_manager_user = AppUser(
                    program="FTTH", username=f"other-manager-{suffix}", name="Other Manager",
                    role="Requester", status="active", password_hash="synthetic-test-hash",
                )
                db.add_all([self.source, self.destination, self.other_program_site, self.product])
                db.add_all([self.admin_user, self.manager_user, self.other_manager_user])
                db.flush()
                self.source_id = self.source.id
                self.destination_id = self.destination.id
                self.other_program_site_id = self.other_program_site.id
                self.product_id = self.product.id
                self.admin_user_id = self.admin_user.id
                self.manager_user_id = self.manager_user.id
                self.other_manager_user_id = self.other_manager_user.id
                request = create_opening_balance_request(
                    db,
                    program="FTTH",
                    site_id=self.source_id,
                    product_id=self.product_id,
                    quantity=50,
                    uom="M",
                    effective_date="2026-11-07",
                    reference=f"OPEN-{suffix}",
                    note="Synthetic isolated test opening",
                    entered_by="opening-user",
                    request_token=f"opening-{suffix}-request-token",
                )
                approve_opening_balance(db, request.id, "FTTH", "test-admin")

    def _create(self, *, quantity=30, request_token=None, uom="M", from_site_id=None, to_site_id=None,
                product_id=None, program="FTTH", approver_user_id=None, actor_user_id=None):
        token = request_token or f"transfer-{uuid4().hex}-request"
        with SessionLocal() as db:
            with db.begin():
                row = transfers.create_transfer(
                    db,
                    program=program,
                    from_site_id=self.source_id if from_site_id is None else from_site_id,
                    to_site_id=self.destination_id if to_site_id is None else to_site_id,
                    items=[{"product_id": self.product_id if product_id is None else product_id, "quantity": quantity, "uom": uom}],
                    reference="Synthetic transfer",
                    notes="Warehouse-Test style local fixture",
                    actor="test-admin",
                    request_token=token,
                    approver_user_id=approver_user_id,
                    actor_user_id=actor_user_id,
                )
                return row.id

    def _create_assigned(self, *, quantity=5, approver_user_id=None, actor_user_id=None):
        return self._create(
            quantity=quantity,
            approver_user_id=self.manager_user_id if approver_user_id is None else approver_user_id,
            actor_user_id=self.admin_user_id if actor_user_id is None else actor_user_id,
        )

    def _approve_dispatch(self, transfer_id, token=None):
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, transfer_id, "FTTH", "test-admin")
        with SessionLocal() as db:
            with db.begin():
                transfers.dispatch_transfer(
                    db, transfer_id, "FTTH", "test-admin", token or f"dispatch-{uuid4().hex}-token"
                )

    def _balance(self, site_id):
        with SessionLocal() as db:
            row = db.query(SiteBalance).filter_by(
                program="FTTH", site_id=site_id, product_id=self.product_id
            ).first()
            return Decimal("0") if row is None else Decimal(str(row.on_hand_qty))

    def _view(self, transfer_id):
        with SessionLocal() as db:
            return transfers.get_transfer(db, transfer_id, "FTTH")

    def test_transfer_tables_are_explicit_versioned_and_not_startup_created(self):
        self.assertFalse(self.migration["already_applied"])
        self.assertTrue(self.repeat_migration["already_applied"])
        self.assertEqual(self.migration["version"], "site-inventory-transfers-v1")
        names = set(inspect(engine).get_table_names())
        self.assertTrue({
            "site_transfers", "site_transfer_items", "site_transfer_dispatches",
            "site_transfer_receipts", "site_transfer_receipt_items", "site_transfer_corrections",
        }.issubset(names))

    def test_assigned_regional_manager_approval_is_scoped_and_does_not_move_inventory(self):
        before_source = self._balance(self.source_id)
        before_destination = self._balance(self.destination_id)
        with SessionLocal() as db:
            before_movements = db.query(SiteMaterialMovement).count()

        transfer_id = self._create_assigned()
        requester_transfer_id = self._create_assigned(
            actor_user_id=self.other_manager_user_id,
            approver_user_id=self.manager_user_id,
        )
        with SessionLocal() as db:
            approval = db.query(SiteTransferApproval).filter_by(transfer_id=transfer_id).one()
            self.assertEqual(approval.status, "pending")
            self.assertEqual(approval.approver_user_id, self.manager_user_id)
            self.assertEqual(approval.created_by_user_id, self.admin_user_id)
            self.assertEqual(transfers.list_transfers(
                db, "FTTH", approver_user_id=self.manager_user_id,
            )["total"], 2)
            self.assertEqual(transfers.list_transfers(
                db, "FTTH", approver_user_id=self.other_manager_user_id,
            )["total"], 0)
            self.assertEqual(transfers.list_transfers(
                db, "FTTH", requester_user_id=self.other_manager_user_id,
            )["total"], 1)
            self.assertEqual(transfers.list_transfers(
                db, "FTTH", requester_user_id=self.manager_user_id,
            )["total"], 2)
            with self.assertRaises(HTTPException) as hidden_creator_scope:
                transfers.get_transfer(db, transfer_id, "FTTH", requester_user_id=self.other_manager_user_id)
            self.assertEqual(hidden_creator_scope.exception.status_code, 404)
            self.assertEqual(transfers.get_transfer(
                db, requester_transfer_id, "FTTH", requester_user_id=self.other_manager_user_id,
            )["id"], requester_transfer_id)
            with self.assertRaises(HTTPException) as hidden:
                transfers.get_transfer(db, transfer_id, "FTTH", approver_user_id=self.other_manager_user_id)
            self.assertEqual(hidden.exception.status_code, 404)
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as admin_bypass:
                with db.begin():
                    transfers.approve_transfer(db, transfer_id, "FTTH", "test-admin")
            self.assertEqual(admin_bypass.exception.status_code, 409)

        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as wrong_manager:
                with db.begin():
                    transfers.decide_transfer_approval(
                        db, transfer_id, "FTTH", user_id=self.other_manager_user_id,
                        actor="Other Manager", decision="approved",
                    )
            self.assertEqual(wrong_manager.exception.status_code, 403)

        with SessionLocal() as db:
            with db.begin():
                row = transfers.decide_transfer_approval(
                    db, transfer_id, "FTTH", user_id=self.manager_user_id,
                    actor="Regional Manager", decision="approved",
                )
                self.assertEqual(row.status, "approved")

        self.assertEqual(self._balance(self.source_id), before_source)
        self.assertEqual(self._balance(self.destination_id), before_destination)
        with SessionLocal() as db:
            self.assertEqual(db.query(SiteMaterialMovement).count(), before_movements)
            approval = db.query(SiteTransferApproval).filter_by(transfer_id=transfer_id).one()
            self.assertEqual(approval.status, "approved")
            self.assertEqual(approval.decided_by_user_id, self.manager_user_id)

    def test_assigned_manager_can_reject_only_with_reason_and_requester_must_be_valid(self):
        with SessionLocal() as db:
            before_transfer_movements = db.query(SiteMaterialMovement).filter(
                SiteMaterialMovement.event_type.like("site_transfer_%")
            ).count()
        with self.assertRaises(HTTPException) as self_approval:
            self._create_assigned(approver_user_id=self.admin_user_id, actor_user_id=self.admin_user_id)
        self.assertEqual(self_approval.exception.status_code, 400)

        inactive_manager = AppUser(
            program="FTTH", username=f"inactive-{uuid4().hex[:8]}", name="Inactive",
            role="Requester", status="disabled", password_hash="synthetic-test-hash",
        )
        with SessionLocal() as db:
            with db.begin():
                db.add(inactive_manager)
                db.flush()
                inactive_id = inactive_manager.id
        with self.assertRaises(HTTPException) as inactive:
            self._create_assigned(approver_user_id=inactive_id)
        self.assertEqual(inactive.exception.status_code, 400)

        transfer_id = self._create_assigned()
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as missing_note:
                with db.begin():
                    transfers.decide_transfer_approval(
                        db, transfer_id, "FTTH", user_id=self.manager_user_id,
                        actor="Regional Manager", decision="rejected",
                    )
            self.assertEqual(missing_note.exception.status_code, 400)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TRIGGER tr_test_rejected_draft_cancel "
                "BEFORE UPDATE OF status ON site_transfers "
                "WHEN OLD.status='draft' AND NEW.status='cancelled' AND NOT EXISTS ("
                "SELECT 1 FROM site_transfer_approvals a WHERE a.program=NEW.program "
                "AND a.transfer_id=NEW.id AND a.status='rejected') "
                "BEGIN SELECT RAISE(ABORT, 'rejection must be recorded before cancellation'); END"
            )
        try:
            with SessionLocal() as db:
                with db.begin():
                    row = transfers.decide_transfer_approval(
                        db, transfer_id, "FTTH", user_id=self.manager_user_id,
                        actor="Regional Manager", decision="rejected", note="Incorrect destination stock",
                    )
                    self.assertEqual(row.status, "cancelled")
        finally:
            with engine.begin() as connection:
                connection.exec_driver_sql("DROP TRIGGER IF EXISTS tr_test_rejected_draft_cancel")
        with SessionLocal() as db:
            approval = db.query(SiteTransferApproval).filter_by(transfer_id=transfer_id).one()
            self.assertEqual(approval.status, "rejected")
            self.assertEqual(approval.decision_note, "Incorrect destination stock")
            self.assertEqual(db.query(SiteMaterialMovement).filter(
                SiteMaterialMovement.event_type.like("site_transfer_%")
            ).count(), before_transfer_movements)

    def test_transfer_approval_api_accepts_only_the_assigned_requester(self):
        with SessionLocal() as db:
            before_transfer_movements = db.query(SiteMaterialMovement).filter(
                SiteMaterialMovement.event_type.like("site_transfer_%")
            ).count()
        transfer_id = self._create_assigned()

        def require_roles(request, *roles):
            user = request.state.current_user
            if user.role not in roles:
                raise HTTPException(status_code=403, detail="Role not allowed")
            return user

        router = site_transfer_api.build_site_transfer_router(
            lambda: None, normalize_program, require_roles,
            lambda request: request.state.current_user.name,
            enabled_fn=lambda _program: True,
        )
        endpoint = next(route.endpoint for route in router.routes
                        if route.path == "/api/warehouse/site-transfers/{transfer_id}/approve")
        payload = site_transfer_api.SiteTransferDecisionIn(program="FTTH")
        request = Request({"type": "http", "headers": [], "query_string": b""})
        request.state.session_program = "FTTH"
        request.state.current_user = SimpleNamespace(
            id=self.other_manager_user_id, role="Requester", program="FTTH", name="Other Manager",
        )
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as denied:
                endpoint(transfer_id, payload, request, db)
            self.assertEqual(denied.exception.status_code, 403)

        request.state.current_user = SimpleNamespace(
            id=7, role="Admin", program="FTTH", name="Admin",
        )
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as denied_admin:
                endpoint(transfer_id, payload, request, db)
            self.assertEqual(denied_admin.exception.status_code, 403)

        request.state.current_user = SimpleNamespace(
            id=self.manager_user_id, role="Requester", program="FTTH", name="Regional Manager",
        )
        with SessionLocal() as db:
            result = endpoint(transfer_id, payload, request, db)
            self.assertEqual(result["transfer"]["status"], "approved")
            self.assertEqual(result["transfer"]["approval"]["decided_by_user_id"], self.manager_user_id)
            self.assertEqual(db.query(SiteMaterialMovement).filter(
                SiteMaterialMovement.event_type.like("site_transfer_%")
            ).count(), before_transfer_movements)

    def test_requester_dispatch_and_receive_api_share_one_database_transaction(self):
        transfer_id = self._create_assigned(
            quantity=3,
            approver_user_id=self.manager_user_id,
            actor_user_id=self.other_manager_user_id,
        )
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, transfer_id, "FTTH", "test-approver")

        def require_roles(request, *roles):
            user = request.state.current_user
            if user.role not in roles:
                raise HTTPException(status_code=403, detail="Role not allowed")
            return user

        router = site_transfer_api.build_site_transfer_router(
            lambda: None,
            normalize_program,
            require_roles,
            lambda request: request.state.current_user.name,
            enabled_fn=lambda _program: True,
        )
        endpoints = {
            route.path: route.endpoint
            for route in router.routes
            if route.path in {
                "/api/warehouse/site-transfers/{transfer_id}/dispatch",
                "/api/warehouse/site-transfers/{transfer_id}/receipts",
            }
        }

        creator_request = Request({"type": "http", "headers": [], "query_string": b""})
        creator_request.state.session_program = "FTTH"
        creator_request.state.current_user = SimpleNamespace(
            id=self.other_manager_user_id,
            role="Requester",
            program="FTTH",
            name="Creating Manager",
        )
        dispatch_payload = site_transfer_api.SiteTransferDispatchIn(
            program="FTTH", request_token=f"dispatch-api-{uuid4().hex}-token",
        )
        with SessionLocal() as db:
            dispatched = endpoints["/api/warehouse/site-transfers/{transfer_id}/dispatch"](
                transfer_id, dispatch_payload, creator_request, db,
            )
        self.assertTrue(dispatched["success"])
        self.assertEqual(dispatched["transfer"]["status"], "in_transit")

        manager_request = Request({"type": "http", "headers": [], "query_string": b""})
        manager_request.state.session_program = "FTTH"
        manager_request.state.current_user = SimpleNamespace(
            id=self.manager_user_id,
            role="Requester",
            program="FTTH",
            name="Receiving Manager",
        )
        receipt_payload = site_transfer_api.SiteTransferReceiptIn(
            program="FTTH",
            request_token=f"receipt-api-{uuid4().hex}-token",
            items=[site_transfer_api.TransferReceiptLine(
                transfer_item_id=dispatched["transfer"]["items"][0]["id"],
                quantity=3,
                uom="M",
            )],
        )
        with SessionLocal() as db:
            received = endpoints["/api/warehouse/site-transfers/{transfer_id}/receipts"](
                transfer_id, receipt_payload, manager_request, db,
            )

        self.assertTrue(received["success"])
        self.assertEqual(received["transfer"]["status"], "received")
        self.assertEqual(self._balance(self.destination_id), Decimal("3.000000"))
        with SessionLocal() as db:
            self.assertEqual(db.query(SiteMaterialMovement).filter_by(
                program="FTTH",
                event_type="site_transfer_received",
                document_id=str(transfer_id),
            ).count(), 1)

    def test_creation_validates_numeric_sites_program_product_uom_and_positive_quantity(self):
        with self.assertRaises(HTTPException) as same_site:
            self._create(from_site_id=self.source_id, to_site_id=self.source_id)
        self.assertEqual(same_site.exception.status_code, 400)
        with self.assertRaises(HTTPException) as missing_site:
            self._create(to_site_id=self.other_program_site_id)
        self.assertEqual(missing_site.exception.status_code, 404)
        with self.assertRaises(HTTPException) as bad_uom:
            self._create(uom="PCS")
        self.assertEqual(bad_uom.exception.status_code, 400)
        with self.assertRaises(HTTPException) as zero_quantity:
            self._create(quantity=0)
        self.assertEqual(zero_quantity.exception.status_code, 400)
        with self.assertRaises(HTTPException) as missing_product:
            self._create(product_id=999999)
        self.assertEqual(missing_product.exception.status_code, 404)

    def test_transfer_creation_requires_both_sites_to_be_active(self):
        with SessionLocal() as db:
            initial_count = db.query(SiteTransfer).count()
            db.get(Site, self.source_id).site_inventory_enabled = False
            db.commit()
        with self.assertRaises(HTTPException) as inactive_source:
            self._create()
        self.assertEqual(inactive_source.exception.status_code, 409)
        self.assertEqual(inactive_source.exception.detail, "Site Inventory is not active for this Site.")

        with SessionLocal() as db:
            db.get(Site, self.source_id).site_inventory_enabled = True
            db.get(Site, self.destination_id).site_inventory_enabled = False
            db.commit()
        with self.assertRaises(HTTPException) as inactive_destination:
            self._create()
        self.assertEqual(inactive_destination.exception.status_code, 409)
        self.assertEqual(inactive_destination.exception.detail, "Site Inventory is not active for this Site.")
        with SessionLocal() as db:
            self.assertEqual(db.query(SiteTransfer).count(), initial_count)
            self.assertEqual(db.query(SiteMaterialMovement).filter(
                SiteMaterialMovement.site_id.in_([self.source_id, self.destination_id]),
                SiteMaterialMovement.document_type.like("site_transfer%"),
            ).count(), 0)

    def test_create_dispatch_and_partial_receipts_update_ledger_and_transit(self):
        transfer_id = self._create(quantity=30)
        self.assertEqual(self._view(transfer_id)["status"], "draft")
        self.assertEqual(self._balance(self.source_id), Decimal("50.000000"))
        self.assertEqual(self._balance(self.destination_id), Decimal("0"))
        self._approve_dispatch(transfer_id, "dispatch-transfer-partials-token-0001")
        after_dispatch = self._view(transfer_id)
        self.assertEqual(after_dispatch["status"], "in_transit")
        self.assertEqual(after_dispatch["items"][0]["in_transit_qty"], "30.000000")
        self.assertEqual(self._balance(self.source_id), Decimal("20.000000"))

        self.assertEqual(self._balance(self.destination_id), Decimal("0"))

        with SessionLocal() as db:
            with db.begin():
                first = transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": after_dispatch["items"][0]["id"], "quantity": 8, "uom": "M"}],
                    reference="RCV-1", notes="First partial", request_token="receipt-partial-request-token-0001",
                )
                first_receipt_id = first.id
        self.assertEqual(self._view(transfer_id)["status"], "partially_received")
        self.assertEqual(self._view(transfer_id)["items"][0]["in_transit_qty"], "22.000000")
        self.assertEqual(self._balance(self.destination_id), Decimal("8.000000"))

        # Replaying the same receipt token is an exact replay, not a second credit.
        with SessionLocal() as db:
            with db.begin():
                replay = transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": after_dispatch["items"][0]["id"], "quantity": 8, "uom": "M"}],
                    reference="RCV-1", notes="First partial", request_token="receipt-partial-request-token-0001",
                )
                self.assertEqual(replay.id, first_receipt_id)
        self.assertEqual(self._balance(self.destination_id), Decimal("8.000000"))

        with SessionLocal() as db:
            with db.begin():
                transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": after_dispatch["items"][0]["id"], "quantity": 20, "uom": "M"}],
                    reference="RCV-2", notes="Second partial", request_token="receipt-partial-request-token-0002",
                )
        self.assertEqual(self._view(transfer_id)["status"], "partially_received")
        self.assertEqual(self._view(transfer_id)["items"][0]["in_transit_qty"], "2.000000")
        with SessionLocal() as db:
            with db.begin():
                transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": after_dispatch["items"][0]["id"], "quantity": 2, "uom": "M"}],
                    reference="RCV-3", notes="Final two", request_token="receipt-partial-request-token-0003",
                )
        self.assertEqual(self._view(transfer_id)["status"], "received")
        self.assertEqual(self._view(transfer_id)["items"][0]["in_transit_qty"], "0.000000")
        self.assertEqual(self._balance(self.destination_id), Decimal("30.000000"))
        self.assertEqual(self._balance(self.source_id), Decimal("20.000000"))

    def test_legacy_negative_opening_never_allows_outbound_overspend_and_receipt_recovers_it(self):
        def open_product(source_qty, destination_qty):
            suffix = uuid4().hex[:12]
            with SessionLocal() as db:
                with db.begin():
                    product = Product(program="FTTH", sku=f"NEG-TR-{suffix}", name="Legacy transfer material", unit="M")
                    db.add(product)
                    db.flush()
                    for site_id, quantity in ((self.source_id, source_qty), (self.destination_id, destination_qty)):
                        request = create_opening_balance_request(
                            db, program="FTTH", site_id=site_id, product_id=product.id,
                            quantity=quantity, uom="M", effective_date="2026-11-07",
                            reference=f"NEG-OPEN-{site_id}-{suffix}", note="Synthetic legacy cutover",
                            entered_by="opening-user", request_token=f"negative-opening-{site_id}-{suffix}",
                        )
                        approve_opening_balance(db, request.id, "FTTH", "test-admin")
                    return product.id

        def balance(site_id, product_id):
            with SessionLocal() as db:
                return db.query(SiteBalance).filter_by(
                    program="FTTH", site_id=site_id, product_id=product_id,
                ).one().on_hand_qty

        ten_product = open_product(10, -5)
        oversized = self._create(quantity=20, product_id=ten_product)
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, oversized, "FTTH", "test-admin")
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as insufficient:
                with db.begin():
                    transfers.dispatch_transfer(db, oversized, "FTTH", "test-admin", f"dispatch-{uuid4().hex}")
        self.assertEqual(insufficient.exception.status_code, 409)
        self.assertEqual(balance(self.source_id, ten_product), 10)
        self.assertEqual(balance(self.destination_id, ten_product), -5)
        self.assertEqual(self._view(oversized)["status"], "approved")

        exact = self._create(quantity=10, product_id=ten_product)
        self._approve_dispatch(exact)
        self.assertEqual(balance(self.source_id, ten_product), 0)

        negative_source_product = open_product(-5, 0)
        blocked = self._create(quantity=1, product_id=negative_source_product)
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, blocked, "FTTH", "test-admin")
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as negative_source:
                with db.begin():
                    transfers.dispatch_transfer(db, blocked, "FTTH", "test-admin", f"dispatch-{uuid4().hex}")
        self.assertEqual(negative_source.exception.status_code, 409)
        self.assertEqual(balance(self.source_id, negative_source_product), -5)

        recovery_product = open_product(20, -5)
        recovery = self._create(quantity=20, product_id=recovery_product)
        self._approve_dispatch(recovery)
        item_id = self._view(recovery)["items"][0]["id"]
        with SessionLocal() as db:
            with db.begin():
                transfers.receive_transfer(
                    db, recovery, "FTTH", "test-admin",
                    items=[{"transfer_item_id": item_id, "quantity": 20, "uom": "M"}],
                    reference="LEGACY-RECOVERY", notes="Synthetic negative-balance recovery",
                    request_token=f"receipt-{uuid4().hex}",
                )
        self.assertEqual(balance(self.source_id, recovery_product), 0)
        self.assertEqual(balance(self.destination_id, recovery_product), 15)
        self.assertEqual(self._view(recovery)["status"], "received")

    def test_over_receipt_is_rejected_and_receipt_uom_is_exact(self):
        transfer_id = self._create(quantity=10)
        self._approve_dispatch(transfer_id)
        item_id = self._view(transfer_id)["items"][0]["id"]
        with SessionLocal() as db:
            with db.begin():
                transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": item_id, "quantity": 7, "uom": "M"}],
                    reference="RCV-OVER-1", notes="Partial", request_token="receipt-over-test-token-0001",
                )
        for quantity, uom, expected_status in ((4, "M", 409), (1, "PCS", 400)):
            with self.subTest(quantity=quantity, uom=uom):
                with SessionLocal() as db:
                    with self.assertRaises(HTTPException) as error:
                        with db.begin():
                            transfers.receive_transfer(
                                db, transfer_id, "FTTH", "test-admin",
                                items=[{"transfer_item_id": item_id, "quantity": quantity, "uom": uom}],
                                reference=f"RCV-OVER-{quantity}", notes="Check", request_token=f"receipt-over-{uuid4().hex}",
                            )
                self.assertEqual(error.exception.status_code, expected_status)
        self.assertEqual(self._balance(self.destination_id), Decimal("7.000000"))

    def test_dispatch_retry_cannot_dispatch_twice_and_insufficient_source_rolls_back(self):
        transfer_id = self._create(quantity=30)
        self._approve_dispatch(transfer_id, "dispatch-retry-transfer-token-0001")
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as duplicate:
                with db.begin():
                    transfers.dispatch_transfer(db, transfer_id, "FTTH", "test-admin", "dispatch-different-token-0001")
        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertEqual(self._balance(self.source_id), Decimal("20.000000"))

        poor_transfer = self._create(quantity=25)
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, poor_transfer, "FTTH", "test-admin")
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as error:
                with db.begin():
                    transfers.dispatch_transfer(db, poor_transfer, "FTTH", "test-admin", "dispatch-insufficient-token-001")
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self._balance(self.source_id), Decimal("20.000000"))
        self.assertEqual(self._view(poor_transfer)["status"], "approved")
        with SessionLocal() as db:
            self.assertIsNone(db.query(SiteTransferDispatch).filter_by(transfer_id=poor_transfer).first())
            self.assertEqual(db.query(SiteMaterialMovement).filter_by(
                event_type="site_transfer_dispatched", document_id=str(poor_transfer)
            ).count(), 0)

    def test_multi_item_dispatch_rolls_back_all_lines_on_mid_transaction_failure(self):
        with SessionLocal() as db:
            with db.begin():
                second_product = Product(program="FTTH", sku=f"TR2-{uuid4().hex[:10]}", name="Second cable", unit="M")
                db.add(second_product)
                db.flush()
                second_product_id = second_product.id
                opening = create_opening_balance_request(
                    db, program="FTTH", site_id=self.source_id, product_id=second_product_id,
                    quantity=50, uom="M", effective_date="2026-11-07", reference="OPEN-2",
                    note="Synthetic second opening", entered_by="opening-user", request_token=f"opening2-{uuid4().hex}-token",
                )
                approve_opening_balance(db, opening.id, "FTTH", "test-admin")
                transfer = transfers.create_transfer(
                    db, program="FTTH", from_site_id=self.source_id, to_site_id=self.destination_id,
                    items=[
                        {"product_id": self.product_id, "quantity": 10, "uom": "M"},
                        {"product_id": second_product_id, "quantity": 12, "uom": "M"},
                    ], reference="MULTI", notes="Atomic lines", actor="test-admin",
                    request_token=f"multi-transfer-{uuid4().hex}-token",
                )
                transfer_id = transfer.id
        with SessionLocal() as db:
            with db.begin():
                transfers.approve_transfer(db, transfer_id, "FTTH", "test-admin")
        import site_inventory_service
        original_stage = site_inventory_service._stage

        def fail_after_ledger(stage):
            if stage == "after_movement":
                raise RuntimeError("synthetic rollback injection")
            return original_stage(stage)

        with SessionLocal() as db, patch.object(site_inventory_service, "_stage", side_effect=fail_after_ledger):
            with self.assertRaises(RuntimeError):
                with db.begin():
                    transfers.dispatch_transfer(db, transfer_id, "FTTH", "test-admin", "dispatch-rollback-token-0001")
        self.assertEqual(self._balance(self.source_id), Decimal("50.000000"))
        self.assertEqual(self._view(transfer_id)["status"], "approved")
        with SessionLocal() as db:
            self.assertEqual(db.query(SiteTransferDispatch).filter_by(transfer_id=transfer_id).count(), 0)
            self.assertEqual(db.query(SiteMaterialMovement).filter_by(
                event_type="site_transfer_dispatched", document_id=str(transfer_id)
            ).count(), 0)

    def test_admin_corrections_use_reversals_and_keep_history(self):
        transfer_id = self._create(quantity=10)
        self._approve_dispatch(transfer_id)
        item_id = self._view(transfer_id)["items"][0]["id"]
        with SessionLocal() as db:
            with db.begin():
                transfers.receive_transfer(
                    db, transfer_id, "FTTH", "test-admin",
                    items=[{"transfer_item_id": item_id, "quantity": 5, "uom": "M"}],
                    reference="RCV-CORRECT", notes="Partial receipt", request_token="receipt-correction-token-001",
                )
        with SessionLocal() as db:
            receipt_item = (
                db.query(SiteTransferReceiptItem)
                .join(SiteTransferReceipt, SiteTransferReceipt.id == SiteTransferReceiptItem.receipt_id)
                .filter(SiteTransferReceipt.transfer_id == transfer_id)
                .one()
            )
            receipt_item_id = receipt_item.id
            original_receipt_movement_id = receipt_item.movement_id
            before_count = db.query(SiteMaterialMovement).count()
        with SessionLocal() as db:
            with db.begin():
                transfers.reverse_transfer_receipt(
                    db, transfer_id, "FTTH", receipt_item_id, "test-admin", "Physical count correction",
                    "reverse-receipt-correction-token-001",
                )
        self.assertEqual(self._balance(self.destination_id), Decimal("0.000000"))
        self.assertEqual(self._view(transfer_id)["status"], "in_transit")
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as error:
                with db.begin():
                    transfers.reverse_transfer_dispatch(
                        db, transfer_id, "FTTH", "test-admin", "Return to source", "reverse-dispatch-token-0001",
                        confirm_physical_return=False,
                    )
            self.assertEqual(error.exception.status_code, 400)
        with SessionLocal() as db:
            with db.begin():
                transfers.reverse_transfer_dispatch(
                    db, transfer_id, "FTTH", "test-admin", "Physically returned to source",
                    "reverse-dispatch-token-0001", confirm_physical_return=True,
                )
        self.assertEqual(self._view(transfer_id)["status"], "cancelled")
        self.assertEqual(self._view(transfer_id)["items"][0]["in_transit_qty"], "0")
        self.assertEqual(self._balance(self.source_id), Decimal("50.000000"))
        self.assertEqual(self._balance(self.destination_id), Decimal("0.000000"))
        with SessionLocal() as db:
            self.assertEqual(db.query(SiteMaterialMovement).count(), before_count + 2)
            reversal = db.query(SiteMaterialMovement).filter_by(reverses_movement_id=original_receipt_movement_id).one()
            self.assertEqual(reversal.movement_type, "reversal")
        with SessionLocal() as db:
            with self.assertRaises(DBAPIError):
                with db.begin():
                    db.query(SiteTransferReceiptItem).filter_by(id=receipt_item_id).delete(synchronize_session=False)

    def test_transfer_history_is_immutable_and_generic_movement_reversal_is_blocked(self):
        transfer_id = self._create(quantity=5)
        self._approve_dispatch(transfer_id)
        with SessionLocal() as db:
            movement = db.query(SiteMaterialMovement).filter_by(
                event_type="site_transfer_dispatched", document_id=str(transfer_id)
            ).one()
            movement_id = movement.id
        with SessionLocal() as db:
            with self.assertRaises(HTTPException) as error:
                with db.begin():
                    from site_inventory_service import reverse_site_movement
                    reverse_site_movement(
                        db, movement_id, "FTTH", "test-admin", "REF", "Use transfer correction", "generic-transfer-reversal-token-1",
                    )
            self.assertEqual(error.exception.status_code, 409)
        with SessionLocal() as db:
            with self.assertRaises(DBAPIError):
                with db.begin():
                    db.query(SiteTransferDispatch).filter_by(transfer_id=transfer_id).delete(synchronize_session=False)
            with self.assertRaises(DBAPIError):
                with db.begin():
                    db.query(SiteTransfer).filter_by(id=transfer_id).delete(synchronize_session=False)

    def test_transfer_creation_allows_ftth_requester_but_keeps_other_roles_and_dormant_gate_closed(self):
        router = site_transfer_api.build_site_transfer_router(
            lambda: None, normalize_program, main.require_roles, main.request_actor,
            enabled_fn=lambda _program: True,
        )
        endpoint = next(
            route.endpoint for route in router.routes
            if route.path == "/api/warehouse/site-transfers" and "POST" in route.methods
        )
        payload = site_transfer_api.SiteTransferCreate(
            program="FTTH", from_site_id=1, to_site_id=2,
            approver_user_id=1,
            items=[site_transfer_api.TransferLineCreate(product_id=1, quantity=1, uom="M")],
            request_token="api-feature-disabled-token-0001",
        )
        for role in (None, "Admin", "Technician", "Warehouse Manager", "Management", "Approval"):
            request = Request({"type": "http", "headers": [], "query_string": b""})
            if role:
                request.state.current_user = SimpleNamespace(role=role, name=role, username=role.lower())
            with self.subTest(role=role), patch.object(site_transfer_api, "create_transfer") as create:
                with self.assertRaises(HTTPException) as error:
                    endpoint(payload, request, SimpleNamespace(begin=nullcontext))
                self.assertEqual(error.exception.status_code, 401 if role is None else 403)
                create.assert_not_called()

        requester_request = Request({"type": "http", "headers": [], "query_string": b""})
        requester_request.state.current_user = SimpleNamespace(
            id=88, role="Requester", name="FTTH Requester", username="requester", program="FTTH",
        )
        requester_request.state.session_program = "FTTH"
        db = SimpleNamespace(begin=lambda: nullcontext())
        with patch.object(site_transfer_api, "create_transfer", return_value=SimpleNamespace(id=41, program="FTTH")) as create, \
             patch.object(site_transfer_api, "get_transfer", return_value={"id": 41}):
            response = endpoint(payload, requester_request, db)
        self.assertTrue(response["success"])
        self.assertEqual(create.call_args.kwargs["actor_user_id"], 88)

        approvers_endpoint = next(route.endpoint for route in router.routes
                                  if route.path == "/api/warehouse/site-transfers/approvers")
        with patch.object(site_transfer_api, "list_transfer_approvers", return_value=[]) as approvers:
            approvers_endpoint(requester_request, "FTTH", SimpleNamespace())
        self.assertEqual(approvers.call_args.kwargs["exclude_user_id"], 88)

        dispatch_endpoint = next(route.endpoint for route in router.routes
                                  if route.path == "/api/warehouse/site-transfers/{transfer_id}/dispatch")
        dispatch_data = site_transfer_api.SiteTransferDispatchIn(
            program="FTTH", request_token="requester-creator-dispatch-token-01",
        )
        receipt_endpoint = next(route.endpoint for route in router.routes
                                if route.path == "/api/warehouse/site-transfers/{transfer_id}/receipts")
        receipt_data = site_transfer_api.SiteTransferReceiptIn(
            program="FTTH", request_token="requester-manager-receipt-token-01",
            items=[site_transfer_api.TransferReceiptLine(transfer_item_id=51, quantity=1, uom="M")],
        )
        transfer_view = {
            "id": 41,
            "approval": {"created_by_user_id": 88, "created_by_role": "Requester", "approver_user_id": 101},
        }
        with patch.object(site_transfer_api, "get_transfer", return_value=transfer_view), \
             patch.object(site_transfer_api, "dispatch_transfer", return_value=SimpleNamespace(id=41, program="FTTH")) as dispatch:
            response = dispatch_endpoint(41, dispatch_data, requester_request, db)
        self.assertTrue(response["success"])
        dispatch.assert_called_once()

        manager_request = Request({"type": "http", "headers": [], "query_string": b""})
        manager_request.state.current_user = SimpleNamespace(
            id=101, role="Requester", name="Regional Manager", username="manager", program="FTTH",
        )
        manager_request.state.session_program = "FTTH"
        with patch.object(site_transfer_api, "get_transfer", return_value=transfer_view), \
             patch.object(site_transfer_api, "dispatch_transfer") as dispatch:
            with self.assertRaises(HTTPException) as denied_dispatch:
                dispatch_endpoint(41, dispatch_data, manager_request, db)
        self.assertEqual(denied_dispatch.exception.status_code, 403)
        dispatch.assert_not_called()

        legacy_admin_transfer = {
            "id": 42,
            "approval": {"created_by_user_id": 7, "created_by_role": "Admin", "approver_user_id": 101},
        }
        with patch.object(site_transfer_api, "get_transfer", return_value=legacy_admin_transfer), \
             patch.object(site_transfer_api, "dispatch_transfer", return_value=SimpleNamespace(id=42, program="FTTH")) as dispatch:
            response = dispatch_endpoint(42, dispatch_data, manager_request, db)
        self.assertTrue(response["success"])
        dispatch.assert_called_once()

        with patch.object(site_transfer_api, "get_transfer", return_value=transfer_view), \
             patch.object(site_transfer_api, "receive_transfer", return_value=SimpleNamespace(transfer_id=41)) as receive:
            response = receipt_endpoint(41, receipt_data, manager_request, db)
        self.assertTrue(response["success"])
        receive.assert_called_once()

        with patch.object(site_transfer_api, "get_transfer", return_value=transfer_view), \
             patch.object(site_transfer_api, "receive_transfer") as receive:
            with self.assertRaises(HTTPException) as denied_receipt:
                receipt_endpoint(41, receipt_data, requester_request, db)
        self.assertEqual(denied_receipt.exception.status_code, 403)
        receive.assert_not_called()

        admin_request = Request({"type": "http", "headers": [], "query_string": b""})
        admin_request.state.current_user = SimpleNamespace(
            id=7, role="Admin", name="Admin", username="admin", program="FTTH",
        )
        admin_request.state.session_program = "FTTH"
        for endpoint, payload_value, service_name in (
            (dispatch_endpoint, dispatch_data, "dispatch_transfer"),
            (receipt_endpoint, receipt_data, "receive_transfer"),
        ):
            with self.subTest(endpoint=endpoint.__name__), \
                 patch.object(site_transfer_api, service_name) as service:
                with self.assertRaises(HTTPException) as denied_admin:
                    endpoint(41, payload_value, admin_request, db)
                self.assertEqual(denied_admin.exception.status_code, 403)
                service.assert_not_called()

        dormant_router = site_transfer_api.build_site_transfer_router(
            lambda: None, normalize_program, main.require_roles, main.request_actor,
        )
        dormant_endpoint = next(
            route.endpoint for route in dormant_router.routes
            if route.path == "/api/warehouse/site-transfers" and "POST" in route.methods
        )
        dormant_requester = Request({"type": "http", "headers": [], "query_string": b""})
        dormant_requester.state.current_user = SimpleNamespace(
            id=88, role="Requester", name="Requester", username="requester", program="FTTH",
        )
        dormant_requester.state.session_program = "FTTH"
        with patch.dict(os.environ, {}, clear=True), patch.object(site_transfer_api, "create_transfer") as create:
            with self.assertRaises(HTTPException) as error:
                dormant_endpoint(payload, dormant_requester, SimpleNamespace(begin=nullcontext))
            self.assertEqual(error.exception.status_code, 503)
            self.assertIn("Site-to-Site transfers are disabled", error.exception.detail)
            create.assert_not_called()
        self.assertFalse(site_transfer_api.site_transfer_enabled("FTTH", normalize_program))
        with patch.dict(os.environ, {
            "SITE_INVENTORY_TRANSFER_ENABLED": "true",
            "SITE_INVENTORY_CUTOVER_PROGRAMS": "FTTH",
        }):
            self.assertTrue(site_transfer_api.site_transfer_enabled("FTTH", normalize_program))
            self.assertFalse(site_transfer_api.site_transfer_enabled("SINGLE_RAN", normalize_program))

    def test_requester_transfer_workflow_does_not_require_admin_write_and_admin_cannot_participate(self):
        router = site_transfer_api.build_site_transfer_router(
            lambda: None, normalize_program, main.require_roles, main.request_actor,
            enabled_fn=lambda _program: True,
        )
        endpoints = {
            route.path: route.endpoint for route in router.routes
            if "POST" in route.methods
        }
        creator_request = Request({"type": "http", "headers": [], "query_string": b""})
        creator_request.state.current_user = SimpleNamespace(
            id=88, role="Requester", name="Creator", username="creator", program="FTTH",
        )
        creator_request.state.session_program = "FTTH"
        manager_request = Request({"type": "http", "headers": [], "query_string": b""})
        manager_request.state.current_user = SimpleNamespace(
            id=101, role="Requester", name="Regional Manager", username="manager", program="FTTH",
        )
        manager_request.state.session_program = "FTTH"
        admin_request = Request({"type": "http", "headers": [], "query_string": b""})
        admin_request.state.current_user = SimpleNamespace(
            id=7, role="Admin", name="Admin", username="admin", program="FTTH",
        )
        admin_request.state.session_program = "FTTH"
        create_data = site_transfer_api.SiteTransferCreate(
            program="FTTH", from_site_id=1, to_site_id=2,
            approver_user_id=1,
            items=[site_transfer_api.TransferLineCreate(product_id=1, quantity=1, uom="M")],
            request_token="admin-write-transfer-create-0001",
        )
        action_data = site_transfer_api.SiteTransferDecisionIn(program="FTTH")
        dispatch_data = site_transfer_api.SiteTransferDispatchIn(
            program="FTTH", request_token="admin-write-transfer-dispatch-001",
        )
        receipt_data = site_transfer_api.SiteTransferReceiptIn(
            program="FTTH", request_token="admin-write-transfer-receipt-001",
            items=[site_transfer_api.TransferReceiptLine(transfer_item_id=1, quantity=1, uom="M")],
        )
        correction_data = site_transfer_api.SiteTransferCorrectionIn(
            program="FTTH", request_token="admin-write-transfer-correction-01", note="test correction",
        )

        class QueryStub:
            def filter_by(self, **_kwargs): return self
            def order_by(self, *_args): return self
            def first(self): return None

        admin_create = endpoints["/api/warehouse/site-transfers"]
        with patch.dict(os.environ, {"SITE_INVENTORY_ADMIN_WRITE_ENABLED": "false"}, clear=True), \
             patch.object(site_transfer_api, "create_transfer") as create:
            with self.assertRaises(HTTPException) as denied:
                admin_create(create_data, admin_request, SimpleNamespace(begin=nullcontext))
            self.assertEqual(denied.exception.status_code, 403)
            create.assert_not_called()

        admin_approve = endpoints["/api/warehouse/site-transfers/{transfer_id}/approve"]
        with patch.dict(os.environ, {"SITE_INVENTORY_ADMIN_WRITE_ENABLED": "false"}, clear=True), \
             patch.object(site_transfer_api, "decide_transfer_approval") as decide:
            with self.assertRaises(HTTPException) as denied:
                admin_approve(41, action_data, admin_request, SimpleNamespace(begin=nullcontext))
            self.assertEqual(denied.exception.status_code, 403)
            decide.assert_not_called()

        transfer_view = {"id": 41, "approval": {"created_by_user_id": 88, "approver_user_id": 101}}
        requester_cases = [
            ("/api/warehouse/site-transfers", create_data, "create_transfer",
             lambda endpoint, db, data: endpoint(data, creator_request, db), SimpleNamespace(id=41, program="FTTH")),
            ("/api/warehouse/site-transfers/{transfer_id}/approve", action_data, "decide_transfer_approval",
             lambda endpoint, db, data: endpoint(41, data, manager_request, db), SimpleNamespace(id=41, program="FTTH")),
            ("/api/warehouse/site-transfers/{transfer_id}/dispatch", dispatch_data, "dispatch_transfer",
             lambda endpoint, db, data: endpoint(41, data, creator_request, db), SimpleNamespace(id=41, program="FTTH")),
            ("/api/warehouse/site-transfers/{transfer_id}/receipts", receipt_data, "receive_transfer",
             lambda endpoint, db, data: endpoint(41, data, manager_request, db), SimpleNamespace(transfer_id=41)),
        ]
        for path, data, service_name, invoke, result in requester_cases:
            begin_calls = []
            db = SimpleNamespace(begin=lambda: begin_calls.append(True) or nullcontext(), query=lambda *_: QueryStub())
            with self.subTest(path=path), \
                 patch.dict(os.environ, {"SITE_INVENTORY_ADMIN_WRITE_ENABLED": "false"}, clear=True), \
                 patch.object(site_transfer_api, service_name, return_value=result) as service, \
                 patch.object(site_transfer_api, "get_transfer", return_value=transfer_view):
                response = invoke(endpoints[path], db, data)
                self.assertTrue(response["success"])
                service.assert_called_once()
                self.assertEqual(begin_calls, [True])

        admin_correction_cases = [
            ("/api/warehouse/site-transfers/{transfer_id}/corrections/receipts/{receipt_item_id}/reverse",
             lambda db: endpoints["/api/warehouse/site-transfers/{transfer_id}/corrections/receipts/{receipt_item_id}/reverse"](
                 41, 51, correction_data, admin_request, db), "reverse_transfer_receipt", SimpleNamespace(id=61, program="FTTH")),
            ("/api/warehouse/site-transfers/{transfer_id}/corrections/dispatch/reverse",
             lambda db: endpoints["/api/warehouse/site-transfers/{transfer_id}/corrections/dispatch/reverse"](
                 41, correction_data, admin_request, db), "reverse_transfer_dispatch", SimpleNamespace(id=62, program="FTTH")),
        ]
        for path, invoke, service_name, result in admin_correction_cases:
            db = SimpleNamespace(begin=lambda: nullcontext(), query=lambda *_: QueryStub())
            with self.subTest(path=path), \
                 patch.dict(os.environ, {"SITE_INVENTORY_ADMIN_WRITE_ENABLED": "false"}, clear=True), \
                 patch.object(site_transfer_api, service_name, return_value=result) as service, \
                 patch.object(site_transfer_api, "get_transfer", return_value=transfer_view):
                response = invoke(db)
                self.assertTrue(response["success"])
                service.assert_called_once()


if __name__ == "__main__":
    unittest.main()
