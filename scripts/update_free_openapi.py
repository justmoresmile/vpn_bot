import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATABASE_PATH"] = ":memory:"
for variable in re.findall(r'require_env\(\s*"([A-Z_]+)"', Path("app/config.py").read_text()):
    os.environ[variable] = "https://example.invalid" if variable.endswith("URL") else "test-only"

from fastapi import FastAPI
from app.api.routes.free_access import router

app = FastAPI()
app.include_router(router, prefix="/api/v1")
free = app.openapi()
path = Path("openapi.json")
spec = json.loads(path.read_text(encoding="utf-8"))
spec["paths"].update(free["paths"])
for section, items in free["components"].items():
    target = spec.setdefault("components", {}).setdefault(section, {})
    for name, item in items.items():
        if name not in target:
            target[name] = item
path.write_text(json.dumps(spec, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")

