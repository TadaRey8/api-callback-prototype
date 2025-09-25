from flask import Flask, request, jsonify
import mysql.connector
import re
import config as cfg  # DB接続情報
from werkzeug.exceptions import BadRequest
import logging
import os
from datetime import datetime, timezone

app = Flask(__name__)


DECISION_WINDOW_SEC = getattr(cfg, "DECISION_WINDOW_SEC", 600)  # 過去600秒
CLEANUP_KEEP_MIN = getattr(cfg, "CLEANUP_KEEP_MIN", 1440)  # 保持1日(=24時間)
MAC_PATTERNS = [
    re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$"),  # AA:BB:.. or AA-BB-..
    re.compile(r"^[0-9A-Fa-f]{12}$"),  # AABBCCDDEEFF
]


# ロガー初期化（callback）
# /var/log/prototype/callback/
LOG_BASE = os.getenv("LOG_BASE_DIR", "/var/log/prototype")
CB_LOG_DIR = os.path.join(LOG_BASE, "callback")
os.makedirs(CB_LOG_DIR, exist_ok=True)

# 1) DEBUG 用（処理トレース）
_cb_log = logging.getLogger("prototype.callback")
_cb_log.setLevel(logging.DEBUG)
if not _cb_log.handlers:
    dbg = logging.FileHandler(os.path.join(CB_LOG_DIR, "debug.log"), encoding="utf-8")
    dbg.setLevel(logging.DEBUG)
    dbg.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
    )
    _cb_log.addHandler(dbg)
    _cb_log.propagate = False

# 2) ERROR 用（システム/アプリエラー）
_cb_err = logging.getLogger("prototype.callback.error")
_cb_err.setLevel(logging.ERROR)
if not _cb_err.handlers:
    efh = logging.FileHandler(os.path.join(CB_LOG_DIR, "app.log"), encoding="utf-8")
    efh.setLevel(logging.ERROR)
    efh.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
    )
    _cb_err.addHandler(efh)
    _cb_err.propagate = False


def _iso_ms_utc(ms: int | None) -> str | None:
    if ms is None:
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except Exception:
        return None


# MACアドレスのバリデーションチェック
def _is_valid_mac(s: str | None) -> bool:
    if not s or not isinstance(s, str):
        return False
    return any(p.fullmatch(s) for p in MAC_PATTERNS)


def _validate_payload(item: dict, is_poll: bool) -> None:
    # 必須キーの存在は既存ロジックの required_keys 判定に委ねる
    if not _is_valid_mac(item.get("mac")):
        raise BadRequest(description="MACアドレスの形式が異なります")
    st = item.get("status")
    # 0/1（int）または "0"/"1"（str）を許容
    if not (st in (0, 1) or str(st) in ("0", "1")):
        raise BadRequest(description="statusは0か1の以外に対応していません")


# MACアドレスのハイフン/コロン等を除去し12桁hexへ正規化（小文字）
def _normalize_mac(s: str) -> str:
    if s is None:
        return ""
    return re.sub(r"[^0-9a-fA-F]", "", str(s)).lower()


# rooms.device_mac から部屋番号を推定
def _resolve_room_number(cursor, tenant_id: str, mac_norm: str):
    cursor.execute(
        "SELECT room_number FROM rooms WHERE tenant_id=%s AND device_mac=%s LIMIT 1",
        (tenant_id, mac_norm),
    )
    row = cursor.fetchone()
    # tuple/dict両対応
    if not row:
        return None
    return row[0] if not isinstance(row, dict) else row.get("room_number")


# 直近のoccupancy_results.status_resultを取得（履歴の遷移判定に使用）
def _get_last_status_result(cursor, tenant_id: str, room_number: str):
    cursor.execute(
        "SELECT status_result FROM occupancy_results "
        "WHERE tenant_id=%s AND room_number=%s "
        "ORDER BY computed_at DESC LIMIT 1",
        (tenant_id, room_number),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return row[0] if not isinstance(row, dict) else row.get("status_result")


# 過去window内に status=1 が存在するか（時刻基準は last_time[ms]）。
# room_number が不明なら mac で判定。
def _has_status1_in_window(
    cursor,
    tenant_id: str,
    room_number: str | None,
    mac_norm: str,
    end_ms: int,
    window_sec: int,
) -> bool:
    if room_number:
        cursor.execute(
            "SELECT MAX(status) FROM csiraws "
            "WHERE tenant_id=%s AND resolved_room_no=%s "
            "  AND last_time > (%s - %s*1000) "
            "  AND last_time <= %s",
            (tenant_id, room_number, end_ms, window_sec, end_ms),
        )
    else:
        cursor.execute(
            "SELECT MAX(status) FROM csiraws "
            "WHERE tenant_id=%s AND mac=%s "
            "  AND last_time > (%s - %s*1000) "
            "  AND last_time <= %s",
            (tenant_id, mac_norm, end_ms, window_sec, end_ms),
        )
    r = cursor.fetchone()
    val = (
        r[0]
        if (r and not isinstance(r, dict))
        else (r.get("MAX(status)") if r else None)
    )
    return bool(val is not None and int(val) > 0)


# 指定ウィンドウのサンプル数/イベント数（occupied/vacant）を集計（時刻基準は last_time[ms]）
def _window_stats(
    cursor, tenant_id: str, room_number: str, end_ms: int, window_sec: int
):
    cursor.execute(
        "SELECT COUNT(*) AS sample_count, "
        "       SUM(status=1) AS occupied_events, "
        "       SUM(status=0) AS vacant_events "
        "FROM csiraws "
        "WHERE tenant_id=%s AND resolved_room_no=%s "
        "  AND last_time > (%s - %s*1000) "
        "  AND last_time <= %s",
        (tenant_id, room_number, end_ms, window_sec, end_ms),
    )
    row = cursor.fetchone() or (0, 0, 0)
    if isinstance(row, dict):
        sample_count = int(row.get("sample_count") or 0)
        occupied_events = int(row.get("occupied_events") or 0)
        vacant_events = int(row.get("vacant_events") or 0)
    else:
        sample_count = int(row[0] or 0)
        occupied_events = int(row[1] or 0)
        vacant_events = int(row[2] or 0)
    confidence = None  # 未実装のため常にNULL
    return sample_count, occupied_events, vacant_events, confidence


def _insert_csiraw(
    cursor,
    tenant_id: str,
    mac_norm: str,
    site_id: str | None,
    status: int,
    source: int,
    ts_ms: int,
    resolved_room_no: str | None,
):
    cursor.execute(
        "INSERT INTO csiraws "
        "(tenant_id, mac, site_id, status, source, last_time, received_at, resolved_room_no) "
        "VALUES (%s, %s, %s, %s, %s, %s, NOW(), %s)",
        (tenant_id, mac_norm, site_id, status, source, ts_ms, resolved_room_no),
    )


def _insert_occupancy(
    cursor,
    tenant_id: str,
    room_number: str,
    status_result: int,
    ts_ms: int,
    window_sec: int,
    stats_tuple,
):
    sample_count, occupied_events, vacant_events, confidence = stats_tuple
    cursor.execute(
        "INSERT INTO occupancy_results ("
        " tenant_id, room_number, status_result, "
        " window_start, window_end, computed_at, "
        " confidence, sample_count, occupied_events, vacant_events, note"
        ") VALUES ("
        " %s, %s, %s, "
        " DATE_SUB(FROM_UNIXTIME(%s/1000), INTERVAL %s SECOND), "
        " FROM_UNIXTIME(%s/1000), "
        " FROM_UNIXTIME(%s/1000), "
        " %s, %s, %s, %s, %s"
        ")",
        (
            tenant_id,
            room_number,
            status_result,
            ts_ms,
            window_sec,
            ts_ms,
            ts_ms,
            confidence,  # ← 常にNULL
            sample_count,
            occupied_events,
            vacant_events,
            None,  # note: とりあえずNULL
        ),
    )


# 該当テナントの古いセンシングデータを削除
def _cleanup_old_rows(cursor, tenant_id: str, keep_min: int):
    cursor.execute(
        "DELETE FROM csiraws "
        "WHERE tenant_id=%s AND received_at < DATE_SUB(NOW(), INTERVAL %s MINUTE)",
        (tenant_id, keep_min),
    )


@app.route("/prototype/callback-dev/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/prototype/callback-dev/human_detection/<tenant_id>", methods=["POST"])
def human_detection(tenant_id):
    # --- DB接続 ---
    conn = mysql.connector.connect(
        host=cfg.DB_HOST,
        user=cfg.DB_USER,
        password=cfg.DB_PASSWORD,
        database=cfg.DB_NAME,
    )
    cursor = conn.cursor()

    # --- JSON受信（単一/配列の両方を許容） ---
    body = request.get_json(silent=True)
    if body is None:
        cursor.close()
        conn.close()
        return jsonify({"error": "invalid request"}), 400
    data = body if isinstance(body, list) else [body]

    try:
        for item in data:
            # --- 入力正規化 ---
            is_poll = (
                "siteId" in item
            )  # poll: mac/siteId/status/ts, trap: mac/status/timestamp
            required_keys = (
                ("mac", "siteId", "status", "ts")
                if is_poll
                else ("mac", "status", "timestamp")
            )
            if not all(k in item for k in required_keys):
                raise ValueError("invalid request")

            raw_mac = item.get("mac", "")
            mac_norm = _normalize_mac(raw_mac)
            status = int(item.get("status", 0))
            ts_ms = int(item.get("ts") if is_poll else item.get("timestamp"))
            site_id = item.get("siteId") if is_poll else None
            source = 0 if is_poll else 1

            # === リクエストバリデーション ===
            _validate_payload(item, is_poll)

            # --- 部屋番号推定（rooms.device_mac = mac_norm） ---
            room_number = _resolve_room_number(cursor, tenant_id, mac_norm)

            # ===== DEBUG: 処理開始（判定前） =====
            _cb_log.debug(
                "Start processing tenant=%s room=%s status=%s src=%s ts=%s",
                tenant_id,
                room_number or "-",
                status,
                ("poll" if source == 0 else "trap"),
                _iso_ms_utc(ts_ms),
            )

            # --- csiraws INSERT（resolved_room_no を同時格納） ---
            _insert_csiraw(
                cursor, tenant_id, mac_norm, site_id, status, source, ts_ms, room_number
            )

            csiraw_id = cursor.lastrowid

            # --- occupancy 判定（decision変数で制御） ---
            # status=1 → ON
            # status=0 → 直近600秒(last_time基準)にstatus=1があれば unknown、なければ OFF
            if status == 1:
                decision = "ON"
            elif status == 0:
                had1 = _has_status1_in_window(
                    cursor, tenant_id, room_number, mac_norm, ts_ms, DECISION_WINDOW_SEC
                )
                decision = "unknown" if had1 else "OFF"
            else:
                decision = "unknown"

            # ===== DEBUG: 判定後 =====
            _cb_log.debug(
                "After decision tenant=%s room=%s decision=%s ts=%s",
                tenant_id,
                room_number or "-",
                decision,
                _iso_ms_utc(ts_ms),
            )

            # --- 履歴（部屋が未解決なら履歴は残さない。csirawsには保存済み） ---
            if room_number:
                prev = _get_last_status_result(cursor, tenant_id, room_number)
                prev = prev if prev is not None else 0  # 初回は OFF 相当として扱う

                if decision == "ON" and prev == 0:
                    _cb_log.debug(
                        "Before insert tenant=%s room=%s status_result=1 ts=%s",
                        tenant_id,
                        room_number,
                        _iso_ms_utc(ts_ms),
                    )
                    stats = _window_stats(
                        cursor, tenant_id, room_number, ts_ms, DECISION_WINDOW_SEC
                    )
                    _insert_occupancy(
                        cursor,
                        tenant_id,
                        room_number,
                        1,
                        ts_ms,
                        DECISION_WINDOW_SEC,
                        stats,
                    )
                    _cb_log.debug(
                        "After insert (occupied) tenant=%s room=%s csiraw_id=%s",
                        tenant_id,
                        room_number,
                        csiraw_id,
                    )
                elif decision == "OFF" and prev == 1:
                    _cb_log.debug(
                        "After insert tenant=%s room=%s status_result=0 ts=%s",
                        tenant_id,
                        room_number,
                        _iso_ms_utc(ts_ms),
                    )
                    stats = _window_stats(
                        cursor, tenant_id, room_number, ts_ms, DECISION_WINDOW_SEC
                    )
                    _insert_occupancy(
                        cursor,
                        tenant_id,
                        room_number,
                        0,
                        ts_ms,
                        DECISION_WINDOW_SEC,
                        stats,
                    )
                    _cb_log.debug(
                        "After insert (Vacant) tenant=%s room=%s csiraw_id=%s",
                        tenant_id,
                        room_number,
                        csiraw_id,
                    )
                # decision == "unknown" または遷移なし → 何もしない
                else:
                    _cb_log.debug(
                        "No insert tenant=%s room=%s decision=%s csiraw_id=%s",
                        tenant_id,
                        room_number,
                        decision,
                        csiraw_id,
                    )
            else:
                _cb_log.debug(
                    "No insert tenant=%s decision=%s csiraw_id=%s",
                    tenant_id,
                    decision,
                    csiraw_id,
                )
                pass

            # クリーンアップ実行
            if status == 0:
                _cleanup_old_rows(cursor, tenant_id, CLEANUP_KEEP_MIN)

        conn.commit()
        return {"message": "ok"}

    except BadRequest as br:
        conn.rollback()
        _cb_err.error("BadRequest: %s", br.description)
        return jsonify({"error": br.description}), 400
    except Exception as e:
        conn.rollback()
        # 例外内容はトレース込みで。PIIは出していない（MAC等はログに含めていない）
        _cb_err.exception("Unhandled error in human_detection")
        return jsonify({"error": str(e)}), 400
    finally:
        cursor.close()
        conn.close()


@app.errorhandler(BadRequest)
def handle_bad_request(e):
    return jsonify({"error": e.description or "bad request"}), 400


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8001)
