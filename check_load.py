"""Bounded local concurrency smoke test using a disposable SQLite database."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch


def run():
    with TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "DATABASE_URL":"sqlite:///" + (Path(tmp)/"local.db").as_posix(), "APP_ENV":"development",
        "ADMIN_USERNAME":"load-test", "ADMIN_PASSWORD":"unused-local-password",
    }), patch("dotenv.load_dotenv", return_value=False):
        from app import app
        from models import db, User, Lab, Item
        with app.app_context():
            assert db.engine.url.get_backend_name() == "sqlite"
            uid = User.query.filter_by(role="admin").first().id
            lab = Lab.query.filter_by(code="research").one().id
            db.session.add_all([Item(name=f"Example {i}", category="Equipment", lab_id=lab,
                                     inventory_id=f"E{i}", opening_qty=1) for i in range(300)])
            db.session.commit()

        def check(path):
            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = str(uid)
                session["lab_id"] = lab
            start = perf_counter()
            response = client.get(path)
            if response.status_code != 200:
                raise RuntimeError(f"{path}: {response.status_code}")
            return perf_counter()-start

        routes = ["/health", "/", "/search?q=example", "/section/Equipment",
                  "/operations/analytics", "/operations/requests", "/procurement/", "/stock-dashboard"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            times = sorted(pool.map(check,routes*5))
        print(f"{len(times)} requests OK. Median {times[20]:.3f}s. P95 {times[37]:.3f}s.")
        with app.app_context():
            db.engine.dispose()


if __name__ == "__main__":
    run()
