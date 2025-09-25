import os

DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_NAME = os.getenv("DB_NAME")


# --- occupancy_results 生成用 既定値（csirawsで取得できない値の補完先） ---
# 判定窓（分）
WINDOW_SIZE_MIN = int(os.getenv("WINDOW_SIZE_MIN", "10"))

# 部屋番号の既定（csiraws.resolved_room_no が無いとき）
DEFAULT_ROOM_NUMBER = os.getenv("DEFAULT_ROOM_NUMBER", "0000")


# 以下はNULLを許容したいので、空なら None にする
def _none_if_empty(v: str | None):
    return None if (v is None or str(v).strip() == "") else v


OCC_CONFIDENCE = _none_if_empty(os.getenv("OCC_CONFIDENCE"))
OCC_SAMPLE_COUNT = _none_if_empty(os.getenv("OCC_SAMPLE_COUNT"))
OCC_OCCUPIED_EVENTS = _none_if_empty(os.getenv("OCC_OCCUPIED_EVENTS"))
OCC_VACANT_EVENTS = _none_if_empty(os.getenv("OCC_VACANT_EVENTS"))
OCC_NOTE = _none_if_empty(os.getenv("OCC_NOTE"))
