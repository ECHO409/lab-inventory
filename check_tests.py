"""Run tests without initializing the configured live database on app import."""
import os
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    with patch.dict(os.environ, {"DATABASE_URL": "sqlite://", "APP_ENV": "development",
                                 "ADMIN_USERNAME": "test-admin", "ADMIN_PASSWORD": "test-only-local"}), \
            patch("dotenv.load_dotenv", return_value=False):
        suite = unittest.defaultTestLoader.discover("tests")
        result = unittest.TextTestRunner().run(suite)
        raise SystemExit(0 if result.wasSuccessful() else 1)
