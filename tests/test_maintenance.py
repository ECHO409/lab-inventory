import sqlite3
import tempfile
import unittest
from pathlib import Path
from sqlalchemy.engine import URL
from maintenance import snapshot, restore_copy


class BackupTests(unittest.TestCase):
    def test_restore_and_tamper_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / "primary.sqlite3"
            conn = sqlite3.connect(primary)
            conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO items VALUES(1, 'Test item')")
            conn.commit()
            conn.close()
            backup = snapshot(URL.create("sqlite",database=str(primary)), root/"backups")
            copy = root/"copy.sqlite3"
            restore_copy(backup,copy)
            check = sqlite3.connect(copy)
            self.assertEqual(check.execute("SELECT name FROM items").fetchone()[0], "Test item")
            check.close()
            with self.assertRaises(FileExistsError):
                restore_copy(backup, primary)
            backup.write_bytes(b"damaged")
            with self.assertRaises(ValueError):
                restore_copy(backup, root/"bad.sqlite3")
