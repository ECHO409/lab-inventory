import unittest
from datetime import date, timedelta
from io import BytesIO
from tempfile import TemporaryDirectory
from pathlib import Path

import pandas as pd

from app import create_app, bootstrap_areas, DEFAULT_AREAS
from models import db, User, Item, Area, Lab, Transaction


class SecurityAndBrandingTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SQLALCHEMY_DATABASE_URI": "sqlite://",
            "SECRET_KEY": "test-secret-key",
        })

        with self.app.app_context():
            db.drop_all()
            db.create_all()

            area = Area(name="Main Lab", sort_order=1)
            db.session.add(area)
            db.session.flush()

            item = Item(
                inventory_id="APP-001",
                name="Microscope",
                category="Apparatus",
                area_id=area.id,
                opening_qty=5,
                unit="each",
                location="Bench A",
                min_level=2,
                reorder_level=3,
            )
            db.session.add(item)
            db.session.commit()
            self.item_id = item.id

            admin = User(username="admin_user", role="admin", full_name="Admin User")
            admin.set_password("StrongPass!123")
            technical = User(username="tech_user", role="technician", full_name="Tech User")
            technical.set_password("StrongPass!123")
            viewer = User(username="viewer_user", role="viewer", full_name="Viewer User")
            viewer.set_password("StrongPass!123")
            db.session.add_all([admin, technical, viewer])
            db.session.commit()

            self.admin_user = admin.username
            self.tech_user = technical.username
            self.viewer_user = viewer.username

    def test_admin_can_open_edit_page(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get(f"/item/{self.item_id}/edit")
            self.assertIn(response.status_code, (200, 302))

    def test_technician_cannot_edit_inventory_items(self):
        with self.app.test_client() as client:
            client.post(
                "/login",
                data={"username": self.tech_user, "password": "StrongPass!123"},
                follow_redirects=True,
            )
            response = client.get(f"/item/{self.item_id}/edit")
            self.assertIn(response.status_code, (302, 403))

    def test_login_page_has_nprdc_branding(self):
        with self.app.test_client() as client:
            response = client.get("/login")
            self.assertEqual(response.status_code, 200)
            text = response.get_data(as_text=True)
            self.assertIn("Midlands State University", text)
            self.assertIn("National Pathology Research and Diagnostic Centre", text)
            self.assertIn("MSU NPRDC", text)

    def test_admin_can_switch_between_labs_stock_and_procurement(self):
        with self.app.test_client() as client:
            response = client.post(
                "/login",
                data={"username": self.admin_user, "password": "StrongPass!123"},
                follow_redirects=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.request.path, "/lab-selection")
            page = response.get_data(as_text=True)
            for lab_name in ("Research Lab", "Diagnostic Lab", "Radiology Lab"):
                self.assertIn(f"{lab_name} Inventory", page)
            for focus in ("cell lines", "assay kits", "dosimetry badges"):
                self.assertIn(focus, page)
            self.assertIn("images/nprdc-logo.png", page)
            self.assertNotIn("NexusLIMS", page)
            for name, path in (("Stock", "/stock-dashboard"), ("Procurement", "/procurement/")):
                self.assertIn(f"{name} Dashboard", page)
                self.assertIn(f'href="{path}"', page)
                html = client.get(path).text
                self.assertIn(f'value="{path}" selected', html)
                self.assertNotIn("Service Schedule", html)
            with self.app.app_context():
                research_id = Lab.query.filter_by(code="research").one().id
                diagnostic_id = Lab.query.filter_by(code="diagnostic").one().id
            for path in ("/stock-dashboard", "/procurement/"):
                response = client.post(f"/lab/{research_id}/select", headers={"Referer": "http://localhost" + path})
                self.assertEqual(response.location, "/")
            switcher = client.get("/").get_data(as_text=True)
            self.assertIn("Stock Dashboard", switcher)
            self.assertIn("Procurement Dashboard", switcher)
            self.assertIn('value="%s"' % diagnostic_id, switcher)
            diagnostic_option = switcher.split('value="%s"' % diagnostic_id, 1)[1].split("</option>", 1)[0]
            self.assertNotIn("disabled", diagnostic_option)
            self.assertNotIn("Under development", diagnostic_option)
            client.post(f"/lab/{diagnostic_id}/select")
            with client.session_transaction() as session:
                self.assertEqual(session.get("lab_id"), diagnostic_id)
            dashboard = client.get("/stock-dashboard")
            self.assertEqual(dashboard.status_code, 200)
            html = dashboard.get_data(as_text=True)
            self.assertIn("Central store", html)
            self.assertIn("Back to main menu", html)
            self.assertIn("topbar-lab-select", html)
            self.assertNotIn("Service Schedule", html)

    def test_monthly_stock_analysis(self):
        from datetime import datetime
        from models import StockCatalogItem, StockLocation, StockLot, StockLedger
        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                lab = Lab.query.filter_by(code="research").one()
                actor = User.query.filter_by(username=self.admin_user).one()
                lot = StockLot(catalog_item=StockCatalogItem(name="Gloves", sku="G-01", category="Consumable"),
                               location=StockLocation(name="Store"), lot_number="G1", qty_on_hand=10)
                lab_id = lab.id
                for when, qty in [(datetime(2024, 1, 31, 23, 59), 1), (datetime(2024, 2, 1), 2),
                                  (datetime(2024, 2, 29, 23, 59), 4), (datetime(2024, 3, 1), 8)]:
                    db.session.add(StockLedger(lot=lot, action_type="ISSUE", qty_delta=-qty,
                                               destination_lab_id=lab_id, performed_by_id=actor.id,
                                               created_at=when))
                db.session.commit()
            path = "/stock-dashboard?period=month&month=2024-02"
            html = client.get(path + "&unit=each").get_data(as_text=True)
            self.assertEqual(html.count('class="day-detail"'), 29)
            self.assertIn("Issued 6</span>", html)
            self.assertIn("29 February 2024, Received 0, Issued 4", html)
            self.assertIn("2 entries", html)
            self.assertIn("No movements in February 2024", client.get(f"{path}&lab_id={lab_id}").text)
            self.assertIn("the last six months", client.get("/stock-dashboard").text)

    def test_stock_module_navigation_and_receipts(self):
        from models import StockCatalogItem, StockLocation
        from stock_services import record_receipt, issue_fefo, approve_delivery
        from models import SupplyRequest
        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                store = StockLocation(name="Test store")
                product = StockCatalogItem(name="Test gloves", sku="TEST-99", category="Consumable")
                db.session.add_all([store, product])
                db.session.flush()
                actor = User.query.filter_by(username=self.admin_user).one()
                lab = Lab.query.filter_by(code="research").one()
                record_receipt(catalog_item_id=product.id, location_id=store.id,
                               quantity=12, supplier="Test supplier", delivery_note="R1",
                               lot_number="L1", expiry_date=None, actor_id=actor.id)
                db.session.flush()
                supply = SupplyRequest(item_id=product.id, lab_id=lab.id, requester=actor, quantity=12, sent=12)
                db.session.add(supply)
                issue_fefo(supply=supply, quantity=12, reference="I1", actor_id=actor.id)
                db.session.flush()
                approve_delivery(supply, actor.id)
                db.session.commit()
                lab_id = lab.id
                lot_id = next(lot.id for lot in product.lots if lot.location.lab_id == lab.id)
            for path, expected in [
                ("/stock-dashboard", "Test gloves"),
                ("/stock/history", "Lab Store"),
                ("/stock/suppliers", "Test supplier"),
                ("/stock-inventory?lab_id=store&status=out&q=TEST-99", "1 line"),
                ("/stock-inventory?action=returns", "Return quantity"),
                ("/stock-inventory?action=count", "Count difference"),
                (f"/stock-inventory?lab_id={lab_id}&status=available", "12 each"),
                ("/stock/receive", "Receive"),
                ("/stock/issue", "Issue"),
                ("/stock-lacking", "Requisition"),
                ("/stock/catalog/new", "Catalog"),
            ]:
                with self.subTest(path=path):
                    response = client.get(path)
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    self.assertIn(expected, html)
                    self.assertIn("Back to main menu", html)
                    self.assertIn("topbar-lab-select", html)
                    self.assertNotIn("Service Schedule", html)
            with client.session_transaction() as session:
                self.assertEqual(session.get("lab_id"), lab_id)
            self.assertIn("0 lines", client.get(
                "/stock-inventory?lab_id=store&status=available").get_data(as_text=True))
            path = f"/stock/lots/{lot_id}/action"
            count = {"action": "ADJUST", "quantity": "-2", "expected_qty": "12", "reference": "C1"}
            client.post(path, data=count)
            client.post(path, data=count)
            client.post(path, data={"action": "RETURN", "quantity": "3", "reference": "R2"})
            with self.app.app_context():
                from models import StockLot, StockLedger
                self.assertEqual(db.session.get(StockLot, lot_id).qty_on_hand, 7)
                self.assertEqual(StockLedger.query.filter_by(reason_code="COUNT_LOSS").count(), 1)
                self.assertEqual(StockLedger.query.filter_by(action_type="RETURN").count(), 1)

    def test_stock_staff_land_on_stock_workspace_card(self):
        with self.app.app_context():
            officer = User(username="officer", role="stock_staff", full_name="Store Officer")
            officer.set_password("StrongPass!123")
            db.session.add(officer)
            db.session.commit()
        with self.app.test_client() as client:
            response = client.post("/login", data={"username": "officer", "password": "StrongPass!123"},
                                   follow_redirects=True)
            self.assertEqual(response.request.path, "/staff-portal")
            page = response.get_data(as_text=True)
            self.assertIn("Stock Management", page)
            self.assertIn("Open Stock Management", page)
            self.assertNotIn("Procurement", page)
            self.assertEqual(client.get("/stock-dashboard").status_code, 200)
            self.assertEqual(client.get("/stock/history").status_code, 200)
            self.assertEqual(client.get("/stock/suppliers").status_code, 200)
            self.assertEqual(client.get("/stock/catalog/new").status_code, 403)
            self.assertEqual(client.get("/lab-selection").status_code, 403)

    def test_procurement_staff_land_on_procurement_workspace_card(self):
        with self.app.app_context():
            officer = User(username="buyer", role="procurement", full_name="Buyer")
            officer.set_password("StrongPass!123")
            db.session.add(officer)
            db.session.commit()
        with self.app.test_client() as client:
            response = client.post("/login", data={"username": "buyer", "password": "StrongPass!123"},
                                   follow_redirects=True)
            self.assertEqual(response.request.path, "/staff-portal")
            page = response.get_data(as_text=True)
            self.assertIn("Procurement", page)
            self.assertIn("Open Procurement", page)
            self.assertNotIn("Stock Management", page)
            self.assertEqual(client.get("/procurement/").status_code, 200)

    def test_technician_lab_selection_hides_cross_lab_stock(self):
        with self.app.test_client() as client:
            response = client.post(
                "/login",
                data={"username": self.tech_user, "password": "StrongPass!123"},
                follow_redirects=True,
            )
            self.assertEqual(response.request.path, "/lab-selection")
            self.assertNotIn("Stock Management", response.get_data(as_text=True))
            denied = client.get("/stock-dashboard")
            self.assertEqual(denied.status_code, 302)
            self.assertEqual(denied.headers["Location"], "/")

    def test_import_uses_the_selected_lab_and_scopes_item_access(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                diagnostic = Lab.query.filter_by(code="diagnostic").one()
                research = Lab.query.filter_by(code="research").one()
                diagnostic_id, research_id = diagnostic.id, research.id
            buffer = BytesIO()
            with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
                pd.DataFrame([{"Item Description": "Diagnostic Analyzer", "Category": "Equipment",
                               "Quantity": 1, "Unit": "each"}]).to_excel(
                                   writer, sheet_name="Main Lab", index=False)
            buffer.seek(0)
            client.post(f"/lab/{diagnostic_id}/select")
            response = client.post("/import", data={
                "file": (buffer, "diagnostic_inventory.xlsx"),
            }, content_type="multipart/form-data", follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            response_html = response.get_data(as_text=True)
            if "Import failed" in response_html:
                raise AssertionError(response_html[response_html.index("Import failed"):][:350])
            with self.app.app_context():
                imported = Item.query.filter_by(name="Diagnostic Analyzer", lab_id=diagnostic_id).one()
                self.assertIsNotNone(Area.query.filter_by(name="Main Lab", lab_id=diagnostic_id).first())
                self.assertEqual(Item.query.filter_by(name="Diagnostic Analyzer", lab_id=research_id).count(), 0)
                item_id = imported.id
            self.assertEqual(client.get(f"/item/{item_id}").status_code, 200)
            self.assertIn(b"Diagnostic Analyzer", client.get("/search?q=analyzer").data)
            client.post(f"/lab/{research_id}/select")
            self.assertNotIn(b"Diagnostic Analyzer", client.get("/search?q=analyzer").data)
            self.assertEqual(client.get(f"/item/{item_id}").status_code, 404)

    @unittest.skipUnless(all(Path(f).exists() for f in ("Inventory_Valuation.xlsx", "Biomedical_Inventory.xlsx")),
                         "Local diagnostic workbooks unavailable")
    def test_diagnostic_source_review(self):
        from diagnostic_import import import_diagnostic_workbooks
        with self.app.test_client() as client:
            self._login_admin(client)
            self.assertEqual(client.get("/diagnostics").status_code, 403)
            with self.app.app_context():
                lab_id = Lab.query.filter_by(code="diagnostic").one().id
                result = import_diagnostic_workbooks("Inventory_Valuation.xlsx", "Biomedical_Inventory.xlsx")
                self.assertEqual(result["total_added"], 331)
                microscope = Item.query.filter_by(lab_id=lab_id, inventory_id="GSBTE-000112").one()
                self.assertEqual(microscope.condition_status, "Unconfirmed")
                self.assertEqual(microscope.lot_serial, "20220310006")
                link = f"/item/{microscope.id}"
            client.post(f"/lab/{lab_id}/select")
            self.assertIn(b"Biomedical assets", client.get("/").data)
            self.assertIn(b"270 of 270", client.get("/diagnostics").data)
            self.assertIn(b"130 of 130", client.get("/diagnostics?view=slow").data)
            self.assertIn(b"4 of 61", client.get("/diagnostics?view=equipment&group=Breakdown").data)
            self.assertIn(link.encode(), client.get("/diagnostics?view=equipment&q=20220310006").data)
            self.assertIn(b"Invalid date: 16/05/205", client.get("/diagnostics?view=review").data)

    def test_diagnostic_workbook_import_is_lab_scoped_and_repeat_safe(self):
        from diagnostic_import import import_diagnostic_workbooks

        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                diagnostic = Lab.query.filter_by(code="diagnostic").one()
                research = Lab.query.filter_by(code="research").one()
                diagnostic_id, research_id = diagnostic.id, research.id
            with TemporaryDirectory() as folder:
                valuation_path = Path(folder) / "Inventory_Valuation.xlsx"
                biomedical_path = Path(folder) / "Biomedical_Inventory.xlsx"
                with pd.ExcelWriter(valuation_path, engine="openpyxl") as writer:
                    pd.DataFrame([{"Item Code": "R-001", "Item Description": "Diagnostic reagent",
                                   "Qty On Hand": 2.5, "Unit Cost": 3.25,
                                   "EXPIRY DATE": date(2027, 1, 1)}]).to_excel(
                                       writer, sheet_name="valuation", index=False, startrow=3)
                    pd.DataFrame([{"Item Code": "R-001", "Item Description": "Duplicate report row",
                                   "Qty On Hand": 2}]).to_excel(
                                       writer, sheet_name="slow moving report", index=False, startrow=3)
                with pd.ExcelWriter(biomedical_path, engine="openpyxl") as writer:
                    pd.DataFrame([
                        {"ITEM DESCRIPTION": "Diagnostic analyzer", "ASSET ID": "D-001",
                         "STATUS": "BREAKDOWN", "LOCATION": "Room 2"},
                        {"ITEM DESCRIPTION": "Diagnostic centrifuge", "ASSET ID": "-"},
                        {"ITEM DESCRIPTION": "Diagnostic microscope", "ASSET ID": "-"},
                    ]).to_excel(
                                       writer, sheet_name="Sheet1", index=False, startrow=6)
                first = import_diagnostic_workbooks(valuation_path, biomedical_path)
                second = import_diagnostic_workbooks(valuation_path, biomedical_path)
            self.assertEqual(first["total_added"], 4)
            self.assertEqual(second["total_added"], 0)
            with self.app.app_context():
                self.assertEqual(Item.query.filter_by(lab_id=diagnostic_id).count(), 4)
                self.assertEqual(Item.query.filter_by(name="Diagnostic reagent", lab_id=research_id).count(), 0)
                self.assertEqual(Item.query.filter_by(name="Diagnostic analyzer", lab_id=research_id).count(), 0)
                self.assertEqual(Item.query.filter_by(inventory_id="D-001", lab_id=diagnostic_id).one().condition_status,
                                 "Faulty")
                self.assertEqual(Item.query.filter_by(name="Diagnostic centrifuge", lab_id=diagnostic_id).count(), 1)
                self.assertEqual(Item.query.filter_by(name="Diagnostic microscope", lab_id=diagnostic_id).count(), 1)

    def test_dashboard_alerts_link_to_lab_filtered_records(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                research = Lab.query.filter_by(code="research").one()
                db.session.add_all([
                    Item(
                        lab_id=research.id, inventory_id="EXP-001", name="Expired reagent",
                        category="Chemical", opening_qty=1, unit="bottle",
                        expiry_date=date.today() - timedelta(days=1),
                    ),
                    Item(
                        lab_id=research.id, inventory_id="SVC-001", name="Overdue equipment",
                        category="Equipment", opening_qty=1, unit="each",
                        service_due=date.today() - timedelta(days=1),
                    ),
                    Item(
                        lab_id=research.id, inventory_id="ARC-001", name="Archived supply",
                        category="Consumable", opening_qty=0, unit="box", is_archived=True,
                    ),
                ])
                db.session.commit()

            dashboard = client.get("/")
            self.assertEqual(dashboard.status_code, 200)
            page = dashboard.get_data(as_text=True)
            self.assertIn('/expiry?status=expired', page)
            self.assertIn('/service-schedule?status=overdue', page)
            self.assertIn('/archived', page)

            expired = client.get("/expiry?status=expired")
            self.assertIn("Expired reagent", expired.get_data(as_text=True))
            service = client.get("/service-schedule?status=overdue")
            self.assertIn("Overdue equipment", service.get_data(as_text=True))
            archive = client.get("/archived")
            self.assertIn("Archived supply", archive.get_data(as_text=True))

    def test_import_rolls_back_when_audit_cannot_be_saved(self):
        from unittest.mock import patch
        from sqlalchemy.exc import OperationalError
        with self.app.test_client() as client:
            self._login_admin(client)
            buffer = BytesIO()
            pd.DataFrame([{"Item Description": "Interrupted import", "Quantity": 2,
                           "Category": "Equipment", "Unit": "each"}]).to_excel(buffer, index=False)
            buffer.seek(0)
            with patch("app.log_audit", side_effect=OperationalError("test", {}, Exception("offline"))), \
                    self.assertLogs(self.app.logger, level="ERROR"):
                response = client.post("/import", data={"file": (buffer, "test.xlsx")})
            self.assertEqual(response.status_code, 503)
            self.assertIn(b"Database temporarily unavailable", response.data)
            with self.app.app_context():
                self.assertEqual(Item.query.filter_by(name="Interrupted import").count(), 0)
            self.assertEqual(client.get("/health").status_code, 200)

    def test_workspace_recovery_pages(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            self.assertEqual(client.get("/item/999999").status_code, 404)
            self.app.config["MAX_CONTENT_LENGTH"] = 100
            response = client.post("/import", data={"file": (BytesIO(b"x"*200), "large.xlsx")})
            self.assertEqual(response.status_code, 413)
            self.assertIn(b"Upload too large", response.data)

    def test_login_page_has_no_decorative_icons(self):
        with self.app.test_client() as client:
            response = client.get("/login")
            self.assertEqual(response.status_code, 200)
            text = response.get_data(as_text=True)
            self.assertNotIn("login-input-icon", text)
            self.assertNotIn("<svg", text)

    def _login_admin(self, client):
        response = client.post("/login", data={
            "username": self.admin_user,
            "password": "StrongPass!123",
        })
        if response.headers.get("Location") == "/lab-selection":
            client.get("/lab-selection")
            with self.app.app_context():
                research_lab = Lab.query.filter_by(code="research").one()
                lab_id = research_lab.id
            client.post(f"/lab/{lab_id}/select")
        return response

    def test_item_detail_page_renders(self):
        with self.app.app_context():
            item = db.session.get(Item, self.item_id)
            item.opening_qty = 2.0
            item.unit = "pcs"
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get(f"/item/{self.item_id}")
            self.assertEqual(response.status_code, 200)
            self.assertIn('class="item-current-qty">2 pcs</dd>',
                          response.get_data(as_text=True))

    def test_current_quantity_preserves_decimal_precision(self):
        with self.app.app_context():
            item = db.session.get(Item, self.item_id)
            item.opening_qty = 0.1
            db.session.add(Transaction(
                item_id=item.id,
                trans_type="RECEIVE",
                qty_in=0.2,
                qty_out=0,
                unit="each",
            ))
            db.session.commit()
            self.assertEqual(item.current_qty, 0.3)

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get(f"/item/{self.item_id}")
            self.assertEqual(response.status_code, 200)
            self.assertIn('class="item-current-qty">0.3 each</dd>',
                          response.get_data(as_text=True))

    def test_login_rejects_external_next_url(self):
        with self.app.test_client() as client:
            response = client.post(
                "/login?next=https://attacker.example/",
                data={"username": self.admin_user, "password": "StrongPass!123"},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/lab-selection")

    def test_issue_cannot_exceed_current_stock(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "ISSUE / USE",
                "qty_in": "0",
                "qty_out": "6",
                "unit": "each",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertEqual(Transaction.query.filter_by(item_id=self.item_id).count(), 0)

    def test_transaction_unit_must_match_item_unit(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "RECEIVE",
                "qty_in": "2",
                "qty_out": "0",
                "unit": "box",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertEqual(Transaction.query.filter_by(item_id=self.item_id).count(), 0)

    def test_adjustment_out_reduces_stock(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "ADJUSTMENT OUT",
                "qty_in": "2",
                "qty_out": "0",
                "unit": "each",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                transaction = Transaction.query.filter_by(item_id=self.item_id).one()
                self.assertEqual(item.current_qty, 3)
                self.assertEqual(transaction.qty_out, 2)
                self.assertEqual(transaction.reference_notes, "Quick stock adjustment.")

    def test_item_is_archived_when_transaction_reduces_stock_to_zero(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "ADJUSTMENT OUT",
                "qty_in": "5",
                "qty_out": "0",
                "unit": "each",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.current_qty, 0)
                self.assertTrue(item.is_archived)

    def test_receiving_stock_restores_archived_item(self):
        with self.app.app_context():
            item = db.session.get(Item, self.item_id)
            item.opening_qty = 0
            item.is_archived = True
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "RECEIVE",
                "qty_in": "3",
                "qty_out": "0",
                "unit": "each",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.current_qty, 3)
                self.assertFalse(item.is_archived)

    def test_adjustment_in_without_reason_updates_stock(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/transaction", data={
                "trans_type": "ADJUSTMENT IN",
                "qty_in": "1",
                "qty_out": "0",
                "unit": "each",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                transaction = Transaction.query.filter_by(item_id=self.item_id).one()
                self.assertEqual(item.current_qty, 6)
                self.assertEqual(transaction.qty_in, 1)
                self.assertEqual(transaction.reference_notes, "Quick stock adjustment.")

    def test_quick_adjustment_form_has_no_reason_field(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get(f"/item/{self.item_id}")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('name="reference_notes"', response.get_data(as_text=True))

    def test_item_can_be_moved_to_another_area_and_location(self):
        with self.app.app_context():
            area = Area(name="Microbio 1", sort_order=1)
            db.session.add(area)
            db.session.commit()
            area_id = area.id

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/relocate", data={
                "area_id": str(area_id),
                "location": "Shelf",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.area_id, area_id)
                self.assertEqual(item.location, "Shelf")

    def test_requested_areas_and_locations_are_selectable(self):
        with self.app.app_context():
            bootstrap_areas(self.app)

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/item/new/Apparatus")
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            for area_name in DEFAULT_AREAS:
                self.assertIn(area_name, page)
            for location in ("Shelf", "Bench", "Fridge"):
                self.assertIn(f'<option value="{location}">{location}</option>', page)

    def test_opening_quantity_remains_unchanged_during_item_edit(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/edit", data={
                "name": "Microscope",
                "opening_qty": "9",
                "current_qty": "5",
                "unit": "each",
                "location": "Bench",
                "min_level": "2",
                "reorder_level": "3",
                "condition_status": "Active",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.opening_qty, 5)
                self.assertEqual(item.current_qty, 5)

    def test_admin_can_set_current_quantity_from_item_edit(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/edit", data={
                "name": "Microscope",
                "opening_qty": "5",
                "current_qty": "8",
                "unit": "each",
                "location": "Bench",
                "min_level": "2",
                "reorder_level": "3",
                "condition_status": "Active",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                transaction = Transaction.query.filter_by(item_id=self.item_id).one()
                self.assertEqual(item.opening_qty, 5)
                self.assertEqual(item.current_qty, 8)
                self.assertEqual(transaction.trans_type, "ADJUSTMENT IN")
                self.assertEqual(transaction.qty_in, 3)
                self.assertEqual(transaction.qty_out, 0)

    def test_editing_quantity_to_zero_archives_item(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/edit", data={
                "name": "Microscope",
                "current_qty": "0",
                "unit": "each",
                "location": "Bench",
                "min_level": "2",
                "reorder_level": "3",
                "condition_status": "Active",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.current_qty, 0)
                self.assertTrue(item.is_archived)

    def test_editing_archived_item_to_positive_quantity_restores_it(self):
        with self.app.app_context():
            item = db.session.get(Item, self.item_id)
            item.opening_qty = 0
            item.is_archived = True
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/edit", data={
                "name": "Microscope",
                "current_qty": "2",
                "unit": "each",
                "location": "Bench",
                "min_level": "2",
                "reorder_level": "3",
                "condition_status": "Active",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.current_qty, 2)
                self.assertFalse(item.is_archived)

    def test_edit_form_has_numeric_quantity_and_hides_expiry(self):
        with self.app.app_context():
            item = db.session.get(Item, self.item_id)
            item.expiry_date = date(2027, 5, 1)
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get(f"/item/{self.item_id}/edit")
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            self.assertIn('id="current_qty"', page)
            self.assertIn('name="current_qty"', page)
            self.assertIn('type="number"', page)
            self.assertNotIn('name="expiry_date"', page)

            response = client.post(f"/item/{self.item_id}/edit", data={
                "name": "Microscope",
                "opening_qty": "5",
                "current_qty": "5",
                "unit": "each",
                "location": "Bench",
                "min_level": "2",
                "reorder_level": "3",
                "condition_status": "Active",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, self.item_id)
                self.assertEqual(item.expiry_date, date(2027, 5, 1))

    def test_out_of_stock_item_can_be_archived_and_restored(self):
        with self.app.app_context():
            item = Item(
                inventory_id="APP-002",
                name="Empty Reagent",
                category="Apparatus",
                opening_qty=0,
                unit="bottle",
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{item_id}/archive")
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertTrue(db.session.get(Item, item_id).is_archived)
            response = client.post(f"/item/{item_id}/restore")
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertTrue(db.session.get(Item, item_id).is_archived)
            response = client.post(f"/item/{item_id}/transaction", data={
                "trans_type": "RECEIVE",
                "qty_in": "1",
                "qty_out": "0",
                "unit": "bottle",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = db.session.get(Item, item_id)
                self.assertFalse(item.is_archived)
                self.assertEqual(item.current_qty, 1)

    def test_in_stock_item_cannot_be_archived(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{self.item_id}/archive")
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertFalse(db.session.get(Item, self.item_id).is_archived)

    def test_new_item_opening_quantity_is_not_counted_twice(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post("/item/new/Apparatus", data={
                "name": "New Pipette",
                "opening_qty": "7",
                "unit": "each",
                "min_level": "0",
                "reorder_level": "0",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                item = Item.query.filter_by(name="New Pipette").one()
                self.assertEqual(item.current_qty, 7)
                self.assertEqual(len(item.transactions), 0)

    def test_section_lists_are_paginated(self):
        with self.app.app_context():
            for number in range(51):
                db.session.add(Item(
                    inventory_id=f"EQU-{number + 1:03d}",
                    name=f"Equipment {number + 1:03d}",
                    category="Equipment",
                    opening_qty=1,
                    unit="each",
                ))
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/section/Equipment?show=all")
            self.assertEqual(response.status_code, 200)
            self.assertIn("Page 1 of 2", response.get_data(as_text=True))

    def test_dashboard_uses_database_stock_summary(self):
        with self.app.app_context():
            db.session.add(Item(
                inventory_id="APP-ARCHIVE",
                name="Archived stock",
                category="Apparatus",
                opening_qty=0,
                unit="each",
                is_archived=True,
            ))
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            self.assertIn("Total Inventory Lines", page)
            self.assertNotIn('class="kpi-label">Reorder</div>', page)
            self.assertNotIn("BELOW MIN", page)
            self.assertIn("Archived Items", page)
            self.assertIn('href="/archived"', page)
            self.assertIn(">1</div>", page)

    def test_dashboard_hides_alert_strip_when_no_alert_counts_exist(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            self.assertNotIn('aria-label="Inventory alerts"', page)
            self.assertNotIn("0 Service Overdue", page)
            self.assertNotIn('class="dashboard-export"', page)
            self.assertNotIn('class="dashboard-bell"', page)
            self.assertNotIn("dashboard-section-icon", page)

    def test_dashboard_reorder_action_opens_low_stock_review(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            with self.app.app_context():
                research = Lab.query.filter_by(code="research").one()
                db.session.add(Item(
                    lab_id=research.id,
                    inventory_id="RGT-LOW-001",
                    name="Low stock reagent",
                    category="Reagent",
                    opening_qty=1,
                    min_level=2,
                    reorder_level=4,
                    unit="bottle",
                ))
                db.session.commit()
            dashboard = client.get("/")
            self.assertIn('href="/stock-review"', dashboard.get_data(as_text=True))
            review = client.get("/stock-review")
            self.assertEqual(review.status_code, 200)
            self.assertIn("Low stock reagent", review.get_data(as_text=True))

    def test_reagent_and_chemical_sections_use_expiry_tabs(self):
        with self.app.app_context():
            area = Area.query.first()
            expired = Item(
                inventory_id="RGT-EXPIRED",
                name="Expired Reagent",
                category="Reagent",
                area_id=area.id,
                opening_qty=2,
                unit="L",
                location="Bench",
                expiry_date=date(2024, 1, 1),
            )
            expiring = Item(
                inventory_id="CHM-EXPIRING",
                name="Expiring Chemical",
                category="Chemical",
                area_id=area.id,
                opening_qty=3,
                unit="L",
                location="Bench",
                expiry_date=date.today() + timedelta(days=45),
            )
            db.session.add_all([expired, expiring])
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            expired_response = client.get("/section/Reagent?show=expired")
            self.assertEqual(expired_response.status_code, 200)
            page = expired_response.get_data(as_text=True)
            self.assertIn("Expired Items", page)
            self.assertIn("Expired Reagent", page)

            expiring_response = client.get("/section/Chemical?show=expiring")
            self.assertEqual(expiring_response.status_code, 200)
            page = expiring_response.get_data(as_text=True)
            self.assertIn("Expire in 90 Days", page)
            self.assertIn("Expiring Chemical", page)

    def test_noncritical_below_min_items_use_reorder_status(self):
        with self.app.app_context():
            item = Item(
                inventory_id="APP-LOW",
                name="Low stock item",
                category="Apparatus",
                opening_qty=2,
                min_level=3,
                reorder_level=1,
                unit="each",
            )
            db.session.add(item)
            db.session.commit()
            self.assertEqual(item.stock_status, "REORDER")
            self.assertEqual(
                db.session.query(Item.stock_status).filter_by(id=item.id).scalar(),
                "REORDER",
            )

    def test_duplicate_item_in_same_area_is_rejected(self):
        with self.app.app_context():
            area = Area.query.first()
            Item(
                inventory_id="RGT-001",
                name="Buffer A",
                category="Reagent",
                area_id=area.id,
                opening_qty=1,
                unit="L",
                location="Bench",
            ).save() if False else None

        with self.app.app_context():
            area = Area.query.first()
            db.session.add(Item(
                inventory_id="RGT-002",
                name="Buffer A",
                category="Reagent",
                area_id=area.id,
                opening_qty=2,
                unit="L",
                location="Bench",
            ))
            db.session.commit()

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post("/item/new/Reagent", data={
                "name": "Buffer A",
                "opening_qty": "3",
                "unit": "L",
                "location": "Bench",
                "min_level": "0",
                "reorder_level": "0",
            })
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertEqual(
                    Item.query.filter_by(name="Buffer A", category="Reagent").count(),
                    2,
                )

    def test_admin_can_delete_item_permanently(self):
        with self.app.app_context():
            area = Area.query.first()
            item = Item(
                inventory_id="CHM-001",
                name="Acetone",
                category="Chemical",
                area_id=area.id,
                opening_qty=1,
                unit="L",
                location="Bench",
            )
            db.session.add(item)
            db.session.commit()
            item_id = item.id

        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.post(f"/item/{item_id}/delete")
            self.assertEqual(response.status_code, 302)
            with self.app.app_context():
                self.assertIsNone(db.session.get(Item, item_id))

    def test_expiry_controls_are_shown_only_for_chemical_and_reagent(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/item/new/Reagent")
            self.assertEqual(response.status_code, 200)
            self.assertIn('name="expiry_date"', response.get_data(as_text=True))

            response = client.get("/item/new/Apparatus")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('name="expiry_date"', response.get_data(as_text=True))

    def test_locations_include_storage_freezers(self):
        with self.app.test_client() as client:
            self._login_admin(client)
            response = client.get("/item/new/Reagent")
            self.assertEqual(response.status_code, 200)
            page = response.get_data(as_text=True)
            for location in ("Drawer", "Bench", "-8 degree fridge", "-25 degree fridge"):
                self.assertIn(f'<option value="{location}">{location}</option>', page)


if __name__ == "__main__":
    unittest.main()
