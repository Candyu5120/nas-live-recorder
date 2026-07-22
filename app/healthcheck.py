import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


status_path = Path(os.getenv("STATE_DIR", "/state")) / "status.json"
max_age_seconds = int(os.getenv("HEALTH_MAX_AGE_SECONDS", "300"))

try:
    payload = json.loads(status_path.read_text(encoding="utf-8"))
    updated_at = datetime.fromisoformat(payload["updated_at"])
    age = (datetime.now(timezone.utc) - updated_at).total_seconds()
    if age <= max_age_seconds:
        sys.exit(0)
    print(f"stale status: {age:.0f}s old")
except Exception as exc:
    print(f"healthcheck failed: {exc}")

sys.exit(1)
