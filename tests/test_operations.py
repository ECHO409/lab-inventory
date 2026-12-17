import unittest
from datetime import date
from uuid import uuid4

from app import create_app
from models import (db, User, Item, Lab, StockLot, StockLocation, StockCatalogItem,
                    SupplyRequest, PurchaseOrder, CountSession, EquipmentEvent)
from stock_services import record_receipt


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({"TESTING":True, "WTF_CSRF_ENABLED":False,
                               "SQLALCHEMY_DATABASE_URI":"sqlite://", "SECRET_KEY":"tests"})
        self.clients = {}
        with self.app.app_context():
            lab = Lab.query.filter_by(code="research").one()
            self.lab = lab.id
            for role in ("technician", "admin", "stock_staff", "procurement"):
                user = User(username="test_"+role, role=role, password_hash="unused")
                db.session.add(user)
                db.session.flush()
                client = self.app.test_client()
                with client.session_transaction() as session:
                    session["_user_id"] = str(user.id)
                    session["lab_id"] = lab.id
                self.clients[role] = client
            store = StockLocation.query.filter_by(lab_id=None).first() or StockLocation(name="Store")
            item = Item(inventory_id="A1", category="Consumable", name="Paper", lab=lab, opening_qty=20)
            asset = Item(inventory_id="E1", category="Equipment", name="Scale", lab=lab, opening_qty=1)
            product = StockCatalogItem(sku="ABC", name="Paper", category="Consumable", unit="pack", legacy_item=item)
            db.session.add_all([store, product, asset])
            db.session.flush()
            self.store, self.product, self.item, self.asset = store.id, product.id, item.id, asset.id
            lot = record_receipt(catalog_item_id=product.id, location_id=store.id, lot_number="Batch",
                                 expiry_date=None, quantity=3, supplier="Paper Co", delivery_note="D", actor_id=user.id)
            db.session.commit()
            self.lot = lot.id
        self.tech, self.admin, self.stores, self.buyer = self.clients.values()

    def test_request_chain(self):
        url = "/operations/requests"
        for client in self.clients.values():
            for page in ("requests","alerts","preferences","analytics","analytics?format=csv"):
                self.assertEqual(client.get("/operations/"+page).status_code,200)
        data = dict(quantity=5, item_id=self.product, note="Needed", submission_token=str(uuid4()))
        self.assertEqual(self.admin.post(url, data=data).status_code,403)
        self.assertEqual(self.tech.post(url, data=data).status_code,302)
        self.assertEqual(self.tech.post(url, data=data).status_code,409)
        with self.app.app_context():
            key = SupplyRequest.query.one().id
        move = url + "/" + str(key)
        self.assertEqual(self.admin.post(move,data=dict(action="issue",version=1)).status_code,403)
        self.assertEqual(self.stores.post(move,data=dict(action="issue",version=1,quantity=3)).status_code,302)
        self.assertEqual(self.stores.get(f"/api/stock/{self.product}/availability").json["available"],0)
        with self.app.app_context():
            self.assertEqual(db.session.get(Item,self.item).current_qty,3)
            self.assertEqual(db.session.query(Item.current_qty).filter(Item.id==self.item).scalar(),3)
        self.stores.post(move,data=dict(action="forward",version=2,note="Empty"))
        self.assertIn(b"Prepare order",self.buyer.get("/procurement/").data)
        order = dict(req=key,item_id=self.product,quantity=2,supplier="A",currency="USD",unit_price=8,
                     note="Q",due=date.today().isoformat())
        self.assertEqual(self.admin.post("/procurement/orders",data=order).status_code,403)
        self.buyer.post("/procurement/orders",data=order)
        with self.app.app_context():
            po = PurchaseOrder.query.one()
            self.assertEqual(po.status,"Ordered")
            self.assertEqual(po.supply.id,key)
            order_id = po.id
        preview = self.stores.get(f"/stock/receive?purchase_order_id={order_id}").text
        self.assertIn('name="supplier" value="A"',preview)
        for i in (1,2):
            self.stores.post("/stock/receive",data=dict(purchase_order_id=order_id,catalog_item_id=self.product,
                quantity=1,supplier="A",location_id=self.store,lot_number="New"+str(i),delivery_note="D"))
            with self.app.app_context():
                row=SupplyRequest.query.one()
                self.assertEqual(row.stage,"On order" if i==1 else "Stores")
                version=row.version
        self.stores.post(move,data=dict(action="issue",version=version,quantity=2))
        self.tech.post(move,data=dict(action="confirm",version=version+1))
        with self.app.app_context():
            self.assertEqual(SupplyRequest.query.one().stage,"Closed")
        self.assertEqual(self.tech.get("/operations/balances").status_code,200)
        with self.app.app_context():
            lot = StockLot.query.join(StockLocation).filter(StockLocation.lab_id==self.lab).first().id
        self.tech.post(f"/operations/use/{lot}", data=dict(quantity=1,note="Bench"))
        self.assertIn(b"Research Lab",self.tech.get("/operations/analytics").data)
        self.admin.post("/operations/budget",data=dict(currency="USD",month=date.today().strftime("%Y-%m"),amount=100))
        self.assertIn(b"84",self.buyer.get("/operations/analytics?format=csv").data)
        self.assertIn(b"Receipt confirmed",self.admin.get(url).data)
        self.assertEqual(self.buyer.get("/operations/analytics").status_code,200)
        self.assertEqual(self.admin.post("/stock/issue",data={}).status_code,403)
        self.assertEqual(self.admin.post("/stock/receive",data={}).status_code,403)
        self.assertIn(b"Paper",self.tech.post("/operations/bulk",data=dict(item=self.item,action="export")).data)

    def test_browser_form_replay(self):
        import re
        self.app.config["WTF_CSRF_ENABLED"] = True
        form = self.tech.get("/operations/requests").text
        data = {name:re.findall(f'name="{name}" value="([^"]+)"',form)[-1]
                for name in ("csrf_token","submission_token")}
        data.update(item_id=self.product,quantity=3,note="Restock")
        self.assertEqual(self.tech.post("/operations/requests",data=data).status_code,302)
        self.assertEqual(self.tech.post("/operations/requests",data=data).status_code,409)
        with self.app.app_context():
            self.assertEqual(SupplyRequest.query.count(),1)

    def test_count_and_service(self):
        url="/operations/counts"
        self.stores.post(url,data=dict(action="schedule",location=self.store,due=date.today().isoformat()))
        with self.app.app_context():
            job=CountSession.query.one().id
        self.assertIn(b"Batch",self.stores.get(url+"?job="+str(job)).data)
        self.stores.post(url,data={"job":job,"action":"submit","version":1,f"physical{self.lot}":2,
            f"expected{self.lot}":3,f"reason{self.lot}":"Counted twice"})
        with self.app.app_context():
            self.assertEqual(CountSession.query.one().status,"Review")
            db.session.get(StockLot,self.lot).qty_on_hand=4
            db.session.commit()
        self.stores.post(url,data=dict(job=job,action="post",version=2))
        with self.app.app_context():
            self.assertEqual(db.session.get(StockLot,self.lot).qty_on_hand,4)
            self.assertEqual(CountSession.query.one().status,"Review")
        self.tech.post(f"/operations/equipment/{self.asset}", data=dict(kind="Breakdown",note="Unresponsive"))
        self.assertIn(b"Unresponsive", self.tech.get(f"/item/{self.asset}").data)
        with self.app.app_context():
            self.assertEqual(EquipmentEvent.query.one().item.condition_status,"Faulty")
