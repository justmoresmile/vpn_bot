import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATABASE_PATH"] = ":memory:"
for variable in re.findall(r'require_env\(\s*"([A-Z_]+)"', Path("app/config.py").read_text()):
    os.environ[variable] = "https://example.invalid" if variable.endswith("URL") else "test-only"
suite = unittest.defaultTestLoader.discover("tests", pattern="test_free_access.py")
raise SystemExit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
