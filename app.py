import argparse
from getpass import getpass
from hmac import compare_digest
import os
from pathlib import Path
from secrets import token_urlsafe

from flask import Flask, abort, redirect, render_template, request, session, url_for
from waitress import serve

from src.sr_invoice.import_invoices import ARCHIVE_ROOT, INVOICE_ROOT, ROOT
from src.sr_invoice.upload import MAX_FILES, MAX_UPLOAD_SIZE
from src.sr_invoice.views import create_blueprint


ADMIN_USERNAME = "admin"


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines into os.environ without overriding existing variables."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def create_app(
    database: Path, folder: Path, admin_password: str, *,
    archive: Path | None = None, selection_cache: Path = ROOT / "cache/invoice_selection.json",
) -> Flask:
    if not admin_password.strip():
        raise ValueError("管理员密码不能为空")
    app = Flask(__name__, template_folder="src/web/templates", static_folder="src/web/static")
    app.config.update(
        SECRET_KEY=token_urlsafe(32),
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
        SESSION_COOKIE_NAME="invoice_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=16 * 1024,
    )
    app.register_blueprint(create_blueprint(database, folder, archive or database.parent / "invoices", selection_cache))

    @app.before_request
    def protect_routes():
        if request.endpoint not in {"login", "static"} and not session.get("admin"):
            return redirect(url_for("login"), code=303)
        if request.method == "POST":
            if request.endpoint == "invoices.upload":
                request.max_content_length = MAX_UPLOAD_SIZE
                request.max_form_parts = MAX_FILES + 1
            elif request.endpoint == "invoices.review":
                request.max_content_length = 128 * 1024
            token = session.get("csrf")
            submitted = request.form.get("csrf", "").encode()
            if not token or not compare_digest(token.encode(), submitted):
                abort(400, description="表单已失效，请刷新页面后重试。")

    @app.after_request
    def protect_responses(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        script_policy = "script-src 'self'; " if request.blueprint == "invoices" else ""
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self'; "
            f"{script_policy}"
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if session.get("admin"):
            return redirect(url_for("portal"), code=303)
        if request.method == "POST":
            password_ok = compare_digest(request.form.get("password", "").encode(), admin_password.encode())
            if password_ok and request.form.get("username") == ADMIN_USERNAME:
                session.clear()
                session.update(admin=True, csrf=token_urlsafe(32))
                return redirect(url_for("portal"), code=303)
            return render_template("login.html", error="用户名或密码不正确。"), 401
        if "csrf" not in session:
            session["csrf"] = token_urlsafe(32)
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"), code=303)

    @app.get("/")
    def portal():
        return render_template("portal.html")

    return app


def main():
    parser = argparse.ArgumentParser(description="在本机运行公司运营管理系统")
    parser.add_argument("--invoice-dir", type=Path, default=INVOICE_ROOT, help="包含 expense/ 和 sales/ 的发票根目录")
    parser.add_argument("--db", type=Path, default=ROOT / "data/invoices.sqlite3")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    load_env_file(ROOT / ".env")
    password = os.environ.get("ADMIN_PASSWORD")
    if password is None:
        password = getpass("请设置本次启动的 admin 密码：")
    if not password.strip():
        parser.error("管理员密码不能为空")
    app = create_app(args.db.resolve(), args.invoice_dir.resolve(), password, archive=ARCHIVE_ROOT)
    serve(app, host="127.0.0.1", port=args.port, max_request_body_size=MAX_UPLOAD_SIZE)


if __name__ == "__main__":
    main()
