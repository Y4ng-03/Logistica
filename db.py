"""
db.py — Capa de datos dual SQLite (local) / PostgreSQL (Supabase + Render)
para el Tablero de Logística y Distribución · Planta Minalba (RP06).
"""

import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"), override=False)

PASSWORD_HASH_METHOD = "scrypt:32768:8:1"
ROLES_VALIDOS = ("admin", "planificador", "logistica", "consulta")
ROLES_ESCRITURA = ("admin", "planificador", "logistica")
# Hash dummy para defensa contra timing attacks cuando el usuario no existe
_DUMMY_HASH = generate_password_hash("dummy-timing-guard-2027", method=PASSWORD_HASH_METHOD)

_PLANT_OFFSET_H = int(os.environ.get("PLANT_TZ_OFFSET_HOURS", "-4"))
PLANT_TZ = timezone(timedelta(hours=_PLANT_OFFSET_H))

_pg_pool = None
_pg_pool_lock = threading.Lock()
_init_lock = threading.Lock()
_db_initialized = False


def plant_now() -> datetime:
    return datetime.now(PLANT_TZ).replace(tzinfo=None)


def now_iso() -> str:
    return plant_now().strftime("%Y-%m-%d %H:%M:%S")


def get_database_url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://") :]
    return raw


def is_postgres() -> bool:
    return bool(get_database_url())


def get_sqlite_path() -> str:
    custom = os.environ.get("SQLITE_DB_PATH", "").strip()
    if custom:
        return custom
    os.makedirs(os.path.join(BASE_DIR, "data"), exist_ok=True)
    return os.path.join(BASE_DIR, "data", "logistica.db")


def _convert_qmarks(sql: str) -> str:
    out: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_double:
            out.append(ch)
            if in_single and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not in_single:
            out.append(ch)
            in_double = not in_double
        elif ch == "%":
            out.append("%%")
        elif ch == "?" and not in_single and not in_double:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class CompatConnection:
    """Wrapper homogéneo sobre sqlite3 y psycopg2."""

    def __init__(self, conn: Any, pg: bool) -> None:
        self._conn = conn
        self.pg = pg

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        if self.pg:
            from psycopg2.extras import RealDictCursor

            cur = self._conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(_convert_qmarks(sql), tuple(params))
            return cur
        return self._conn.execute(sql, tuple(params))

    def executemany(self, sql: str, seq_params: Sequence[Sequence[Any]]) -> Any:
        if self.pg:
            cur = self._conn.cursor()
            cur.executemany(_convert_qmarks(sql), [tuple(p) for p in seq_params])
            return cur
        return self._conn.executemany(sql, seq_params)

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        cur = self.execute(sql, params)
        rows = cur.fetchall()
        if self.pg:
            return [dict(r) for r in rows]
        return [dict(r) for r in rows]

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        cur = self.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


def _get_pg_pool():
    global _pg_pool
    if _pg_pool is not None:
        return _pg_pool
    with _pg_pool_lock:
        if _pg_pool is None:
            from psycopg2.pool import ThreadedConnectionPool

            _pg_pool = ThreadedConnectionPool(
                minconn=1,
                maxconn=10,
                dsn=get_database_url(),
                connect_timeout=10,
            )
    return _pg_pool


@contextmanager
def get_db():
    if is_postgres():
        pool = _get_pg_pool()
        raw = pool.getconn()
        try:
            wrapper = CompatConnection(raw, pg=True)
            yield wrapper
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            pool.putconn(raw)
    else:
        raw = sqlite3.connect(get_sqlite_path(), timeout=20.0, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA journal_mode = WAL")
        try:
            wrapper = CompatConnection(raw, pg=False)
            yield wrapper
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()


# Catálogo oficial exclusivo de los 21 centros activos distribuidos por Planta Minalba (RP06).
# Tupla: (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
DEFAULT_CENTROS: List[Tuple[str, str, str, str, int, str, str]] = [
    ("RCM4", "CA SAN JOAQUIN", "CA", "Centro", 0, "07:00", "12:00"),
    ("RP02", "CA PLANTA CAUCAGUA", "CA", "Capital", 0, "07:00", "11:30"),
    ("V010", "CL GUARENAS", "CL", "Capital", 0, "07:00", "11:00"),
    ("RP09", "CA PLANTA BARCELONA", "CA", "Oriente", 1, "07:00", "09:00"),
    ("V088", "CD ANZOATEGUI", "CD", "Oriente", 1, "07:00", "09:00"),
    ("V041", "CL NUEVA ESPARTA", "CL", "Oriente", 2, "07:00", "10:00"),
    ("V001", "CL RUICES I", "CL", "Capital", 0, "07:00", "11:00"),
    ("V078", "CL LA YAGUARA", "CL", "Capital", 0, "07:00", "11:30"),
    ("V046", "CL RUICES II", "CL", "Capital", 0, "07:00", "11:00"),
    ("V035", "CL SAN MARTIN", "CL", "Capital", 0, "07:00", "11:30"),
    ("V007", "CL OCUMARE", "CL", "Centro", 0, "07:00", "12:00"),
    ("V099", "CL MARACAIBO SUR", "CL", "Occidente", 1, "07:00", "09:00"),
    ("V084", "CD ARAGUA", "CD", "Centro", 0, "07:00", "12:30"),
    ("V068", "CL PUERTO ORDAZ", "CL", "Oriente", 1, "07:00", "09:30"),
    ("V067", "CL CARRIZAL", "CL", "Capital", 0, "07:00", "11:00"),
    ("V065", "CL QUIZANDA", "CL", "Centro", 0, "07:00", "13:00"),
    ("V062", "CL TURMERO", "CL", "Centro", 0, "07:00", "12:30"),
    ("V044", "CL SAN CRISTOBAL", "CL", "Occidente", 1, "07:00", "09:30"),
    ("V025", "CL VALENCIA", "CL", "Centro", 0, "07:00", "13:00"),
    ("V019", "CD YARACUY", "CD", "Centro", 1, "07:00", "09:00"),
    ("V006", "CL LA GUAIRA", "CL", "Capital", 0, "07:00", "11:30"),
]

CENTROS_OFICIALES_SET = frozenset(c[0] for c in DEFAULT_CENTROS)
CENTROS_OFICIALES_MAP = {c[0]: c for c in DEFAULT_CENTROS}


def is_centro_oficial(codigo: str) -> bool:
    return str(codigo or "").strip().upper() in CENTROS_OFICIALES_SET


def normalizar_hhmm(valor: Optional[str], default: str = "07:00") -> str:
    txt = str(valor or "").strip()
    if len(txt) == 5 and txt[2] == ":":
        hh, mm = txt[:2], txt[3:]
        if hh.isdigit() and mm.isdigit() and 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59:
            return f"{int(hh):02d}:{int(mm):02d}"
    return default

DEFAULT_SKUS: List[Tuple[str, str, str, int, str, str]] = [
    ("123517", "MINALBA AGUA PET TR 600MLx24UN", "Agua 600 ml", 66, "C24", "Agua"),
    ("1013371", "MINALBA AGUA PET 355MLx24UN", "Agua 355 ml", 117, "C24", "Agua"),
    ("95722", "MINALBA AGUA PET S/G 1,5Lx12UN", "Agua 1.5 L", 55, "C12", "Agua"),
    ("95723", "MINALBA AGUA PET S/G 5Lx2UN", "Agua 5 L", 63, "C2", "Agua"),
    ("1016691", "MINALBA SPARKLING PET 500MLx12UN", "Sparkling 500 ml", 90, "C12", "Sparkling"),
    ("1017031", "MINALBA SPARKLING TORONJA PET500MLx12U", "Sparkling Toronja", 90, "C12", "Sparkling"),
    ("1017271", "MINALBA SPARKLING PET 1Lx6UN", "Sparkling 1 L", 54, "C6U", "Sparkling"),
    ("1018262", "MINALBA SPARKLING COCO PET500MLx12UN", "Sparkling Coco", 90, "C12", "Sparkling"),
    ("1016692", "MINALBA SPARKLING LIMON PET500MLx12UN", "Sparkling Limón", 90, "C12", "Sparkling"),
]


def init_db() -> None:
    global _db_initialized
    if _db_initialized:
        return
    with _init_lock:
        if _db_initialized:
            return
        with get_db() as db:
            id_pk = "SERIAL PRIMARY KEY" if db.pg else "INTEGER PRIMARY KEY AUTOINCREMENT"

            db.execute(
                """
                CREATE TABLE IF NOT EXISTS centros (
                    codigo TEXT PRIMARY KEY,
                    nombre TEXT NOT NULL,
                    tipo TEXT NOT NULL DEFAULT 'CL',
                    region TEXT NOT NULL DEFAULT 'Nacional',
                    activo INTEGER NOT NULL DEFAULT 1,
                    dias_transito INTEGER NOT NULL DEFAULT 0,
                    hora_salida TEXT NOT NULL DEFAULT '07:00',
                    hora_llegada TEXT NOT NULL DEFAULT '12:00'
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS skus (
                    codigo TEXT PRIMARY KEY,
                    descripcion TEXT NOT NULL,
                    nombre_corto TEXT NOT NULL,
                    cajas_por_paleta INTEGER NOT NULL DEFAULT 66,
                    unidad TEXT NOT NULL DEFAULT 'C24',
                    familia TEXT NOT NULL DEFAULT 'Agua'
                )
                """
            )
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS semanas (
                    id {id_pk},
                    ejercicio INTEGER NOT NULL DEFAULT 2027,
                    numero_semana INTEGER NOT NULL,
                    etiqueta TEXT NOT NULL,
                    fecha_inicio TEXT DEFAULT '',
                    fecha_fin TEXT DEFAULT '',
                    archivo_origen TEXT DEFAULT '',
                    cargado_en TEXT NOT NULL,
                    UNIQUE(ejercicio, numero_semana)
                )
                """
            )
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS despachos (
                    id {id_pk},
                    semana_id INTEGER NOT NULL REFERENCES semanas(id) ON DELETE CASCADE,
                    planta TEXT NOT NULL DEFAULT 'RP06',
                    sku TEXT NOT NULL,
                    descripcion TEXT NOT NULL,
                    fecha_entrega TEXT DEFAULT '',
                    pedido TEXT NOT NULL,
                    cajas INTEGER NOT NULL DEFAULT 0,
                    unidad TEXT DEFAULT '',
                    centro TEXT NOT NULL,
                    fecha_salida TEXT DEFAULT '',
                    creado_por TEXT DEFAULT '',
                    creado_el TEXT DEFAULT '',
                    paletas REAL NOT NULL DEFAULT 0,
                    cjs_x_pal INTEGER NOT NULL DEFAULT 0,
                    tipo_vehiculo TEXT NOT NULL DEFAULT 'Gandola',
                    tipo_viaje TEXT NOT NULL DEFAULT 'S/C',
                    estado_ruta TEXT NOT NULL DEFAULT 'AUTO',
                    created_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS import_logs (
                    id {id_pk},
                    archivo TEXT NOT NULL,
                    ejercicio INTEGER NOT NULL,
                    numero_semana INTEGER NOT NULL,
                    filas INTEGER NOT NULL DEFAULT 0,
                    pedidos_unicos INTEGER NOT NULL DEFAULT 0,
                    total_cajas INTEGER NOT NULL DEFAULT 0,
                    cargado_en TEXT NOT NULL
                )
                """
            )
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS usuarios (
                    id {id_pk},
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    nombre TEXT NOT NULL DEFAULT '',
                    rol TEXT NOT NULL DEFAULT 'logistica',
                    activo INTEGER NOT NULL DEFAULT 1,
                    session_version INTEGER NOT NULL DEFAULT 1,
                    ultimo_login TEXT DEFAULT '',
                    creado_en TEXT NOT NULL
                )
                """
            )
            db.execute(
                f"""
                CREATE TABLE IF NOT EXISTS auditoria_seguridad (
                    id {id_pk},
                    fecha TEXT NOT NULL,
                    usuario TEXT DEFAULT '',
                    evento TEXT NOT NULL,
                    ip TEXT DEFAULT '',
                    detalle TEXT DEFAULT ''
                )
                """
            )

            # Índices para consultas rápidas de agregación
            db.execute("CREATE INDEX IF NOT EXISTS idx_despachos_semana ON despachos(semana_id)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_despachos_centro ON despachos(centro)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_despachos_pedido ON despachos(pedido)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_despachos_sku ON despachos(sku)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_auditoria_fecha ON auditoria_seguridad(fecha)")

            # Migración segura de columnas de horario/tránsito para bases existentes
            migrated_horarios = False
            if db.pg:
                col_check = db.fetchone(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_name = 'centros' AND column_name = 'dias_transito'
                    """
                )
                if not col_check:
                    migrated_horarios = True
                    db.execute("ALTER TABLE centros ADD COLUMN IF NOT EXISTS dias_transito INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE centros ADD COLUMN IF NOT EXISTS hora_salida TEXT NOT NULL DEFAULT '07:00'")
                    db.execute("ALTER TABLE centros ADD COLUMN IF NOT EXISTS hora_llegada TEXT NOT NULL DEFAULT '12:00'")
            else:
                cols_info = db.fetchall("PRAGMA table_info(centros)")
                col_names = {c["name"] for c in cols_info}
                if "dias_transito" not in col_names:
                    migrated_horarios = True
                    db.execute("ALTER TABLE centros ADD COLUMN dias_transito INTEGER NOT NULL DEFAULT 0")
                if "hora_salida" not in col_names:
                    migrated_horarios = True
                    db.execute("ALTER TABLE centros ADD COLUMN hora_salida TEXT NOT NULL DEFAULT '07:00'")
                if "hora_llegada" not in col_names:
                    migrated_horarios = True
                    db.execute("ALTER TABLE centros ADD COLUMN hora_llegada TEXT NOT NULL DEFAULT '12:00'")

            # Purgar estrictamente cualquier centro o despacho fuera de los 21 centros oficiales
            placeholders = ",".join(["?"] * len(DEFAULT_CENTROS))
            codigos_oficiales = [c[0] for c in DEFAULT_CENTROS]
            db.execute(f"DELETE FROM centros WHERE codigo NOT IN ({placeholders})", codigos_oficiales)
            db.execute(f"DELETE FROM despachos WHERE centro NOT IN ({placeholders})", codigos_oficiales)

            if migrated_horarios:
                # Migrar estados legacy por defecto a modo AUTO dinámico por horario
                db.execute(
                    "UPDATE despachos SET estado_ruta = 'AUTO' WHERE estado_ruta IN ('En Ruta', 'Programado', '')"
                )

            # Seed / sincronización de los 21 centros oficiales
            for cod, nom, tipo, reg, dias, h_sal, h_lle in DEFAULT_CENTROS:
                if db.pg:
                    if migrated_horarios:
                        db.execute(
                            """
                            INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (codigo) DO UPDATE SET
                                nombre = EXCLUDED.nombre,
                                tipo = EXCLUDED.tipo,
                                region = EXCLUDED.region,
                                dias_transito = EXCLUDED.dias_transito,
                                hora_salida = EXCLUDED.hora_salida,
                                hora_llegada = EXCLUDED.hora_llegada
                            """,
                            (cod, nom, tipo, reg, dias, h_sal, h_lle),
                        )
                    else:
                        db.execute(
                            """
                            INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT (codigo) DO NOTHING
                            """,
                            (cod, nom, tipo, reg, dias, h_sal, h_lle),
                        )
                else:
                    if migrated_horarios:
                        db.execute(
                            """
                            INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(codigo) DO UPDATE SET
                                nombre = excluded.nombre,
                                tipo = excluded.tipo,
                                region = excluded.region,
                                dias_transito = excluded.dias_transito,
                                hora_salida = excluded.hora_salida,
                                hora_llegada = excluded.hora_llegada
                            """,
                            (cod, nom, tipo, reg, dias, h_sal, h_lle),
                        )
                    else:
                        db.execute(
                            """
                            INSERT OR IGNORE INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (cod, nom, tipo, reg, dias, h_sal, h_lle),
                        )

            for cod, desc, corto, cjp, uni, fam in DEFAULT_SKUS:
                if db.pg:
                    db.execute(
                        "INSERT INTO skus (codigo, descripcion, nombre_corto, cajas_por_paleta, unidad, familia) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (codigo) DO NOTHING",
                        (cod, desc, corto, cjp, uni, fam),
                    )
                else:
                    db.execute(
                        "INSERT OR IGNORE INTO skus (codigo, descripcion, nombre_corto, cajas_por_paleta, unidad, familia) VALUES (?, ?, ?, ?, ?, ?)",
                        (cod, desc, corto, cjp, uni, fam),
                    )

        _db_initialized = True


def upsert_centro(
    db: CompatConnection,
    codigo: str,
    nombre: Optional[str] = None,
    tipo: str = "CL",
    region: str = "Nacional",
    dias_transito: Optional[int] = None,
    hora_salida: Optional[str] = None,
    hora_llegada: Optional[str] = None,
) -> bool:
    """Actualiza solo centros dentro de los 21 centros oficiales de Planta Minalba (RP06)."""
    cod = str(codigo or "").strip().upper()
    if not cod or cod not in CENTROS_OFICIALES_SET:
        return False
    base = CENTROS_OFICIALES_MAP[cod]
    nom = (nombre or "").strip() or base[1]
    tp = (tipo or "").strip().upper() or base[2]
    reg = (region or "").strip() or base[3]
    dias = max(0, min(7, int(dias_transito))) if dias_transito is not None else base[4]
    h_sal = normalizar_hhmm(hora_salida, base[5])
    h_lle = normalizar_hhmm(hora_llegada, base[6])

    if db.pg:
        if nombre is not None or dias_transito is not None or hora_salida is not None or hora_llegada is not None:
            db.execute(
                """
                INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (codigo) DO UPDATE SET
                    nombre = EXCLUDED.nombre,
                    tipo = EXCLUDED.tipo,
                    region = EXCLUDED.region,
                    dias_transito = EXCLUDED.dias_transito,
                    hora_salida = EXCLUDED.hora_salida,
                    hora_llegada = EXCLUDED.hora_llegada
                """,
                (cod, nom, tp, reg, dias, h_sal, h_lle),
            )
        else:
            db.execute(
                """
                INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (codigo) DO NOTHING
                """,
                (cod, nom, tp, reg, dias, h_sal, h_lle),
            )
    else:
        if nombre is not None or dias_transito is not None or hora_salida is not None or hora_llegada is not None:
            db.execute(
                """
                INSERT INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(codigo) DO UPDATE SET
                    nombre = excluded.nombre,
                    tipo = excluded.tipo,
                    region = excluded.region,
                    dias_transito = excluded.dias_transito,
                    hora_salida = excluded.hora_salida,
                    hora_llegada = excluded.hora_llegada
                """,
                (cod, nom, tp, reg, dias, h_sal, h_lle),
            )
        else:
            db.execute(
                """
                INSERT OR IGNORE INTO centros (codigo, nombre, tipo, region, dias_transito, hora_salida, hora_llegada)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cod, nom, tp, reg, dias, h_sal, h_lle),
            )
    return True


def upsert_sku(
    db: CompatConnection,
    codigo: str,
    descripcion: str,
    cajas_por_paleta: int = 66,
    unidad: str = "C24",
) -> None:
    cod = str(codigo or "").strip()
    if not cod:
        return
    desc = str(descripcion or "").strip() or f"SKU {cod}"
    fam = "Sparkling" if "SPARKLING" in desc.upper() else "Agua"
    corto = desc.replace("MINALBA AGUA PET ", "").replace("MINALBA ", "").strip()[:26]
    if db.pg:
        db.execute(
            """
            INSERT INTO skus (codigo, descripcion, nombre_corto, cajas_por_paleta, unidad, familia)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (codigo) DO NOTHING
            """,
            (cod, desc, corto, cajas_por_paleta or 66, unidad or "C24", fam),
        )
    else:
        db.execute(
            """
            INSERT OR IGNORE INTO skus (codigo, descripcion, nombre_corto, cajas_por_paleta, unidad, familia)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (cod, desc, corto, cajas_por_paleta or 66, unidad or "C24", fam),
        )


# ── Gestión de Usuarios Encriptados y Auditoría de Seguridad ─────────────────

def upsert_user(
    db: CompatConnection,
    username: str,
    password: str,
    nombre: str = "",
    rol: str = "logistica",
    activo: int = 1,
) -> None:
    uname = username.strip().lower()
    rol_ok = rol.strip().lower()
    if rol_ok not in ROLES_VALIDOS:
        rol_ok = "logistica"
    pw_hash = generate_password_hash(password, method=PASSWORD_HASH_METHOD)
    ts = now_iso()
    if db.pg:
        db.execute(
            """
            INSERT INTO usuarios (username, password_hash, nombre, rol, activo, session_version, creado_en)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT (username) DO UPDATE SET
                password_hash = EXCLUDED.password_hash,
                nombre = EXCLUDED.nombre,
                rol = EXCLUDED.rol,
                activo = EXCLUDED.activo,
                session_version = COALESCE(usuarios.session_version, 1) + 1
            """,
            (uname, pw_hash, nombre or uname, rol_ok, int(activo), ts),
        )
    else:
        db.execute(
            """
            INSERT INTO usuarios (username, password_hash, nombre, rol, activo, session_version, creado_en)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(username) DO UPDATE SET
                password_hash = excluded.password_hash,
                nombre = excluded.nombre,
                rol = excluded.rol,
                activo = excluded.activo,
                session_version = COALESCE(usuarios.session_version, 1) + 1
            """,
            (uname, pw_hash, nombre or uname, rol_ok, int(activo), ts),
        )


def verificar_usuario(username: str, password: str) -> Optional[Dict[str, Any]]:
    uname = (username or "").strip().lower()
    if not uname or not password:
        check_password_hash(_DUMMY_HASH, password or "")
        return None
    with get_db() as db:
        row = db.fetchone(
            "SELECT id, username, password_hash, nombre, rol, activo, session_version FROM usuarios WHERE LOWER(username) = ?",
            (uname,),
        )
        if not row or not int(row["activo"]):
            check_password_hash(_DUMMY_HASH, password)
            return None
        if not check_password_hash(row["password_hash"], password):
            return None
        db.execute("UPDATE usuarios SET ultimo_login = ? WHERE id = ?", (now_iso(), row["id"]))
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "nombre": row["nombre"] or row["username"],
            "rol": row["rol"],
            "session_version": int(row["session_version"] or 1),
        }


def get_user_auth_state(user_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as db:
        row = db.fetchone(
            "SELECT id, username, nombre, rol, activo, session_version FROM usuarios WHERE id = ?",
            (int(user_id),),
        )
        if not row:
            return None
        return {
            "id": int(row["id"]),
            "username": row["username"],
            "nombre": row["nombre"] or row["username"],
            "rol": row["rol"],
            "activo": int(row["activo"]),
            "session_version": int(row["session_version"] or 1),
        }


def count_users() -> int:
    with get_db() as db:
        r = db.fetchone("SELECT COUNT(*) AS n FROM usuarios")
        return int(r["n"]) if r else 0


def registrar_auditoria(evento: str, usuario: str = "", ip: str = "", detalle: str = "") -> None:
    try:
        with get_db() as db:
            db.execute(
                "INSERT INTO auditoria_seguridad (fecha, usuario, evento, ip, detalle) VALUES (?, ?, ?, ?, ?)",
                (now_iso(), (usuario or "")[:80], (evento or "")[:80], (ip or "")[:64], (detalle or "")[:500]),
            )
    except Exception:
        pass
