"""
seguridad.py — Endurecimiento integral OWASP para Logística y Distribución · Planta Minalba (RP06).

Incluye:
  1. Autenticación obligatoria en tablero, APIs y stream SSE (solo /login, /healthz y /static/* públicos).
  2. Clave secreta desde entorno (FLASK_SECRET_KEY) o archivo local protegido (data/.flask_secret).
  3. Sesiones con expiración absoluta, timeout de inactividad, session_version (revocación inmediata),
     cookies HttpOnly/SameSite=Lax/Secure, y /logout con Clear-Site-Data.
  4. Rate limiting anti-fuerza bruta en /login por IP y por usuario (con ProxyFix seguro en Render).
  5. Anti-CSRF estricto en todas las mutaciones (token CSRF de sesión + Origin/Referer + Sec-Fetch-Site).
  6. Control de roles en servidor (RBAC: admin, planificador, logistica, consulta).
  7. Validación de archivos Excel/CSV por magic bytes + protección anti-ZIP bomb.
  8. Cabeceras de seguridad HTTP: CSP, HSTS, X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy, COOP.
"""

import io
import os
import re
import secrets
import threading
import time
import zipfile
from collections import deque
from typing import Deque, Dict, Optional, Tuple
from urllib.parse import urlsplit

from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from db import (
    BASE_DIR,
    ROLES_ESCRITURA,
    count_users,
    get_user_auth_state,
    init_db,
    registrar_auditoria,
    verificar_usuario,
)

# ── Parámetros de seguridad (configurables por .env / Render) ────────────────
SESION_MAX_S = max(600, int(os.environ.get("SESION_MAX_SEGUNDOS", 8 * 60 * 60)))
SESION_INACTIVA_S = max(300, min(SESION_MAX_S, int(os.environ.get("SESION_INACTIVA_SEGUNDOS", 2 * 60 * 60))))
LOGIN_MAX_FALLOS_IP = int(os.environ.get("LOGIN_MAX_FALLOS_IP", 8))
LOGIN_MAX_FALLOS_USER = int(os.environ.get("LOGIN_MAX_FALLOS_USUARIO", 10))
LOGIN_VENTANA_S = int(os.environ.get("LOGIN_VENTANA_SEGUNDOS", 300))
TRUST_PROXY_COUNT = int(os.environ.get("TRUST_PROXY_COUNT", "1" if os.environ.get("RENDER") else "0"))

MAX_UPLOAD_BYTES = 16 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 500

_rate_lock = threading.Lock()
_login_fails_ip: Dict[str, Deque[float]] = {}
_login_fails_user: Dict[str, Deque[float]] = {}

_PUBLIC_EXACT = {"/login", "/healthz", "/favicon.ico"}
_MUTATION_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _load_or_create_secret_key() -> str:
    env_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if len(env_key) >= 32:
        return env_key
    secret_path = os.path.join(BASE_DIR, "data", ".flask_secret")
    os.makedirs(os.path.dirname(secret_path), exist_ok=True)
    if os.path.isfile(secret_path):
        with open(secret_path, "r", encoding="utf-8") as fh:
            stored = fh.read().strip()
            if len(stored) >= 32:
                return stored
    generated = secrets.token_hex(32)
    with open(secret_path, "w", encoding="utf-8") as fh:
        fh.write(generated)
    return generated


def get_client_ip() -> str:
    return (request.remote_addr or "0.0.0.0").strip()[:64]


def _prune_and_count(store: Dict[str, Deque[float]], key: str, now: float) -> int:
    dq = store.get(key)
    if not dq:
        return 0
    cutoff = now - LOGIN_VENTANA_S
    while dq and dq[0] < cutoff:
        dq.popleft()
    if not dq:
        store.pop(key, None)
        return 0
    return len(dq)


def _record_login_failure(ip: str, username: str) -> None:
    now = time.time()
    with _rate_lock:
        if len(_login_fails_ip) > 2000:
            _login_fails_ip.clear()
        if len(_login_fails_user) > 2000:
            _login_fails_user.clear()
        _login_fails_ip.setdefault(ip, deque()).append(now)
        if username:
            _login_fails_user.setdefault(username.lower(), deque()).append(now)


def _is_login_blocked(ip: str, username: str) -> bool:
    now = time.time()
    with _rate_lock:
        ip_cnt = _prune_and_count(_login_fails_ip, ip, now)
        user_cnt = _prune_and_count(_login_fails_user, username.lower(), now) if username else 0
        return ip_cnt >= LOGIN_MAX_FALLOS_IP or user_cnt >= LOGIN_MAX_FALLOS_USER


def _clear_login_failures(username: str) -> None:
    if not username:
        return
    with _rate_lock:
        _login_fails_user.pop(username.lower(), None)


def validar_password_segura(password: str, username: str = "", rol: str = "logistica") -> Tuple[bool, str]:
    min_len = 10 if rol == "admin" else 8
    if not password or len(password) < min_len:
        return False, f"La contraseña debe tener al menos {min_len} caracteres."
    if len(password) > 128:
        return False, "La contraseña excede el máximo permitido (128 caracteres)."
    if username and username.lower() in password.lower():
        return False, "La contraseña no puede contener el nombre de usuario."
    if not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or not re.search(r"\d", password):
        return False, "La contraseña debe incluir al menos una mayúscula, una minúscula y un número."
    return True, ""


def validar_archivo_hoja(raw_bytes: bytes, filename: str) -> Tuple[bool, str]:
    """Valida extensión, tamaño, magic bytes y protección contra ZIP bombs."""
    if not raw_bytes:
        return False, "El archivo está vacío."
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return False, "El archivo supera el límite máximo de 16 MB."
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if ext not in ("xlsx", "xlsm", "csv"):
        return False, "Formato no permitido. Solo se aceptan archivos .xlsx, .xlsm o .csv."

    if ext in ("xlsx", "xlsm"):
        if not raw_bytes.startswith(b"PK\x03\x04"):
            return False, "El archivo no corresponde a un Excel (.xlsx/.xlsm) válido."
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    return False, "El archivo Excel contiene demasiadas entradas internas."
                total_uncomp = sum(i.file_size for i in infos)
                if total_uncomp > MAX_ZIP_UNCOMPRESSED_BYTES:
                    return False, "El archivo Excel excede el tamaño seguro descomprimido."
                names = {i.filename for i in infos}
                if "[Content_Types].xml" not in names:
                    return False, "Estructura interna de Excel inválida."
        except zipfile.BadZipFile:
            return False, "El archivo Excel está corrupto o no es un .xlsx válido."
    else:
        if b"\x00" in raw_bytes[:4096]:
            return False, "El archivo CSV contiene bytes binarios inválidos."
    return True, ""


def ensure_csrf_token() -> str:
    tok = session.get("csrf_token")
    if not tok or len(tok) < 24:
        tok = secrets.token_urlsafe(32)
        session["csrf_token"] = tok
    return tok


def _verify_origin_same_site() -> bool:
    sec_fetch = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch in ("cross-site",):
        return False
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        o = urlsplit(origin)
        host = request.host.lower()
        if o.netloc.lower() != host:
            return False
    return True


def _verify_csrf() -> bool:
    expected = session.get("csrf_token") or ""
    if not expected:
        return False
    provided = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("csrf_token")
        or ""
    ).strip()
    if not provided:
        return False
    return secrets.compare_digest(expected, provided)


def _is_safe_next_url(target: str) -> bool:
    if not target:
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urlsplit(target)
    return not parsed.scheme and not parsed.netloc


def _validate_active_session() -> Optional[dict]:
    uid = session.get("user_id")
    if not uid:
        return None
    now = time.time()
    login_ts = float(session.get("login_ts") or 0)
    last_seen = float(session.get("last_seen") or 0)
    if (now - login_ts) > SESION_MAX_S or (now - last_seen) > SESION_INACTIVA_S:
        session.clear()
        return None
    state = get_user_auth_state(int(uid))
    if not state or not state["activo"]:
        session.clear()
        return None
    if int(session.get("session_version") or 0) != int(state["session_version"]):
        session.clear()
        return None
    session["last_seen"] = now
    return state


def configurar_seguridad(app: Flask) -> None:
    app.secret_key = _load_or_create_secret_key()
    is_https_prod = bool(os.environ.get("RENDER") or os.environ.get("FORCE_HTTPS", "").lower() in ("1", "true"))

    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=is_https_prod,
        PERMANENT_SESSION_LIFETIME=SESION_MAX_S,
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
    )

    if TRUST_PROXY_COUNT > 0:
        app.wsgi_app = ProxyFix(  # type: ignore[assignment]
            app.wsgi_app,
            x_for=TRUST_PROXY_COUNT,
            x_proto=TRUST_PROXY_COUNT,
            x_host=TRUST_PROXY_COUNT,
        )

    # CORS estricto: solo orígenes explícitos si se configuran
    origenes_raw = os.environ.get("ORIGENES_PERMITIDOS", "").strip()
    if origenes_raw:
        origenes = [o.strip() for o in origenes_raw.split(",") if o.strip()]
        CORS(app, origins=origenes, supports_credentials=True)

    @app.before_request
    def _security_gate():
        init_db()
        path = request.path or "/"

        if path in _PUBLIC_EXACT or path.startswith("/static/"):
            return None

        user = _validate_active_session()
        if not user:
            if path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Sesión no autenticada o expirada."}), 401
            nxt = request.full_path.rstrip("?")
            return redirect(url_for("login", next=nxt if _is_safe_next_url(nxt) else "/"))

        g.user = user

        # Validar CSRF y RBAC en mutaciones
        if request.method in _MUTATION_METHODS:
            if not _verify_origin_same_site() or not _verify_csrf():
                registrar_auditoria("csrf_rechazado", user["username"], get_client_ip(), f"{request.method} {path}")
                return jsonify({"ok": False, "error": "Token de seguridad CSRF inválido. Recarga la página."}), 403
            if path != "/logout" and user["rol"] not in ROLES_ESCRITURA:
                registrar_auditoria("rbac_denegado", user["username"], get_client_ip(), f"{request.method} {path}")
                return jsonify({"ok": False, "error": "Tu rol es de solo consulta y no permite modificaciones."}), 403
        return None

    @app.after_request
    def _security_headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        if request.is_secure or os.environ.get("RENDER"):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if not (request.path or "").startswith("/static/"):
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            resp.headers["Pragma"] = "no-cache"
        return resp

    @app.route("/login", methods=["GET", "POST"])
    def login():
        init_db()
        if _validate_active_session():
            return redirect(url_for("index"))

        csrf_tok = ensure_csrf_token()
        error = ""
        sin_usuarios = count_users() == 0
        next_url = request.args.get("next", "/")
        if not _is_safe_next_url(next_url):
            next_url = "/"

        if request.method == "POST":
            ip = get_client_ip()
            username = (request.form.get("username") or "").strip().lower()
            password = request.form.get("password") or ""
            next_form = request.form.get("next") or "/"
            if _is_safe_next_url(next_form):
                next_url = next_form

            if not _verify_origin_same_site() or not _verify_csrf():
                error = "Sesión de formulario expirada. Intenta nuevamente."
                return render_template(
                    "login.html",
                    error=error,
                    csrf_token=ensure_csrf_token(),
                    next_url=next_url,
                    sin_usuarios=sin_usuarios,
                ), 403

            if _is_login_blocked(ip, username):
                registrar_auditoria("login_bloqueado", username, ip, "Rate limit excedido")
                error = "Demasiados intentos fallidos. Espera 5 minutos antes de volver a intentar."
                return render_template(
                    "login.html",
                    error=error,
                    csrf_token=csrf_tok,
                    next_url=next_url,
                    sin_usuarios=sin_usuarios,
                ), 429

            user = verificar_usuario(username, password)
            if not user:
                _record_login_failure(ip, username)
                registrar_auditoria("login_fallido", username, ip, "Credenciales inválidas")
                error = "Usuario o contraseña incorrectos."
                return render_template(
                    "login.html",
                    error=error,
                    csrf_token=csrf_tok,
                    next_url=next_url,
                    sin_usuarios=sin_usuarios,
                ), 401

            # Login exitoso: regenerar sesión limpia (anti session fixation)
            _clear_login_failures(username)
            session.clear()
            session.permanent = True
            now = time.time()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["nombre"] = user["nombre"]
            session["rol"] = user["rol"]
            session["session_version"] = user["session_version"]
            session["login_ts"] = now
            session["last_seen"] = now
            session["csrf_token"] = secrets.token_urlsafe(32)
            registrar_auditoria("login_exitoso", user["username"], ip, f"rol={user['rol']}")
            return redirect(next_url)

        return render_template(
            "login.html",
            error=error,
            csrf_token=csrf_tok,
            next_url=next_url,
            sin_usuarios=sin_usuarios,
        )

    @app.route("/logout", methods=["POST"])
    def logout():
        uname = session.get("username", "")
        registrar_auditoria("logout", uname, get_client_ip(), "Cierre de sesión manual")
        session.clear()
        resp = redirect(url_for("login"))
        resp.headers["Clear-Site-Data"] = '"cookies", "storage"'
        return resp
