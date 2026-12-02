"""意图盾：多需求→多计划→一次确认→逐笔自动模拟付款。"""
from __future__ import annotations
import hmac
import json
import os
import secrets
import sqlite3
import uuid
from pathlib import Path
from dotenv import dotenv_values
from flask import Flask, g, jsonify, render_template, request, session
from werkzeug.exceptions import HTTPException
from ai_client import AIError, ai_status
from batch_parser import extract_batch, manual_draft
from batch_service import BatchService, BatchError, SCHEMA, money_cents, plain_text
from intent_shield import Ledger, yuan, iso, now
from diagnostics import safe_data

ROOT = Path(__file__).resolve().parent


def create_app(test_config=None):
    settings = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    env = {**dotenv_values(ROOT / ".env", interpolate=False, encoding="utf-8-sig"), **os.environ}
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config.update(DATABASE=str(ROOT / settings["database"]), INITIAL_BALANCE=settings["initial_balance"],
        MAX_CONTENT_LENGTH=65536, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
        AI_BASE_URL=env.get("AI_BASE_URL", ""), AI_API_KEY=env.get("AI_API_KEY", ""), AI_MODEL=env.get("AI_MODEL", ""),
        AI_TIMEOUT_SECONDS=env.get("AI_TIMEOUT_SECONDS", "30"),
        AI_JSON_MODE=str(env.get("AI_JSON_MODE", "true")).lower() not in ("false", "0", "no"),
        DRAFT_MODE=env.get("DRAFT_MODE", "ai"))
    if test_config:
        app.config.update(test_config)
    path = Path(app.config["DATABASE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if not app.config.get("SECRET_KEY"):
        secret_file = path.parent / "session.secret"
        try:
            with secret_file.open("x", encoding="ascii") as f:
                f.write(secrets.token_hex(32))
            secret_file.chmod(0o600)
        except FileExistsError:
            pass
        app.config["SECRET_KEY"] = secret_file.read_text(encoding="ascii").strip()
    engine = Ledger(str(path), seed_authorization=False)
    try:
        # 批量版单独使用数据库；避免无意在旧版数据上运行或重置。
        tables = {r[0] for r in engine.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "batch" not in tables and (engine.conn.execute("SELECT 1 FROM payment LIMIT 1").fetchone() or engine.conn.execute("SELECT 1 FROM authorization LIMIT 1").fetchone()):
            raise ValueError("请为批量版使用新的数据库路径，旧数据未改动")
        first = "batch" not in tables
        engine.conn.executescript(SCHEMA)
        if first:
            engine.conn.execute("UPDATE account SET balance_cents=? WHERE id=1", (money_cents(app.config["INITIAL_BALANCE"], "首次余额"),))
    finally:
        engine.close()

    def service():
        if "engine" not in g:
            g.engine = Ledger(app.config["DATABASE"], initialize=False)
        return BatchService(g.engine)

    @app.teardown_appcontext
    def close(_error):
        engine = g.pop("engine", None)
        if engine:
            engine.close()

    def ok(data, status=200):
        return jsonify(ok=True, data=data), status

    def body():
        value = request.get_json(silent=True)
        if not isinstance(value, dict):
            raise BatchError("请发送JSON对象", "invalid_json")
        return value

    @app.before_request
    def csrf():
        if request.path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            expected, actual = session.get("csrf", ""), request.headers.get("X-CSRF-Token", "")
            if not expected or not hmac.compare_digest(expected.encode(), actual.encode()):
                raise BatchError("页面会话失效，请刷新后重试", "csrf_failed", 403)

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(BatchError)
    @app.errorhandler(AIError)
    def known_error(error):
        data={"code":error.code,"message":error.message}
        if isinstance(error,AIError):
            data["details"]={**error.details,"diagnostic_id":"DIAG-"+uuid.uuid4().hex[:12]}
        return jsonify(ok=False, error=safe_data(data,str(app.config.get("AI_API_KEY") or ""))), error.status

    @app.errorhandler(sqlite3.OperationalError)
    def db_error(error):
        app.logger.exception("SQLite operation failed")
        return jsonify(ok=False, error={"code": "database_busy", "message": "数据库暂时不可用。若已确认，请查看原批次并恢复，不要新建相同付款。"}), 503

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(ok=False, error={"code": "http_error", "message": error.description}), error.code

    @app.errorhandler(Exception)
    def unexpected(error):
        app.logger.exception("Batch request failed")
        return jsonify(ok=False, error={"code": "internal_error", "message": "请求中断。已确认的付款可能部分完成，请先查看原批次；可恢复尚未执行部分，不要重新创建相同付款。"}), 500

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/session")
    def session_info():
        session.setdefault("csrf", secrets.token_hex(32))
        session.setdefault("owner", uuid.uuid4().hex)
        mode = "manual" if app.config["DRAFT_MODE"] == "manual" else "ai"
        return ok({"csrf_token": session["csrf"], "ai": ai_status(app.config), "default_mode": mode, "mode": "single-customer-simulation"})

    @app.get("/api/state")
    def state():
        s = service()
        s.conn.execute("BEGIN")
        try:
            account = s.conn.execute("SELECT balance_cents,currency FROM account WHERE id=1").fetchone()
            batches = [{"id": row["id"], "status": row["status"], "created_at": row["created_at"], "used": yuan(row["used_cents"]), "confirmed_at": row["confirmed_at"],
                        "plan_count": s.conn.execute("SELECT COUNT(*) FROM batch_plan WHERE batch_id=?", (row["id"],)).fetchone()[0]}
                       for row in s.conn.execute("SELECT * FROM batch WHERE owner=? ORDER BY rowid DESC LIMIT 100", (session.get("owner", ""),))]
            s.conn.execute("COMMIT")
            return ok({"account": {"balance": yuan(account["balance_cents"]), "currency": account["currency"]}, "batches": batches, "server_time": iso(now())})
        except Exception:
            s.conn.execute("ROLLBACK")
            raise

    @app.post("/api/batches")
    def draft():
        data = body()
        source = plain_text(data.get("text"), "付款要求", maximum=6000)
        mode = data.get("mode", "ai")
        if mode == "ai":
            if data.get("external_processing_accepted") is not True:
                raise BatchError("请同意将本次模拟输入发送给已配置的AI服务", "ai_consent_required")
            payload = extract_batch(source, app.config)
        elif mode == "manual":
            payload = manual_draft(source)
        else:
            raise BatchError("模式须为ai或manual")
        return ok(service().create(session["owner"], payload), 201)

    @app.get("/api/batches/<batch_id>")
    def get_batch(batch_id):
        return ok(service().get(batch_id, session.get("owner", "")))

    @app.post("/api/batches/<batch_id>/confirm")
    def confirm_batch(batch_id):
        s = service()
        replayed = s.confirm(batch_id, session["owner"], body())
        # 明确确认后直接执行整个已授权批次，不再要求逐笔点击付款。
        result = s.execute(batch_id, session["owner"])
        result["confirmation_replayed"] = replayed
        return ok(result)

    @app.post("/api/batches/<batch_id>/resume")
    def resume(batch_id):
        if body() != {}:
            raise BatchError("恢复只接受空JSON，不能带入新的计划或金额")
        s = service()
        row = s.row(batch_id, session["owner"])
        if not row["confirmed_at"]:
            raise BatchError("尚未确认的批次不能执行", "not_confirmed", 409)
        return ok(s.execute(batch_id, session["owner"]))

    @app.post("/api/batches/<batch_id>/cancel")
    def cancel(batch_id):
        if body().get("accepted") is not True:
            raise BatchError("请明确确认取消未完成计划")
        return ok(service().cancel(batch_id, session["owner"]))

    @app.get("/api/batches/<batch_id>/export")
    def export(batch_id):
        s = service()
        s.conn.execute("BEGIN")
        try:
            snapshot = s.get(batch_id, session.get("owner", ""))
            events = [{"action": row["action"], "data": json.loads(row["payload"]), "created_at": row["created_at"]}
                      for row in s.conn.execute("SELECT * FROM batch_event WHERE batch_id=? ORDER BY id", (batch_id,))]
            s.conn.execute("COMMIT")
        except Exception:
            s.conn.execute("ROLLBACK")
            raise
        response = jsonify({"mode": "simulation", "exported_at": iso(now()), "batch": snapshot, "events": events})
        response.headers["Content-Disposition"] = 'attachment; filename="intent-shield-batch.json"'
        return response

    return app


if __name__ == "__main__":
    settings = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    create_app().run(host=settings["host"], port=int(settings["port"]), debug=False, threaded=True)
