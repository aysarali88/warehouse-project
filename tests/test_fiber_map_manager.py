import asyncio
import os
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from starlette.requests import Request

TEST_DB_PATH = Path(tempfile.gettempdir()) / f"fiber-map-manager-{os.getpid()}.db"
os.environ["APP_ENV"] = "test"
os.environ["TEST_DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH.as_posix()}"
os.environ["FTTH_DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH.as_posix()}"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DB_PATH.as_posix()}"
os.environ["ODN_ROLLOUT_READONLY_DATABASE_URL"] = f"sqlite:///file:{TEST_DB_PATH.as_posix()}?mode=ro&uri=true"
os.environ.pop("SR_DATABASE_URL", None)
os.environ["SESSION_SECRET"] = "isolated-test-session-secret-at-least-thirty-two-characters-long"

import main
from database import SessionLocal, same_database_login


class FiberMapManagerTests(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        main.clear_rollout_db_cache()
        main.engine.dispose()
        if main.odn_rollout_readonly_engine is not None:
            main.odn_rollout_readonly_engine.dispose()
        try:
            TEST_DB_PATH.unlink()
        except FileNotFoundError:
            pass

    def setUp(self):
        if main.engine.dialect.name != "sqlite":
            raise RuntimeError("Tests must use an isolated SQLite database, never production.")
        self.db = SessionLocal()
        self.db.query(main.AuditLog).delete()
        self.db.query(main.FiberMapArea).delete()
        self.db.query(main.RolloutRecord).filter(main.RolloutRecord.area == "Test Map Manager").delete(synchronize_session=False)
        boxes = []
        for splitter in range(1, 4):
            boxes.append({
                "Area": "Test Map Manager",
                "Zone": "Test Map Manager",
                "City": "Tripoli",
                "Related to XBOX": "X1",
                "XBOX": "X-BOX01",
                "Part": "Part01",
                "Hub": "H1",
                "Line": 1,
                "Splitter": splitter,
                "Box code": f"H1-L1-S{splitter}",
                "Box type": "SUB BOX" if splitter < 3 else "END BOX",
                "Real length m": "",
                "Cable length m": 50,
                "Material type": "Single-Core Distribution Cable_50m",
                "dB": "",
            })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Test Map Manager",
            city="Tripoli",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()
        main.clear_rollout_db_cache()
        main.ROLLOUT_CODE_REFERENCE_CACHE.clear()
        self.request = self.make_request("Admin")

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_bera_w_taleem_x2_qlc_routes_are_added_once_with_planned_lengths(self):
        reference = main.load_fiber_map_reference(self.db, "FTTH")
        expected = {
            "X2-H1": 300,
            "X2-H3": 300,
            "X2-H5": 500,
            "X2-H7": 500,
            "X2-H9": 500,
        }

        def bera_x2_routes():
            return [
                row for row in reference["routes"]
                if main.rollout_area_key(main.first_value(row, "Area", "Zone", default="")) == main.rollout_area_key("Bera W Taleem")
                and main.rollout_xbox_key(main.first_value(row, "Related to XBOX", "XBOX", default="")) == "X2"
                and main.first_value(row, "Route code", default="") in expected
            ]

        routes = bera_x2_routes()
        self.assertEqual({row["Route code"]: row["Cable length m"] for row in routes}, expected)
        self.assertEqual(sum(row["Cable length m"] for row in routes), 2100)
        x2_parts = {
            row["Part"]
            for row in reference["boxes"]
            if main.rollout_area_key(main.first_value(row, "Area", "Zone", default="")) == main.rollout_area_key("Bera W Taleem")
            and main.rollout_xbox_key(main.first_value(row, "Related to XBOX", "XBOX", default="")) == "X2"
        }
        self.assertEqual(x2_parts, {"Part01"})
        self.assertTrue(all(row["Part"] in x2_parts for row in routes))

        main.add_bera_w_taleem_x2_qlc_routes(reference)
        self.assertEqual(len(bera_x2_routes()), len(expected))

    def test_odn_api_uses_a_separate_sqlite_read_only_database_connection(self):
        self.assertIsNotNone(main.odn_rollout_readonly_engine)
        self.assertIsNot(main.odn_rollout_readonly_engine, main.engine)
        db = main.get_odn_rollout_readonly_sessionmaker()()
        try:
            self.assertGreaterEqual(db.query(main.RolloutRecord).count(), 0)
            with self.assertRaises(OperationalError):
                db.execute(main.text("DELETE FROM rollout_records"))
                db.commit()
        finally:
            db.rollback()
            db.close()

    def test_readonly_rollout_dsn_must_not_reuse_the_application_database_login(self):
        app_dsn = "postgresql+psycopg://warehouse_app:pw1@db.example.test:5432/warehouse"
        same_login = "postgresql://warehouse_app:pw2@db.example.test/warehouse"
        reader_login = "postgresql://odn_rollout_reader:pw3@db.example.test/warehouse"
        self.assertTrue(same_database_login(app_dsn, same_login))
        self.assertFalse(same_database_login(app_dsn, reader_login))

    def test_area_builder_preserves_one_decimal_actual_cable_lengths(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append(["X-Box", "Hub", "From", "To Hub", "QLC actual (m)", "QLC precon (m)"])
        hub_index.append(["X1", "X1-H1", "X1", "X1-H2", 432.171714, 500])
        hub_index.append(["X1", "X1-H2", "X1-H1", None, 156.383944, 200])

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append(["Sub box", "Hub", "X-Box", "Line", "Sequence", "Actual length (m)", "Precon length (m)", "Splitter"])
        cable_data.append(["H1-L1-S1", "X1-H1", "X1", "L1", 1, 38, 80, "1:9"])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Test Area", "Misurata")
        actual_by_route = {row["Route code"]: row["Real length m"] for row in payload["routes"]}

        self.assertEqual(actual_by_route, {"X1-H1": 432.2, "H1-H2": 156.4})
        self.assertEqual(payload["boxes"][0]["Real length m"], 38)

    def test_area_builder_derives_end_box_from_final_splitter_and_hub_subbox_count(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append(["X-Box", "Hub", "From", "To Hub", "QLC actual (m)", "QLC precon (m)", "Sub boxes"])
        hub_index.append(["X1", "X1H1", "X1", "X1H2", 40, 50, 3])

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append(["Sub box", "Hub", "X-Box", "Line", "Sequence", "Actual length (m)", "Precon length (m)", "Splitter"])
        for sequence in range(1, 5):
            cable_data.append([f"X1H1-L1-S{sequence}", "X1H1", "X1", "L1", sequence, 40, 50, None])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Test Area", "Tripoli")

        self.assertEqual([row["Box type"] for row in payload["boxes"]], ["SUB BOX"] * 3 + ["END BOX"])

    def test_area_builder_applies_explicit_al_dhel_x4_h1_h2_length(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append(["X-Box", "Hub", "From", "To Hub", "QLC actual (m)", "QLC precon (m)", "Sub boxes"])
        hub_index.append(["X4", "X4H2", "X4H1", "X4H3", 135.2925, None, 1])

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append(["Sub box", "Hub", "X-Box", "Line", "Sequence", "Actual length (m)", "Precon length (m)", "Splitter"])
        cable_data.append(["X4H2-L1-S1", "X4H2", "X4", "L1", 1, 20, 50, None])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Al-Dhel Street", "Tripoli")

        self.assertEqual(payload["routes"][0]["Route code"], "H1-H2")
        self.assertEqual(payload["routes"][0]["Cable length m"], 150)
        self.assertEqual(payload["routes"][0]["Real length m"], 135.3)

    def test_area_builder_imports_mansoura_structured_edge_workbook_and_end_codes(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append([
            "X-Box", "Hub", "Parent node", "Cascade depth", "QLC actual (m)",
            "Selected QLC SKU (m)", "Source QLC SKU (m)", "Distribution lines",
            "SUB boxes", "END boxes", "Total boxes",
        ])
        hub_index.append(["X2", "H11", "X2", 1, 132.908, 150, 150, 1, 2, 2, 4])
        hub_index.append(["X2", "H12", "X2", 1, 479.346, 500, 500, 1, 2, 2, 4])
        workbook.create_sheet("X2 H10-H11")
        workbook.create_sheet("X2 H12-H13")

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append(["Cable type", "X-Box", "Hub", "Line", "From", "To", "Actual length (m)", "Source SKU (m)", "Selected SKU (m)"])
        cable_data.append(["QLC 4-core", "X2", "H11", None, "X2", "X2-H11", 132.908, 150, 150])
        cable_data.append(["QLC 4-core", "X2", "H12", None, "X2", "X2-H12", 479.346, 500, 500])
        for hub in ("H11", "H12"):
            previous = f"X2-{hub}"
            for sequence in range(1, 5):
                code = f"X2-{hub}-L1-S{sequence}"
                cable_data.append(["Distribution 1-core", "X2", hub, "L1", previous, code, 38.25, 50, 50])
                previous = code

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Mansoura", "Tripoli")
        box_types = {row["Box code"]: row["Box type"] for row in payload["boxes"]}

        self.assertEqual(payload["summary"], {
            "xboxes": 1,
            "hubs": 2,
            "sub_end_boxes": 8,
            "distribution_meters": 400,
            "core_meters": 650,
            "total_cable_meters": 1050,
        })
        self.assertEqual(box_types["H11-L1-S3"], "END BOX")
        self.assertEqual(box_types["H11-L1-S4"], "END BOX")
        self.assertEqual(box_types["H12-L1-S1"], "END BOX")
        self.assertEqual(box_types["H12-L1-S4"], "END BOX")
        self.assertEqual(sum(value == "END BOX" for value in box_types.values()), 4)

    def test_area_builder_accepts_sub_end_box_header_for_interactive_map(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append([
            "X-Box", "Hub", "From", "To Hub", "QLC actual (m)", "QLC precon (m)",
            "Lines", "SUB/END boxes", "Hub output (dBm)", "Best cumulative loss (dB)",
            "Worst cumulative loss (dB)",
        ])
        hub_index.append(["X1", "X1-H1", "X1", "X1-H2", 306.774, 500, 1, 4, -1.56, 21.0, 26.1])
        hub_index.append(["X1", "X1-H2", "X1-H1", None, 131.978, 150, 1, 1, -2.30, 21.7, 26.8])
        workbook.create_sheet("X1 H1-H2")

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append([
            "Cable FID", "SUB/END box", "Hub", "X-Box", "Line", "Sequence",
            "Actual length (m)", "Precon length (m)", "Splitter", "Cumulative loss (dB)",
        ])
        for sequence in range(1, 5):
            cable_data.append([
                400 + sequence, f"X1-H1-L1-S{sequence}", "X1-H1", "X1", "L1", sequence,
                30 + sequence, 50, "1:8" if sequence == 4 else "1:9", 20 + sequence,
            ])
        cable_data.append([405, "X1-H2-L1-S1", "X1-H2", "X1", "L1", 1, 25, 100, "1:8", 22])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Ras Ali", "Misurata")
        box_types = {row["Box code"]: row["Box type"] for row in payload["boxes"]}

        self.assertEqual(payload["summary"], {
            "xboxes": 1,
            "hubs": 2,
            "sub_end_boxes": 5,
            "distribution_meters": 300,
            "core_meters": 650,
            "total_cable_meters": 950,
        })
        self.assertEqual(box_types["H1-L1-S4"], "END BOX")
        self.assertEqual(box_types["H2-L1-S1"], "END BOX")
        self.assertEqual(sum(value == "END BOX" for value in box_types.values()), 2)
        self.assertEqual({row["Route code"] for row in payload["routes"]}, {"X1-H1", "H1-H2"})

    def test_area_builder_accepts_compact_cable_data_headers_and_preserves_optical_values(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append(["X-Box", "Hub", "From", "To Hub", "QLC actual (m)", "QLC precon (m)", "Sub boxes"])
        hub_index.append(["X1", "X1-H1", "X1", None, 45, 50, 2])

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append([
            "SUB/END", "X-Box", "HUB", "Line", "Sequence", "Type", "Actual (m)",
            "Precon (m)", "Cumulative loss (dB)", "ATB output (dBm)",
        ])
        cable_data.append(["SUB", "X1", "X1-H1", "L1", 1, "1:8", 30, 50, 22.5, -5.1])
        cable_data.append(["SUB", "X1", "X1-H1", "L1", 2, "1:9", 32, 80, 23.2, -5.7])
        cable_data.append(["END", "X1", "X1-H1", "L1", 3, "1:8", 33, 100, 24.0, -6.2])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Test Area", "Misurata")

        self.assertEqual([row["Box type"] for row in payload["boxes"]], ["SUB BOX", "SUB BOX", "END BOX"])
        self.assertEqual([row["dB"] for row in payload["boxes"]], [22.5, 23.2, 24.0])
        self.assertEqual([row["ATB output (dBm)"] for row in payload["boxes"]], [-5.1, -5.7, -6.2])
        self.assertEqual(payload["summary"], {
            "xboxes": 1,
            "hubs": 1,
            "sub_end_boxes": 3,
            "distribution_meters": 230,
            "core_meters": 50,
            "total_cable_meters": 280,
        })

    def test_area_builder_imports_awlad_abushala_headers_summary_and_compact_parts(self):
        workbook = main.Workbook()
        hub_index = workbook.active
        hub_index.title = "Hub Index"
        hub_index.append(["Network Schematics"])
        hub_index.append([])
        hub_index.append(["Topology notes"])
        hub_index.append([])
        hub_index.append([
            "X-Box", "HUB", "From", "To HUB", "QLC actual (m)", "QLC precon (m)",
            "Lines", "SUB/END boxes", "HUB output (dBm)", "Loss to HUB (dB)", "HUB cascade order",
        ])
        hub_index.append(["X1", "X1-H1", "X1", "X1-H2", 45, 50, 1, 2, -2.1, 7.1, 1])
        hub_index.append(["X1", "X1-H2", "X1-H1", None, 80, 80, 1, 1, -2.9, 7.9, 2])
        hub_index.append([])
        hub_index.append(["X-Boxes", "HUBs", "SUB boxes", "END boxes", "Distribution lines"])
        hub_index.append([1, 2, 1, 2, 2])
        workbook.create_sheet("X1-H1-H2")

        cable_data = workbook.create_sheet("Cable Data")
        cable_data.append(["Distribution Cable and SUB Power Data"])
        cable_data.append([])
        cable_data.append(["Actual and preconnected lengths; optical values are included."])
        cable_data.append([])
        cable_data.append([
            "SUB/END", "X-Box", "HUB", "Line", "Sequence", "Type", "Actual (m)",
            "Precon (m)", "Cumulative loss (dB)", "ATB output (dBm)",
        ])
        cable_data.append(["H1-L1-S1", "X1", "X1-H1", "X1-H1-L1", 1, "SUB", 12.5, 50, 23.4, -20.0])
        cable_data.append(["H1-L1-S2", "X1", "X1-H1", "X1-H1-L1", 2, "END", 20, 50, 25.5, -22.0])
        cable_data.append(["H2-L1-S1", "X1", "X1-H2", "X1-H2-L1", 1, "END", 25, 80, 23.0, -20.0])

        contents = BytesIO()
        workbook.save(contents)
        payload = main.build_area_map_from_workbook(contents.getvalue(), "Awlad Abushala", "Misurata")

        self.assertEqual(payload["summary"], {
            "xboxes": 1,
            "hubs": 2,
            "sub_end_boxes": 3,
            "distribution_meters": 180,
            "core_meters": 130,
            "total_cable_meters": 310,
        })
        self.assertEqual({row["Part"] for row in payload["boxes"]}, {"X1 H1-H2"})
        self.assertEqual({row["Part"] for row in payload["routes"]}, {"X1 H1-H2"})
        self.assertEqual(
            {row["Box code"]: row["Box type"] for row in payload["boxes"]},
            {"H1-L1-S1": "SUB BOX", "H1-L1-S2": "END BOX", "H2-L1-S1": "END BOX"},
        )
        self.assertEqual([row["dB"] for row in payload["boxes"]], [23.4, 25.5, 23.0])
        self.assertEqual([row["ATB output (dBm)"] for row in payload["boxes"]], [-20.0, -22.0, -20.0])

    @staticmethod
    def make_request(role, program="FTTH"):
        return Request({
            "type": "http",
            "method": "POST",
            "path": "/api/warehouse/fiber-map-manager/change",
            "headers": [],
            "query_string": b"",
            "state": {
                "program": program,
                "current_user": SimpleNamespace(role=role, name="Test Admin", username="testadmin"),
            },
        })

    def test_delete_and_readd_multiple_codes_round_trip_through_database(self):
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        self.assertIn("X1", [row["xbox"] for row in area["topology"]])
        self.assertIn(50, area["cable_lengths"])
        selected = area["active"][:2]
        payload = main.FiberMapChangeIn(
            area=area["name"],
            action="delete",
            selections=[{"xbox": row["xbox"], "code": row["code"]} for row in selected],
            expected_revision=area["revision"],
        )
        result = main.fiber_map_manager_change(payload, self.request, self.db)
        self.assertEqual(result["changed"], len(selected))

        updated_area = next(
            row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"]
            if row["name"] == area["name"]
        )
        active_keys = {(row["xbox"], main.rollout_code_key(row["code"])) for row in updated_area["active"]}
        for row in selected:
            self.assertNotIn((row["xbox"], main.rollout_code_key(row["code"])), active_keys)

        stale = main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": row["xbox"], "code": row["code"], "box_type": row["box_type"], "cable_length_m": row["cable_length_m"]} for row in selected],
            expected_revision=area["revision"],
        )
        with self.assertRaises(HTTPException) as conflict:
            main.fiber_map_manager_change(stale, self.request, self.db)
        self.assertEqual(conflict.exception.status_code, 409)

        delete_payload = main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": row["xbox"], "code": row["code"], "box_type": row["box_type"], "cable_length_m": row["cable_length_m"]} for row in selected],
            expected_revision=updated_area["revision"],
        )
        added = main.fiber_map_manager_change(delete_payload, self.request, self.db)
        self.assertEqual(added["changed"], len(selected))
        final_area = next(
            row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"]
            if row["name"] == area["name"]
        )
        final_keys = {(row["xbox"], main.rollout_code_key(row["code"])) for row in final_area["active"]}
        for row in selected:
            self.assertIn((row["xbox"], main.rollout_code_key(row["code"])), final_keys)
        field_codes = main.rollout_code_reference_rows(self.db, "FTTH")
        for row in selected:
            related = [item for item in field_codes if item["area"] == "Test Map Manager" and item["xbox"] == row["xbox"] and main.rollout_code_key(item["code"]) == main.rollout_code_key(row["code"])]
            self.assertEqual({item["type"] for item in related}, {"box", "cable"})

    def test_requester_can_add_and_delete_map_boxes(self):
        request = self.make_request("Requester")
        options = main.fiber_map_manager_get_options(request, self.db)
        self.assertEqual(options.status_code, 200)
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        selected = area["active"][0]
        removed = main.fiber_map_manager_change(main.FiberMapChangeIn(
            area=area["name"],
            action="delete",
            selections=[{"xbox": selected["xbox"], "code": selected["code"]}],
            expected_revision=area["revision"],
        ), request, self.db)
        self.assertEqual(removed["changed"], 1)
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == area["name"])
        restored = main.fiber_map_manager_change(main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": selected["xbox"], "code": selected["code"], "box_type": selected["box_type"], "cable_length_m": selected["cable_length_m"]}],
            expected_revision=updated["revision"],
        ), request, self.db)
        self.assertEqual(restored["changed"], 1)

    def test_requester_can_record_missing_box_and_cable_without_changing_map_design(self):
        request = self.make_request("Requester")
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        selected = area["active"][0]
        payload = main.FiberMapMissingInstallIn(
            area=area["name"],
            expected_revision=area["revision"],
            submission_key="test-install-submission-0001",
            entries=[{"xbox": selected["xbox"], "code": selected["code"], "cable_length_m": 37.5}],
        )

        result = main.fiber_map_manager_install_missing(payload, request, self.db)

        self.assertFalse(result["replayed"])
        self.assertEqual(result["changed"], 1)
        self.assertEqual(len(result["records"]), 2)
        box = next(row for row in result["records"] if row["box code"])
        cable = next(row for row in result["records"] if row["cable code"])
        self.assertEqual(box["box code"], selected["code"])
        self.assertEqual(box["actual"], 1)
        self.assertEqual(cable["cable code"], selected["code"])
        self.assertEqual(cable["material type"], "Single-Core Distribution Cable_37.5m")
        self.assertEqual(cable["actual"], 1)

        map_after = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == area["name"])
        self.assertEqual(map_after["revision"], area["revision"])
        self.assertEqual(map_after["active"], area["active"])

        replay = main.fiber_map_manager_install_missing(payload, request, self.db)
        self.assertTrue(replay["replayed"])
        self.assertEqual(len(replay["records"]), 2)
        self.assertEqual(
            self.db.query(main.RolloutRecord).filter(main.RolloutRecord.area == area["name"]).count(),
            2,
        )

        duplicate = main.FiberMapMissingInstallIn(
            area=area["name"],
            expected_revision=area["revision"],
            submission_key="test-install-submission-0002",
            entries=[{"xbox": selected["xbox"], "code": selected["code"], "cable_length_m": 37.5}],
        )
        with self.assertRaises(HTTPException) as conflict:
            main.fiber_map_manager_install_missing(duplicate, request, self.db)
        self.assertEqual(conflict.exception.status_code, 409)

    def test_management_cannot_record_missing_box_installations(self):
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        selected = area["active"][0]
        payload = main.FiberMapMissingInstallIn(
            area=area["name"],
            expected_revision=area["revision"],
            submission_key="test-install-submission-0003",
            entries=[{"xbox": selected["xbox"], "code": selected["code"], "cable_length_m": 37.5}],
        )
        with self.assertRaises(HTTPException) as denied:
            main.fiber_map_manager_install_missing(payload, self.make_request("Management"), self.db)
        self.assertEqual(denied.exception.status_code, 403)

    def test_management_role_cannot_change_map(self):
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["active"])
        payload = main.FiberMapChangeIn(
            area=area["name"],
            action="delete",
            selections=[{"xbox": area["active"][0]["xbox"], "code": area["active"][0]["code"]}],
            expected_revision=area["revision"],
        )
        with self.assertRaises(HTTPException) as denied:
            main.fiber_map_manager_change(payload, self.make_request("Management"), self.db)
        self.assertEqual(denied.exception.status_code, 403)

    def test_requester_map_access_is_limited_to_ftth(self):
        with self.assertRaises(HTTPException) as denied:
            main.fiber_map_manager_get_options(self.make_request("Requester", "SINGLE_RAN"), self.db)
        self.assertEqual(denied.exception.status_code, 403)

    def test_generated_code_adds_to_map_and_field_entry_without_catalog_row(self):
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        payload = main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": "X1", "code": "H1-L1-S4", "box_type": "END BOX", "cable_length_m": 37.5}],
            expected_revision=area["revision"],
        )
        result = main.fiber_map_manager_change(payload, self.request, self.db)
        self.assertEqual(result["changed"], 1)
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        self.assertIn(("X1", "H1L1S4"), {(row["xbox"], main.rollout_code_key(row["code"])) for row in updated["active"]})
        field_rows = main.rollout_code_reference_rows(self.db, "FTTH")
        selected = [row for row in field_rows if row["area"] == "Test Map Manager" and row["xbox"] == "X1" and main.rollout_code_key(row["code"]) == "H1L1S4"]
        self.assertEqual({row["type"] for row in selected}, {"box", "cable"})
        self.assertTrue(all(row["cable_length_m"] == 37.5 for row in selected))
        saved_map = self.db.query(main.FiberMapArea).filter(main.FiberMapArea.area == "Test Map Manager").one()
        saved_boxes = json.loads(saved_map.design_data)["boxes"]
        added_box = next(row for row in saved_boxes if row["Box code"] == "H1-L1-S4")
        self.assertEqual(added_box["Material type"], "Single-Core Distribution Cable_37.5m")

    def test_generated_code_supports_fifth_splitter_and_ras_ammar_h13_l4(self):
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        payload = main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": "X1", "code": "H1-L1-S5", "box_type": "SUB BOX", "cable_length_m": 50}],
            expected_revision=area["revision"],
        )
        result = main.fiber_map_manager_change(payload, self.request, self.db)
        self.assertEqual(result["changed"], 1)
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Ras Ammar", "X1", "H13", "L4"))
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Test Map Manager")
        self.assertIn(("X1", "H1L1S5"), {(row["xbox"], main.rollout_code_key(row["code"])) for row in updated["active"]})

    def test_ras_ammar_map_builder_caps_new_boxes_at_s4(self):
        ras_ammar_boxes = [{
            "Area": "Ras Ammar",
            "Zone": "Ras Ammar",
            "City": "Misurata",
            "Related to XBOX": "X2",
            "XBOX": "X-BOX02",
            "Part": "Part01",
            "Hub": "H6",
            "Line": 2,
            "Splitter": splitter,
            "Box code": f"H6-L2-S{splitter}",
            "Box type": "SUB BOX",
            "Real length m": "",
            "Cable length m": 50,
            "Material type": "Single-Core Distribution Cable_50m",
            "dB": "",
        } for splitter in range(1, 4)]
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Ras Ammar",
            city="Misurata",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": ras_ammar_boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()
        main.clear_rollout_db_cache()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Ras Ammar")
        self.assertEqual(area["max_splitter"], 4)
        self.assertEqual(main.fiber_map_manager_splitter_limit("Ras Ammar"), 4)
        self.assertEqual(main.fiber_map_manager_splitter_limit("Test Map Manager"), 5)
        before = area["active"]

        with self.assertRaises(HTTPException) as rejected:
            main.fiber_map_manager_change(main.FiberMapChangeIn(
                area=area["name"],
                action="add",
                selections=[{"xbox": "X2", "code": "H6-L2-S5", "box_type": "END BOX", "cable_length_m": 50}],
                expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(rejected.exception.status_code, 400)
        unchanged = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Ras Ammar")
        self.assertEqual(unchanged["active"], before)

        added = main.fiber_map_manager_change(main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[{"xbox": "X2", "code": "H6-L2-S4", "box_type": "END BOX", "cable_length_m": 100.0}],
            expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertEqual(added["changed"], 1)
        final_area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Ras Ammar")
        self.assertIn(("X2", "H6L2S4"), {(row["xbox"], main.rollout_code_key(row["code"])) for row in final_area["active"]})
        saved_map = self.db.query(main.FiberMapArea).filter(main.FiberMapArea.area == "Ras Ammar").one()
        saved_boxes = json.loads(saved_map.design_data)["boxes"]
        added_box = next(row for row in saved_boxes if row["Box code"] == "H6-L2-S4")
        self.assertEqual(added_box["Material type"], "Single-Core Distribution Cable_100m")
        added_box["Material type"] = "Single-Core Distribution Cable_100.0m"
        saved_map.design_data = json.dumps({"boxes": saved_boxes, "routes": []})
        self.db.commit()
        main.ROLLOUT_CODE_REFERENCE_CACHE.clear()
        field_code = next(
            row for row in main.rollout_code_reference_rows(self.db, "FTTH")
            if row["area"] == "Ras Ammar" and row["code"] == "H6-L2-S4" and row["type"] == "cable"
        )
        self.assertEqual(field_code["material_type"], "Single-Core Distribution Cable_100m")
        self.assertIn("100.0m", self.db.query(main.FiberMapArea).filter(main.FiberMapArea.area == "Ras Ammar").one().design_data)

    def test_rollout_cable_material_label_formats_integral_and_decimal_lengths(self):
        self.assertEqual(
            main.normalize_rollout_cable_material_type("Single-Core Distribution Cable_100.0m"),
            "Single-Core Distribution Cable_100m",
        )
        self.assertEqual(
            main.normalize_rollout_cable_material_type("Single-Core Distribution Cable_100.50m"),
            "Single-Core Distribution Cable_100.5m",
        )
        record, _ = main.upsert_rollout_record({
            "ID": "RDP-FORMAT-1",
            "material type": "Single-Core Distribution Cable_100.0m",
        }, self.db)
        self.assertEqual(record.material_type, "Single-Core Distribution Cable_100m")
        self.assertEqual(main.row_to_record(record)["material type"], "Single-Core Distribution Cable_100m")
        legacy_record = main.RolloutRecord(record_id="RDP-FORMAT-OLD", material_type="Single-Core Distribution Cable_100.0m")
        self.assertEqual(main.row_to_record(legacy_record)["material type"], "Single-Core Distribution Cable_100m")
        self.assertEqual(legacy_record.material_type, "Single-Core Distribution Cable_100.0m")

    def test_odn_rollout_readonly_api_requires_token_and_pages_one_selected_region(self):
        previous_token = os.environ.get("ODN_ROLLOUT_READONLY_API_TOKEN")
        test_token = "local-test-only-token-long-enough-32-chars"
        os.environ["ODN_ROLLOUT_READONLY_API_TOKEN"] = test_token
        city = "ODN Integration Test City"
        district = "ODN Integration Test District"
        self.db.add_all([
            main.RolloutRecord(record_id="odn-test-box", city=city, area=district, item="HUB Box", related_to_xbox="X1", box_code="H1"),
            main.RolloutRecord(record_id="odn-test-cable", city=city, area=district, item="Cable", related_to_xbox="X1", cable_code="X1-H1-H2", material_type="4-Core MPO 100m"),
            main.RolloutRecord(record_id="odn-test-other-area", city=city, area="Different District", item="HUB Box", related_to_xbox="X1", box_code="H9"),
        ])
        self.db.commit()

        def request_with_token(token):
            headers = [] if token is None else [(b"x-odn-read-token", token.encode("utf-8"))]
            return Request({"type": "http", "method": "GET", "headers": headers, "query_string": b""})

        try:
            with self.assertRaises(HTTPException) as unauthorized:
                main.odn_rollout_readonly(request_with_token("wrong-token"), scope="areas")
            self.assertEqual(unauthorized.exception.status_code, 401)

            areas_response = main.odn_rollout_readonly(request_with_token(test_token), scope="areas")
            self.assertEqual(areas_response.headers["cache-control"], "no-store")
            areas = json.loads(areas_response.body)
            area = next(row for row in areas["areas"] if row["city"] == city and row["district"] == district)
            self.assertEqual(area["boxCount"], 1)
            self.assertEqual(area["cableCount"], 1)

            page_response = main.odn_rollout_readonly(
                request_with_token(test_token),
                scope="region", city=city, district=district, offset=0, limit=1,
            )
            page = json.loads(page_response.body)
            self.assertEqual(page["count"], 2)
            self.assertEqual(len(page["records"]), 1)
            self.assertTrue(page["hasMore"])
            self.assertEqual(page["records"][0]["Area"], district)

            async def send_request(token):
                headers = [(b"host", b"testserver")]
                if token is not None:
                    headers.append((b"x-odn-read-token", token.encode("utf-8")))
                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "GET", "scheme": "http", "path": "/api/integrations/odn-rollout",
                    "raw_path": b"/api/integrations/odn-rollout", "query_string": b"scope=areas",
                    "headers": headers, "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
                }
                messages = []

                async def receive():
                    return {"type": "http.request", "body": b"", "more_body": False}

                async def send(message):
                    messages.append(message)

                await main.app(scope, receive, send)
                body = b"".join(message.get("body", b"") for message in messages if message["type"] == "http.response.body")
                return next(message["status"] for message in messages if message["type"] == "http.response.start"), json.loads(body)

            status, response_body = asyncio.run(send_request(test_token))
            self.assertEqual(status, 200)
            self.assertTrue(response_body["success"])
            status, response_body = asyncio.run(send_request("wrong-token"))
            self.assertEqual(status, 401)
            self.assertEqual(response_body["detail"], "Invalid integration credentials")
        finally:
            self.db.query(main.RolloutRecord).filter(main.RolloutRecord.record_id.in_([
                "odn-test-box", "odn-test-cable", "odn-test-other-area",
            ])).delete(synchronize_session=False)
            self.db.commit()
            if previous_token is None:
                os.environ.pop("ODN_ROLLOUT_READONLY_API_TOKEN", None)
            else:
                os.environ["ODN_ROLLOUT_READONLY_API_TOKEN"] = previous_token

    def test_hay_andalus_z1_missing_lines_require_activation_before_add(self):
        boxes = []
        for xbox, hub in (("X4", "H3"), ("X1", "H1")):
            for line in range(1, 4):
                boxes.append({
                    "Area": "Hay Al Andalus Z1",
                    "Zone": "Hay Al Andalus Z1",
                    "City": "Tripoli",
                    "Related to XBOX": xbox,
                    "XBOX": f"X-BOX{xbox[1:]}",
                    "Part": f"{xbox}-Part01",
                    "Hub": hub,
                    "Line": line,
                    "Splitter": 1,
                    "Box code": f"{hub}-L{line}-S1",
                    "Box type": "SUB BOX",
                    "Real length m": "",
                    "Cable length m": 50,
                    "Material type": "Single-Core Distribution Cable_50m",
                    "dB": "",
                })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Hay Al Andalus Z1",
            city="Tripoli",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Hay Al Andalus Z1")
        for xbox, hub in (("X4", "H3"), ("X1", "H1")):
            hub_options = next(row for row in next(row for row in area["topology"] if row["xbox"] == xbox)["hubs"] if row["hub"] == hub)
            self.assertNotIn("L4", hub_options["lines"])
            candidate = next(row for row in area["line_candidates"] if row["xbox"] == xbox and row["hub"] == hub and row["line"] == "L4")
            self.assertFalse(candidate["enabled"])

        with self.assertRaises(HTTPException) as not_enabled:
            main.fiber_map_manager_change(main.FiberMapChangeIn(
                area=area["name"],
                action="add",
                selections=[{"xbox": "X1", "code": "H1-L4-S1", "box_type": "SUB BOX", "cable_length_m": 80}],
                expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(not_enabled.exception.status_code, 400)

        for xbox, hub in (("X4", "H3"), ("X1", "H1")):
            enabled = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox=xbox, hub=hub, line="L4", expected_revision=area["revision"],
            ), self.request, self.db)
            self.assertTrue(enabled["changed"])

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Hay Al Andalus Z1")
        for xbox, hub in (("X4", "H3"), ("X1", "H1")):
            hub_options = next(row for row in next(row for row in area["topology"] if row["xbox"] == xbox)["hubs"] if row["hub"] == hub)
            self.assertIn("L4", hub_options["lines"])

        result = main.fiber_map_manager_change(main.FiberMapChangeIn(
            area=area["name"],
            action="add",
            selections=[
                {"xbox": "X4", "code": "H3-L4-S1", "box_type": "SUB BOX", "cable_length_m": 80},
                {"xbox": "X1", "code": "H1-L4-S1", "box_type": "SUB BOX", "cable_length_m": 80},
            ],
            expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertEqual(result["changed"], 2)
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == area["name"])
        active = {(row["xbox"], main.rollout_code_key(row["code"])) for row in updated["active"]}
        self.assertIn(("X4", "H3L4S1"), active)
        self.assertIn(("X1", "H1L4S1"), active)
        field_rows = main.rollout_code_reference_rows(self.db, "FTTH")
        for xbox, code in (("X4", "H3L4S1"), ("X1", "H1L4S1")):
            selected = [row for row in field_rows if row["area"] == area["name"] and row["xbox"] == xbox and main.rollout_code_key(row["code"]) == code]
            self.assertEqual({row["type"] for row in selected}, {"box", "cable"})
        with self.assertRaises(HTTPException) as occupied:
            main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox="X1", hub="H1", line="L4", enabled=False, expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(occupied.exception.status_code, 409)

    def test_confirmed_line_candidates_are_exact_and_activation_creates_no_box_rows(self):
        expected = {
            ("rasammar", "X1", "H13", "L4"),
            ("hayalandaluszone1", "X1", "H1", "L4"),
            ("hayalandaluszone1", "X3", "H4", "L3"),
            ("hayalandaluszone1", "X3", "H4", "L4"),
            ("hayalandaluszone1", "X4", "H3", "L4"),
            ("hayalandaluszone1", "X4", "H8", "L4"),
            ("awladbaeoo", "X1", "H3", "L4"),
            ("awladbaeoo", "X1", "H7", "L4"),
            ("awladbaeoo", "X1", "H9", "L4"),
            ("awladbaeoo", "X1", "H11", "L3"),
            ("awladbaeoo", "X1", "H11", "L4"),
            ("awladbaeoo", "X2", "H9", "L4"),
            ("berawtaleem", "X1", "H1", "L4"),
            ("berawtaleem", "X1", "H3", "L4"),
            ("berawtaleem", "X1", "H5", "L4"),
            ("berawtaleem", "X1", "H7", "L4"),
            ("berawtaleem", "X2", "H7", "L4"),
            ("berawtaleem", "X2", "H8", "L4"),
            ("berawtaleem", "X2", "H9", "L4"),
            ("manqosh", "X1", "H10", "L4"),
            ("rwaisat", "X3", "H11", "L4"),
        }
        actual = {
            (area, xbox, hub, line)
            for area, xboxes in main.FIBER_MAP_MANAGER_LINE_CANDIDATES.items()
            for xbox, hubs in xboxes.items()
            for hub, lines in hubs.items()
            for line in lines
        }
        self.assertEqual(actual, expected)

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Hay Al Andalus Z1")
        candidates = {
            (row["xbox"], row["hub"], row["line"]): row
            for row in area["line_candidates"]
        }
        self.assertEqual(len(candidates), 5)
        self.assertTrue(all(not row["enabled"] for row in candidates.values()))
        saved_area_count = self.db.query(main.FiberMapArea).count()

        result = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X1", hub="H1", line="L4", expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertTrue(result["changed"])
        self.assertEqual(self.db.query(main.FiberMapArea).count(), saved_area_count)
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == area["name"])
        self.assertTrue(next(row for row in updated["line_candidates"] if row["xbox"] == "X1" and row["hub"] == "H1" and row["line"] == "L4")["enabled"])
        self.assertFalse(any(row["xbox"] == "X1" and main.rollout_code_key(row["code"]).startswith("H1L4") for row in updated["active"]))
        self.assertFalse(any(
            row["area"] == area["name"] and row["xbox"] == "X1" and main.rollout_code_key(row["code"]).startswith("H1L4")
            for row in main.rollout_code_reference_rows(self.db, "FTTH")
        ))

        disabled = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X1", hub="H1", line="L4", enabled=False, expected_revision=result["revision"],
        ), self.request, self.db)
        self.assertTrue(disabled["changed"])
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == area["name"])
        self.assertFalse(next(row for row in updated["line_candidates"] if row["xbox"] == "X1" and row["hub"] == "H1" and row["line"] == "L4")["enabled"])

    def test_manqosh_h10_l4_is_explicitly_activatable_for_s1_only(self):
        boxes = []
        for line in (1, 2, 3):
            boxes.append({
                "Area": "Manqosh",
                "Zone": "Manqosh",
                "City": "Misurata",
                "Related to XBOX": "X1",
                "XBOX": "X-BOX01",
                "Part": "X1-Part01",
                "Hub": "H10",
                "Line": line,
                "Splitter": 1,
                "Box code": f"H10-L{line}-S1",
                "Box type": "SUB BOX",
                "Real length m": "",
                "Cable length m": 50,
                "Material type": "Single-Core Distribution Cable_50m",
                "dB": "",
            })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Manqosh",
            city="Misurata",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Manqosh")
        candidate = next(row for row in area["line_candidates"] if row["xbox"] == "X1" and row["hub"] == "H10" and row["line"] == "L4")
        self.assertFalse(candidate["enabled"])
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Manqosh", "X1", "H10", "L4"))
        self.assertFalse(main.fiber_map_manager_can_add_empty_line("Manqosh", "X1", "H10", "L3"))
        rollout_count = self.db.query(main.RolloutRecord).filter_by(area="Manqosh").count()

        enabled = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area="Manqosh", xbox="X1", hub="H10", line="L4", expected_revision=area["revision"],
        ), self.request, self.db)
        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Manqosh")
        self.assertTrue(next(row for row in area["line_candidates"] if row["xbox"] == "X1" and row["hub"] == "H10" and row["line"] == "L4")["enabled"])
        self.assertIn("L4", next(row for row in next(row for row in area["topology"] if row["xbox"] == "X1")["hubs"] if row["hub"] == "H10")["lines"])

        result = main.fiber_map_manager_change(main.FiberMapChangeIn(
            area="Manqosh",
            action="add",
            selections=[{"xbox": "X1", "code": "H10-L4-S1", "box_type": "SUB BOX", "cable_length_m": 50}],
            expected_revision=enabled["revision"],
        ), self.request, self.db)
        self.assertEqual(result["changed"], 1)
        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Manqosh")
        self.assertIn(("X1", "H10L4S1"), {(row["xbox"], main.rollout_code_key(row["code"])) for row in updated["active"]})
        self.assertEqual(self.db.query(main.RolloutRecord).filter_by(area="Manqosh").count(), rollout_count)

    def test_rwaisat_x3_h11_l4_is_exposed_as_one_exact_missing_line(self):
        boxes = [{
            "Area": "Rwaisat",
            "Zone": "Rwaisat",
            "City": "Misurata",
            "Related to XBOX": "X3",
            "XBOX": "X-BOX03",
            "Part": "X3-Part01",
            "Hub": "H11",
            "Line": line,
            "Splitter": 1,
            "Box code": f"H11-L{line}-S1",
            "Box type": "SUB BOX",
            "Real length m": "",
            "Cable length m": 50,
            "Material type": "Single-Core Distribution Cable_50m",
            "dB": "",
        } for line in (1, 2, 3)]
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Rwaisat",
            city="Misurata",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Rwaisat")
        candidate = next(row for row in area["line_candidates"] if row["xbox"] == "X3" and row["hub"] == "H11" and row["line"] == "L4")
        self.assertFalse(candidate["enabled"])
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Rwaisat", "X3", "H11", "L4"))
        self.assertFalse(main.fiber_map_manager_can_add_empty_line("Rwaisat", "X3", "H10", "L4"))
        self.assertFalse(main.fiber_map_manager_can_add_empty_line("Rwaisat", "X3", "H11", "L3"))

    def test_mansoura_missing_lines_are_derived_from_current_hub_topology(self):
        boxes = []
        for xbox, hub, lines in (
            ("X1", "H12", (1, 3)),
            ("X1", "H13", (2,)),
            ("X2", "H5", (1, 2, 3, 4)),
        ):
            for line in lines:
                boxes.append({
                    "Area": "Mansoura",
                    "Zone": "Mansoura",
                    "City": "Misurata",
                    "Related to XBOX": xbox,
                    "XBOX": f"X-BOX{xbox[1:]}",
                    "Part": f"{xbox}-Part01",
                    "Hub": hub,
                    "Line": line,
                    "Splitter": 1,
                    "Box code": f"{hub}-L{line}-S1",
                    "Box type": "SUB BOX",
                    "Real length m": "",
                    "Cable length m": 50,
                    "Material type": "Single-Core Distribution Cable_50m",
                    "dB": "",
                })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Mansoura",
            city="Misurata",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Mansoura")
        candidates = {
            (row["xbox"], row["hub"], row["line"]): row
            for row in area["line_candidates"]
        }
        self.assertEqual(set(candidates), {
            ("X1", "H12", "L2"),
            ("X1", "H12", "L4"),
            ("X1", "H13", "L1"),
            ("X1", "H13", "L3"),
            ("X1", "H13", "L4"),
        })
        self.assertNotIn(("X1", "H12", "L1"), candidates)
        self.assertNotIn(("X1", "H13", "L2"), candidates)
        self.assertFalse(any(row["hub"] == "H99" for row in area["line_candidates"]))
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Mansoura", "X1", "H12", "L4"))
        with self.assertRaises(HTTPException) as unlisted:
            main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox="X9", hub="H99", line="L4", expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(unlisted.exception.status_code, 400)

        saved_area_count = self.db.query(main.FiberMapArea).count()
        result = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X1", hub="H12", line="L4", expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertTrue(result["changed"])
        self.assertEqual(self.db.query(main.FiberMapArea).count(), saved_area_count)

        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Mansoura")
        self.assertTrue(next(
            row for row in updated["line_candidates"]
            if row["xbox"] == "X1" and row["hub"] == "H12" and row["line"] == "L4"
        )["enabled"])
        self.assertFalse(any(
            main.rollout_code_key(row["code"]).startswith("H12L4") and row["xbox"] == "X1"
            for row in updated["active"]
        ))

    def test_al_dhel_missing_lines_are_derived_from_current_hub_topology(self):
        boxes = []
        for xbox, hub, lines in (
            ("X1", "H2", (1, 3)),
            ("X2", "H5", (1, 2, 3, 4)),
            ("X99", "H77", (1,)),
        ):
            for line in lines:
                boxes.append({
                    "Area": "Al-Dhel Street",
                    "Zone": "Al-Dhel Street",
                    "City": "Tripoli",
                    "Related to XBOX": xbox,
                    "XBOX": f"X-BOX{xbox[1:]}",
                    "Part": f"{xbox}-Part01",
                    "Hub": hub,
                    "Line": line,
                    "Splitter": 1,
                    "Box code": f"{hub}-L{line}-S1",
                    "Box type": "SUB BOX",
                    "Real length m": "",
                    "Cable length m": 50,
                    "Material type": "Single-Core Distribution Cable_50m",
                    "dB": "",
                })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Al-Dhel Street",
            city="Tripoli",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(
            row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"]
            if row["name"] == "Al-Dhel Street"
        )
        candidates = {
            (row["xbox"], row["hub"], row["line"]): row
            for row in area["line_candidates"]
        }
        self.assertEqual(set(candidates), {
            ("X1", "H2", "L2"),
            ("X1", "H2", "L4"),
            ("X99", "H77", "L2"),
            ("X99", "H77", "L3"),
            ("X99", "H77", "L4"),
        })
        self.assertFalse(any(row["xbox"] == "X1" and row["hub"] == "H1" for row in area["line_candidates"]))
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Al-Dhel Street", "X1", "H2", "L2"))

        with self.assertRaises(HTTPException) as unlisted:
            main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox="X5", hub="H1", line="L4", expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(unlisted.exception.status_code, 400)

        saved_box_count = len(boxes)
        result = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X1", hub="H2", line="L2", expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertTrue(result["changed"])
        saved_area = self.db.query(main.FiberMapArea).filter_by(area="Al-Dhel Street").one()
        self.assertEqual(len(json.loads(saved_area.design_data)["boxes"]), saved_box_count)

        updated = next(
            row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"]
            if row["name"] == "Al-Dhel Street"
        )
        enabled = next(
            row for row in updated["line_candidates"]
            if row["xbox"] == "X1" and row["hub"] == "H2" and row["line"] == "L2"
        )
        self.assertTrue(enabled["enabled"])
        self.assertFalse(any(
            main.rollout_code_key(row["code"]).startswith("H2L2") and row["xbox"] == "X1"
            for row in updated["active"]
        ))

    def test_noufline_missing_lines_are_derived_from_current_hub_topology(self):
        boxes = []
        for xbox, hub, lines in (
            ("X1", "H1", (1, 2, 3)),
            ("X2", "H5", (1, 2, 3, 4)),
            ("X2", "H7", (1, 2, 3)),
            ("X3", "H8", (1, 2)),
            ("X6", "H4", (1, 2)),
            ("X6", "H12", (1, 3)),
        ):
            for line in lines:
                boxes.append({
                    "Area": "Noufline",
                    "Zone": "Noufline",
                    "City": "Tripoli",
                    "Related to XBOX": xbox,
                    "XBOX": f"X-BOX{xbox[1:]}",
                    "Part": f"{xbox}-Part01",
                    "Hub": hub,
                    "Line": line,
                    "Splitter": 1,
                    "Box code": f"{hub}-L{line}-S1",
                    "Box type": "SUB BOX",
                    "Real length m": "",
                    "Cable length m": 50,
                    "Material type": "Single-Core Distribution Cable_50m",
                    "dB": "",
                })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Noufline",
            city="Tripoli",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Noufline")
        candidates = {
            (row["xbox"], row["hub"], row["line"]): row
            for row in area["line_candidates"]
        }
        self.assertEqual(set(candidates), {
            ("X1", "H1", "L4"),
            ("X2", "H7", "L4"),
            ("X3", "H8", "L3"),
            ("X3", "H8", "L4"),
            ("X6", "H4", "L3"),
            ("X6", "H4", "L4"),
            ("X6", "H12", "L2"),
            ("X6", "H12", "L4"),
        })
        self.assertNotIn(("X2", "H5", "L1"), candidates)
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Noufline", "X6", "H12", "L2"))
        with self.assertRaises(HTTPException) as unlisted:
            main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox="X9", hub="H99", line="L4", expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(unlisted.exception.status_code, 400)

        saved_area_count = self.db.query(main.FiberMapArea).count()
        result = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X6", hub="H12", line="L2", expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertTrue(result["changed"])
        self.assertEqual(self.db.query(main.FiberMapArea).count(), saved_area_count)

        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Noufline")
        enabled = next(
            row for row in updated["line_candidates"]
            if row["xbox"] == "X6" and row["hub"] == "H12" and row["line"] == "L2"
        )
        self.assertTrue(enabled["enabled"])
        self.assertFalse(any(
            main.rollout_code_key(row["code"]).startswith("H12L2") and row["xbox"] == "X6"
            for row in updated["active"]
        ))

    def test_aldahmani_missing_lines_can_be_enabled_for_existing_hubs(self):
        boxes = []
        for line in (1, 3):
            boxes.append({
                "Area": "Aldahmani",
                "Zone": "Aldahmani",
                "City": "Tripoli",
                "Related to XBOX": "X1",
                "XBOX": "X-BOX01",
                "Part": "X1-Part01",
                "Hub": "H3",
                "Line": line,
                "Splitter": 1,
                "Box code": f"H3-L{line}-S1",
                "Box type": "SUB BOX",
                "Real length m": "",
                "Cable length m": 50,
                "Material type": "Single-Core Distribution Cable_50m",
                "dB": "",
            })
        self.db.add(main.FiberMapArea(
            program="FTTH",
            area="Aldahmani",
            city="Tripoli",
            start_date="",
            end_date="",
            target_users=0,
            design_data=json.dumps({"boxes": boxes, "routes": []}),
            created_by="test",
        ))
        self.db.commit()

        area = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Aldahmani")
        candidates = {(row["xbox"], row["hub"], row["line"]) for row in area["line_candidates"]}
        self.assertEqual(candidates, {("X1", "H3", "L2"), ("X1", "H3", "L4")})
        self.assertTrue(main.fiber_map_manager_can_add_empty_line("Aldahmani", "X1", "H3", "L4"))

        with self.assertRaises(HTTPException) as unknown_hub:
            main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
                area=area["name"], xbox="X1", hub="H99", line="L4", expected_revision=area["revision"],
            ), self.request, self.db)
        self.assertEqual(unknown_hub.exception.status_code, 400)

        result = main.fiber_map_manager_toggle_line(main.FiberMapLineToggleIn(
            area=area["name"], xbox="X1", hub="H3", line="L4", expected_revision=area["revision"],
        ), self.request, self.db)
        self.assertTrue(result["changed"])

        updated = next(row for row in main.fiber_map_manager_options(self.db, "FTTH")["areas"] if row["name"] == "Aldahmani")
        enabled = next(
            row for row in updated["line_candidates"]
            if row["xbox"] == "X1" and row["hub"] == "H3" and row["line"] == "L4"
        )
        self.assertTrue(enabled["enabled"])
        self.assertIn("L4", next(
            row for row in next(row for row in updated["topology"] if row["xbox"] == "X1")["hubs"]
            if row["hub"] == "H3"
        )["lines"])


if __name__ == "__main__":
    unittest.main()
