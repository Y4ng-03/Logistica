"""
app.py — Servidor Flask en tiempo real (SSE) para el
Tablero de Logística y Distribución · Planta Minalba (RP06).
Compatible con SQLite local y PostgreSQL (Supabase) + Render.
"""

import json
import os
import queue
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, Response, g, jsonify, render_template, request, send_file

from db import (
    CENTROS_OFICIALES_SET,
    get_db,
    init_db,
    is_centro_oficial,
    is_postgres,
    normalizar_hhmm,
    now_iso,
    plant_now,
    registrar_auditoria,
    upsert_centro,
    upsert_sku,
)
from excel_io import export_programa_excel, parse_catalogo_centros_file, parse_programa_file
from seed_semana49 import get_semana_49_parsed
from seguridad import configurar_seguridad, ensure_csrf_token, get_client_ip, validar_archivo_hoja

app = Flask(__name__, static_folder="static", template_folder="templates")
configurar_seguridad(app)

# ── Bus de eventos en vivo (SSE) ──────────────────────────────────────────────
_sse_lock = threading.Lock()
_sse_clients: List["queue.Queue[str]"] = []


def broadcast_event(event_type: str, payload: Optional[Dict[str, Any]] = None) -> None:
    msg = json.dumps({"type": event_type, "ts": now_iso(), "data": payload or {}}, ensure_ascii=False)
    with _sse_lock:
        dead: List[queue.Queue] = []
        for q in _sse_clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                dead.append(q)
        for q in dead:
            if q in _sse_clients:
                _sse_clients.remove(q)


def _ensure_semana(
    db: Any,
    ejercicio: int,
    numero_semana: int,
    etiqueta: str,
    fecha_inicio: str,
    fecha_fin: str,
    archivo_origen: str,
) -> int:
    row = db.fetchone(
        "SELECT id FROM semanas WHERE ejercicio = ? AND numero_semana = ?",
        (ejercicio, numero_semana),
    )
    ts = now_iso()
    if row:
        db.execute(
            """
            UPDATE semanas
            SET etiqueta = ?, fecha_inicio = ?, fecha_fin = ?, archivo_origen = ?, cargado_en = ?
            WHERE id = ?
            """,
            (etiqueta, fecha_inicio, fecha_fin, archivo_origen, ts, row["id"]),
        )
        return int(row["id"])

    if db.pg:
        res = db.fetchone(
            """
            INSERT INTO semanas (ejercicio, numero_semana, etiqueta, fecha_inicio, fecha_fin, archivo_origen, cargado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (ejercicio, numero_semana, etiqueta, fecha_inicio, fecha_fin, archivo_origen, ts),
        )
        return int(res["id"])
    else:
        cur = db.execute(
            """
            INSERT INTO semanas (ejercicio, numero_semana, etiqueta, fecha_inicio, fecha_fin, archivo_origen, cargado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ejercicio, numero_semana, etiqueta, fecha_inicio, fecha_fin, archivo_origen, ts),
        )
        return int(cur.lastrowid)


ESTADOS_RUTA_VALIDOS = ("AUTO", "Preparando", "En Ruta", "Entregado")


def calcular_estado_dinamico(
    fecha_salida: str,
    fecha_entrega: str,
    centro_info: Dict[str, Any],
    estado_guardado: str = "AUTO",
    ahora: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Calcula en tiempo real el estado Preparando -> En Ruta -> Entregado según horario del centro."""
    now_dt = ahora or plant_now()
    dias = int(centro_info.get("dias_transito") or 0)
    h_sal = normalizar_hhmm(centro_info.get("hora_salida"), "07:00")
    h_lle = normalizar_hhmm(centro_info.get("hora_llegada"), "12:00")
    sal_h, sal_m = int(h_sal[:2]), int(h_sal[3:])
    lle_h, lle_m = int(h_lle[:2]), int(h_lle[3:])

    base_date = None
    for cand in (fecha_salida, fecha_entrega):
        s = str(cand or "").strip()[:10]
        if len(s) == 10:
            try:
                base_date = datetime.strptime(s, "%Y-%m-%d").date()
                break
            except ValueError:
                pass
    if base_date is None:
        base_date = now_dt.date()

    salida_dt = datetime(base_date.year, base_date.month, base_date.day, sal_h, sal_m)
    llegada_date = base_date + timedelta(days=dias)
    llegada_dt = datetime(llegada_date.year, llegada_date.month, llegada_date.day, lle_h, lle_m)
    if llegada_dt <= salida_dt:
        llegada_dt = salida_dt + timedelta(hours=1)

    if now_dt < salida_dt:
        auto_estado = "Preparando"
        progreso_pct = 0.0
    elif now_dt < llegada_dt:
        auto_estado = "En Ruta"
        total_sec = max(1.0, (llegada_dt - salida_dt).total_seconds())
        elapsed_sec = (now_dt - salida_dt).total_seconds()
        progreso_pct = round(min(99.0, max(1.0, (elapsed_sec / total_sec) * 100.0)), 1)
    else:
        auto_estado = "Entregado"
        progreso_pct = 100.0

    est_raw = str(estado_guardado or "AUTO").strip()
    if est_raw in ("Preparando", "En Ruta", "Entregado"):
        estado_efectivo = est_raw
        modo_estado = "MANUAL"
        if est_raw == "Preparando":
            progreso_pct = 0.0
        elif est_raw == "Entregado":
            progreso_pct = 100.0
        elif est_raw == "En Ruta" and progreso_pct in (0.0, 100.0):
            progreso_pct = 50.0
    else:
        estado_efectivo = auto_estado
        modo_estado = "AUTO"

    if dias == 0:
        eta_texto = f"{h_sal} → {h_lle} (Mismo día)"
    elif dias == 1:
        eta_texto = f"{h_sal} → +1 día {h_lle}"
    else:
        eta_texto = f"{h_sal} → +{dias} días {h_lle}"

    return {
        "estado_ruta": estado_efectivo,
        "modo_estado": modo_estado,
        "dias_transito": dias,
        "hora_salida": h_sal,
        "hora_llegada": h_lle,
        "salida_iso": salida_dt.strftime("%Y-%m-%d %H:%M"),
        "llegada_iso": llegada_dt.strftime("%Y-%m-%d %H:%M"),
        "progreso_pct": progreso_pct,
        "eta_texto": eta_texto,
    }


def save_parsed_week(parsed: Dict[str, Any], filename: str, replace_week: bool = True) -> Dict[str, Any]:
    rows = parsed["rows"]
    ejercicio = int(parsed["ejercicio"])
    numero_semana = int(parsed["numero_semana"])
    etiqueta = parsed["etiqueta"]
    fecha_inicio = parsed["fecha_inicio"]
    fecha_fin = parsed["fecha_fin"]
    ts = now_iso()

    filas_validas = []
    centros_ignorados = set()
    filas_ignoradas = 0
    for r in rows:
        c = str(r.get("centro") or "").strip().upper()
        if not is_centro_oficial(c):
            filas_ignoradas += 1
            if c:
                centros_ignorados.add(c)
            continue
        r["centro"] = c
        filas_validas.append(r)

    if not filas_validas:
        raise ValueError(
            "Ninguna fila del archivo pertenece a los 21 centros oficiales activos de Planta Minalba (RP06)."
        )

    with get_db() as db:
        semana_id = _ensure_semana(db, ejercicio, numero_semana, etiqueta, fecha_inicio, fecha_fin, filename)
        if replace_week:
            db.execute("DELETE FROM despachos WHERE semana_id = ?", (semana_id,))

        skus_vistos = set()
        batch: List[Tuple[Any, ...]] = []
        pedidos_unicos = set()
        total_cajas = 0

        for r in filas_validas:
            s = r["sku"]
            if s not in skus_vistos:
                upsert_sku(db, s, r["descripcion"], r.get("cjs_x_pal") or 66, r.get("unidad") or "C24")
                skus_vistos.add(s)

            pedidos_unicos.add(r["pedido"])
            total_cajas += int(r["cajas"])
            batch.append(
                (
                    semana_id,
                    r["planta"],
                    r["sku"],
                    r["descripcion"],
                    r["fecha_entrega"],
                    r["pedido"],
                    int(r["cajas"]),
                    r["unidad"],
                    r["centro"],
                    r["fecha_salida"],
                    r["creado_por"],
                    r["creado_el"],
                    float(r["paletas"]),
                    int(r["cjs_x_pal"]),
                    r["tipo_vehiculo"],
                    r["tipo_viaje"],
                    "AUTO",
                    ts,
                )
            )

        db.executemany(
            """
            INSERT INTO despachos (
                semana_id, planta, sku, descripcion, fecha_entrega, pedido, cajas,
                unidad, centro, fecha_salida, creado_por, creado_el, paletas,
                cjs_x_pal, tipo_vehiculo, tipo_viaje, estado_ruta, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )

        db.execute(
            """
            INSERT INTO import_logs (archivo, ejercicio, numero_semana, filas, pedidos_unicos, total_cajas, cargado_en)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (filename, ejercicio, numero_semana, len(filas_validas), len(pedidos_unicos), total_cajas, ts),
        )

    return {
        "semana_id": semana_id,
        "ejercicio": ejercicio,
        "numero_semana": numero_semana,
        "etiqueta": etiqueta,
        "filas": len(filas_validas),
        "filas_ignoradas": filas_ignoradas,
        "centros_ignorados": sorted(centros_ignorados),
        "pedidos_unicos": len(pedidos_unicos),
        "total_cajas": total_cajas,
    }


def bootstrap_if_empty() -> None:
    init_db()
    with get_db() as db:
        cnt = db.fetchone("SELECT COUNT(*) AS n FROM semanas")
        if cnt and int(cnt["n"]) > 0:
            return
    parsed = get_semana_49_parsed()
    save_parsed_week(parsed, "Programa_Distribucion_Semana_49.xlsx", replace_week=True)


def _fetch_filtered_rows(
    db: Any,
    ejercicio: Optional[int],
    semana_id: Optional[int],
    centro: str,
    sku: str,
    vehiculo: str,
    fecha: str,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT
            d.*,
            s.ejercicio,
            s.numero_semana,
            s.etiqueta AS semana_etiqueta
        FROM despachos d
        JOIN semanas s ON s.id = d.semana_id
        INNER JOIN centros c_of ON c_of.codigo = d.centro
        WHERE 1=1
    """
    params: List[Any] = []
    if ejercicio:
        sql += " AND s.ejercicio = ?"
        params.append(ejercicio)
    if semana_id:
        sql += " AND d.semana_id = ?"
        params.append(semana_id)
    if centro:
        sql += " AND d.centro = ?"
        params.append(centro)
    if sku:
        sql += " AND d.sku = ?"
        params.append(sku)
    if vehiculo:
        sql += " AND LOWER(d.tipo_vehiculo) = LOWER(?)"
        params.append(vehiculo)
    if fecha:
        sql += " AND d.fecha_salida = ?"
        params.append(fecha)

    sql += " ORDER BY d.fecha_salida ASC, d.centro ASC, d.pedido ASC, d.id ASC"
    return db.fetchall(sql, params)


def _build_dashboard_payload(
    ejercicio: Optional[int],
    semana_id: Optional[int],
    centro: str,
    sku: str,
    vehiculo: str,
    fecha: str,
) -> Dict[str, Any]:
    with get_db() as db:
        semanas = db.fetchall(
            "SELECT * FROM semanas ORDER BY ejercicio DESC, numero_semana ASC"
        )
        # Resumen global por semana (para la portada de selección de semanas + contador global)
        resumen_sem_rows = db.fetchall(
            """
            SELECT
                d.semana_id,
                s.ejercicio,
                COALESCE(SUM(d.cajas), 0) AS total_cajas,
                COALESCE(SUM(d.paletas), 0) AS total_paletas,
                COUNT(DISTINCT d.pedido) AS total_viajes,
                COUNT(DISTINCT d.centro) AS total_centros,
                COUNT(DISTINCT d.sku) AS total_skus
            FROM despachos d
            JOIN semanas s ON s.id = d.semana_id
            INNER JOIN centros c_of ON c_of.codigo = d.centro
            GROUP BY d.semana_id, s.ejercicio
            """
        )
        resumen_sem_map = {int(r["semana_id"]): r for r in resumen_sem_rows}
        for s in semanas:
            st = resumen_sem_map.get(int(s["id"]), {})
            s["total_cajas"] = int(st.get("total_cajas") or 0)
            s["total_paletas"] = round(float(st.get("total_paletas") or 0), 1)
            s["total_viajes"] = int(st.get("total_viajes") or 0)
            s["total_centros"] = int(st.get("total_centros") or 0)
            s["total_skus"] = int(st.get("total_skus") or 0)

        semanas_ej = [s for s in semanas if (not ejercicio or int(s["ejercicio"]) == int(ejercicio))]
        global_acumulado = {
            "ejercicio": ejercicio or (int(semanas[0]["ejercicio"]) if semanas else 2027),
            "total_semanas": len(semanas_ej),
            "total_cajas": sum(s["total_cajas"] for s in semanas_ej),
            "total_viajes": sum(s["total_viajes"] for s in semanas_ej),
            "total_paletas": round(sum(s["total_paletas"] for s in semanas_ej), 1),
        }

        centros_list = db.fetchall("SELECT * FROM centros ORDER BY codigo ASC")
        skus_list = db.fetchall("SELECT * FROM skus ORDER BY codigo ASC")
        logs = db.fetchall("SELECT * FROM import_logs ORDER BY id DESC LIMIT 12")
        rows = _fetch_filtered_rows(db, ejercicio, semana_id, centro, sku, vehiculo, fecha)

    centros_map = {c["codigo"]: c for c in centros_list}
    skus_map = {s["codigo"]: s for s in skus_list}

    total_cajas = 0
    total_paletas = 0.0
    pedidos_map: Dict[str, Dict[str, Any]] = {}

    sku_stats: Dict[str, Dict[str, Any]] = {}
    centro_stats: Dict[str, Dict[str, Any]] = {}
    fecha_stats: Dict[str, Dict[str, Any]] = {}
    semana_stats: Dict[int, Dict[str, Any]] = {}

    # Estructuras para tablas dinámicas (cuadre exacto)
    fechas_set = set()
    viajes_cf: Dict[Tuple[str, str], set] = defaultdict(set)
    cajas_sf: Dict[Tuple[str, str], int] = defaultdict(int)
    cajas_cs: Dict[Tuple[str, str], int] = defaultdict(int)

    ahora_planta = plant_now()

    for r in rows:
        cj = int(r["cajas"] or 0)
        pal = float(r["paletas"] or 0)
        ped = str(r["pedido"])
        ctr = str(r["centro"])
        sk = str(r["sku"])
        desc = str(r["descripcion"])
        fsal = str(r["fecha_salida"] or "")
        fent = str(r["fecha_entrega"] or "")
        veh = str(r["tipo_vehiculo"] or "Gandola")
        est_raw = str(r["estado_ruta"] or "AUTO")
        sem_num = int(r["numero_semana"])
        c_info = centros_map.get(ctr, {})
        dyn = calcular_estado_dinamico(fsal, fent, c_info, est_raw, ahora=ahora_planta)
        est = dyn["estado_ruta"]

        total_cajas += cj
        total_paletas += pal
        if fsal:
            fechas_set.add(fsal)

        # Agrupar por Pedido único
        if ped not in pedidos_map:
            pedidos_map[ped] = {
                "pedido": ped,
                "planta": r["planta"],
                "centro": ctr,
                "centro_nombre": c_info.get("nombre", ctr),
                "centro_tipo": c_info.get("tipo", "CL"),
                "fecha_salida": fsal,
                "fecha_entrega": fent,
                "tipo_vehiculo": veh,
                "tipo_viaje": r["tipo_viaje"],
                "estado_ruta": est,
                "estado_guardado": est_raw,
                "modo_estado": dyn["modo_estado"],
                "dias_transito": dyn["dias_transito"],
                "hora_salida": dyn["hora_salida"],
                "hora_llegada": dyn["hora_llegada"],
                "salida_iso": dyn["salida_iso"],
                "llegada_iso": dyn["llegada_iso"],
                "progreso_pct": dyn["progreso_pct"],
                "eta_texto": dyn["eta_texto"],
                "creado_por": r["creado_por"],
                "semana_id": r["semana_id"],
                "semana_etiqueta": r["semana_etiqueta"],
                "cajas": 0,
                "paletas": 0.0,
                "posiciones": [],
            }
        pedidos_map[ped]["cajas"] += cj
        pedidos_map[ped]["paletas"] = round(pedidos_map[ped]["paletas"] + pal, 2)
        pedidos_map[ped]["posiciones"].append(
            {
                "id": r["id"],
                "sku": sk,
                "descripcion": desc,
                "nombre_corto": skus_map.get(sk, {}).get("nombre_corto", desc[:24]),
                "cajas": cj,
                "paletas": round(pal, 2),
                "cjs_x_pal": r["cjs_x_pal"],
                "unidad": r["unidad"],
            }
        )

        # Stats por SKU
        if sk not in sku_stats:
            s_info = skus_map.get(sk, {})
            sku_stats[sk] = {
                "sku": sk,
                "descripcion": desc,
                "nombre_corto": s_info.get("nombre_corto", desc[:24]),
                "familia": s_info.get("familia", "Sparkling" if "SPARKLING" in desc.upper() else "Agua"),
                "cajas": 0,
                "paletas": 0.0,
                "pedidos_set": set(),
                "centros_set": set(),
            }
        sku_stats[sk]["cajas"] += cj
        sku_stats[sk]["paletas"] = round(sku_stats[sk]["paletas"] + pal, 2)
        sku_stats[sk]["pedidos_set"].add(ped)
        sku_stats[sk]["centros_set"].add(ctr)

        # Stats por Centro
        if ctr not in centro_stats:
            centro_stats[ctr] = {
                "centro": ctr,
                "nombre": c_info.get("nombre", ctr),
                "tipo": c_info.get("tipo", "CL"),
                "region": c_info.get("region", "Nacional"),
                "dias_transito": int(c_info.get("dias_transito") or 0),
                "hora_salida": normalizar_hhmm(c_info.get("hora_salida"), "07:00"),
                "hora_llegada": normalizar_hhmm(c_info.get("hora_llegada"), "12:00"),
                "eta_texto": dyn["eta_texto"],
                "cajas": 0,
                "paletas": 0.0,
                "pedidos_set": set(),
                "gandolas_set": set(),
                "kodiaks_set": set(),
                "sku_cajas": defaultdict(int),
                "estados_pedido": {},
                "progresos_en_ruta": [],
                "modos_set": set(),
                "ultima_salida": fsal,
            }
        cs = centro_stats[ctr]
        cs["cajas"] += cj
        cs["paletas"] = round(cs["paletas"] + pal, 2)
        cs["pedidos_set"].add(ped)
        if veh.lower().startswith("gand"):
            cs["gandolas_set"].add(ped)
        else:
            cs["kodiaks_set"].add(ped)
        cs["sku_cajas"][skus_map.get(sk, {}).get("nombre_corto", desc[:22])] += cj
        if ped not in cs["estados_pedido"]:
            cs["estados_pedido"][ped] = est
            if est == "En Ruta":
                cs["progresos_en_ruta"].append(dyn["progreso_pct"])
        cs["modos_set"].add(dyn["modo_estado"])
        if fsal > cs["ultima_salida"]:
            cs["ultima_salida"] = fsal

        # Stats por Fecha
        if fsal:
            if fsal not in fecha_stats:
                fecha_stats[fsal] = {"fecha": fsal, "cajas": 0, "paletas": 0.0, "pedidos_set": set()}
            fecha_stats[fsal]["cajas"] += cj
            fecha_stats[fsal]["paletas"] = round(fecha_stats[fsal]["paletas"] + pal, 2)
            fecha_stats[fsal]["pedidos_set"].add(ped)

        # Stats por Semana (acumulado anual)
        if sem_num not in semana_stats:
            semana_stats[sem_num] = {
                "numero_semana": sem_num,
                "etiqueta": r["semana_etiqueta"],
                "cajas": 0,
                "paletas": 0.0,
                "pedidos_set": set(),
            }
        semana_stats[sem_num]["cajas"] += cj
        semana_stats[sem_num]["paletas"] = round(semana_stats[sem_num]["paletas"] + pal, 2)
        semana_stats[sem_num]["pedidos_set"].add(ped)

        # Pivots
        viajes_cf[(ctr, fsal)].add(ped)
        cajas_sf[(desc, fsal)] += cj
        cajas_cs[(ctr, desc)] += cj

    # Finalizar agregaciones
    total_viajes = len(pedidos_map)
    total_gandolas = sum(1 for p in pedidos_map.values() if p["tipo_vehiculo"].lower().startswith("gand"))
    total_kodiaks = total_viajes - total_gandolas

    por_sku = []
    for s in sorted(sku_stats.values(), key=lambda x: -x["cajas"]):
        por_sku.append(
            {
                "sku": s["sku"],
                "descripcion": s["descripcion"],
                "nombre_corto": s["nombre_corto"],
                "familia": s["familia"],
                "cajas": s["cajas"],
                "paletas": round(s["paletas"], 1),
                "viajes": len(s["pedidos_set"]),
                "centros": len(s["centros_set"]),
                "pct": round((s["cajas"] / total_cajas) * 100, 1) if total_cajas else 0.0,
            }
        )

    por_centro = []
    for c in sorted(centro_stats.values(), key=lambda x: -x["cajas"]):
        top_sku = max(c["sku_cajas"].items(), key=lambda kv: kv[1])[0] if c["sku_cajas"] else "—"
        est_vals = list(c["estados_pedido"].values())
        v_prep = sum(1 for e in est_vals if e == "Preparando")
        v_ruta = sum(1 for e in est_vals if e == "En Ruta")
        v_entr = sum(1 for e in est_vals if e == "Entregado")
        if v_ruta > 0:
            estado_dom = "En Ruta"
            progreso_dom = round(sum(c["progresos_en_ruta"]) / len(c["progresos_en_ruta"]), 1) if c["progresos_en_ruta"] else 50.0
        elif v_prep > 0:
            estado_dom = "Preparando"
            progreso_dom = 0.0
        else:
            estado_dom = "Entregado"
            progreso_dom = 100.0
        modo_dom = "MANUAL" if "MANUAL" in c["modos_set"] else "AUTO"
        por_centro.append(
            {
                "centro": c["centro"],
                "nombre": c["nombre"],
                "tipo": c["tipo"],
                "region": c["region"],
                "dias_transito": c["dias_transito"],
                "hora_salida": c["hora_salida"],
                "hora_llegada": c["hora_llegada"],
                "eta_texto": c["eta_texto"],
                "cajas": c["cajas"],
                "paletas": round(c["paletas"], 1),
                "viajes": len(c["pedidos_set"]),
                "gandolas": len(c["gandolas_set"]),
                "kodiaks": len(c["kodiaks_set"]),
                "top_sku": top_sku,
                "estado_ruta": estado_dom,
                "modo_estado": modo_dom,
                "progreso_pct": progreso_dom,
                "viajes_preparando": v_prep,
                "viajes_en_ruta": v_ruta,
                "viajes_entregados": v_entr,
                "ultima_salida": c["ultima_salida"],
                "pct": round((c["cajas"] / total_cajas) * 100, 1) if total_cajas else 0.0,
            }
        )

    por_fecha = [
        {
            "fecha": f["fecha"],
            "cajas": f["cajas"],
            "paletas": round(f["paletas"], 1),
            "viajes": len(f["pedidos_set"]),
        }
        for f in sorted(fecha_stats.values(), key=lambda x: x["fecha"])
    ]

    por_semana = []
    acum_cajas = 0
    acum_viajes = 0
    for w in sorted(semana_stats.values(), key=lambda x: x["numero_semana"]):
        vj = len(w["pedidos_set"])
        acum_cajas += w["cajas"]
        acum_viajes += vj
        por_semana.append(
            {
                "numero_semana": w["numero_semana"],
                "etiqueta": w["etiqueta"],
                "cajas": w["cajas"],
                "viajes": vj,
                "paletas": round(w["paletas"], 1),
                "acum_cajas": acum_cajas,
                "acum_viajes": acum_viajes,
            }
        )

    # Pivots exactos para cuadre
    fechas_ordenadas = sorted(fechas_set)
    centros_ordenados = sorted(centro_stats.keys())
    skus_desc_ordenados = [s["descripcion"] for s in por_sku]

    pivot_viajes = []
    for ctr in centros_ordenados:
        vals = {f: len(viajes_cf.get((ctr, f), set())) for f in fechas_ordenadas}
        tot = sum(vals.values())
        pivot_viajes.append(
            {
                "centro": ctr,
                "nombre": centros_map.get(ctr, {}).get("nombre", ctr),
                "por_fecha": vals,
                "total": tot,
            }
        )

    pivot_sku_fecha = []
    for desc in skus_desc_ordenados:
        vals = {f: cajas_sf.get((desc, f), 0) for f in fechas_ordenadas}
        pivot_sku_fecha.append(
            {
                "descripcion": desc,
                "por_fecha": vals,
                "total": sum(vals.values()),
            }
        )

    pivot_matriz = []
    for ctr in centros_ordenados:
        vals = {desc: cajas_cs.get((ctr, desc), 0) for desc in skus_desc_ordenados}
        pivot_matriz.append(
            {
                "centro": ctr,
                "nombre": centros_map.get(ctr, {}).get("nombre", ctr),
                "por_sku": vals,
                "total": sum(vals.values()),
            }
        )

    pedidos_ordenados = sorted(
        pedidos_map.values(),
        key=lambda p: (p["fecha_salida"], p["centro"], p["pedido"]),
    )

    top_sku_obj = por_sku[0] if por_sku else None
    ejercicios_disponibles = sorted({int(s["ejercicio"]) for s in semanas}, reverse=True) or [2027]

    return {
        "meta": {
            "actualizado": now_iso(),
            "motor_bd": "PostgreSQL (Supabase)" if is_postgres() else "SQLite Local",
            "ejercicios": ejercicios_disponibles,
            "semanas": semanas,
            "global_acumulado": global_acumulado,
            "centros_catalogo": centros_list,
            "skus_catalogo": skus_list,
            "import_logs": logs,
        },
        "kpis": {
            "total_cajas": total_cajas,
            "total_paletas": round(total_paletas, 1),
            "total_viajes": total_viajes,
            "total_gandolas": total_gandolas,
            "total_kodiaks": total_kodiaks,
            "centros_activos": len(centro_stats),
            "skus_activos": len(sku_stats),
            "top_sku": top_sku_obj,
        },
        "rutas_sinoptico": por_centro,
        "por_sku": por_sku,
        "por_centro": por_centro,
        "por_fecha": por_fecha,
        "por_semana": por_semana,
        "pivots": {
            "fechas": fechas_ordenadas,
            "skus_desc": skus_desc_ordenados,
            "viajes_centro_fecha": pivot_viajes,
            "cajas_sku_fecha": pivot_sku_fecha,
            "matriz_centro_sku": pivot_matriz,
        },
        "pedidos": pedidos_ordenados,
    }


# ── Rutas Web y API ───────────────────────────────────────────────────────────

@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "ts": now_iso()})


@app.route("/")
def index():
    bootstrap_if_empty()
    return render_template(
        "index.html",
        csrf_token=ensure_csrf_token(),
        usuario=getattr(g, "user", {"username": "", "nombre": "", "rol": "logistica"}),
    )


@app.route("/api/stream")
def sse_stream():
    q: "queue.Queue[str]" = queue.Queue(maxsize=40)
    with _sse_lock:
        _sse_clients.append(q)

    def _gen():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'ts': now_iso()})}\n\n"
            while True:
                try:
                    msg = q.get(timeout=25)
                    yield f"data: {msg}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _sse_lock:
                if q in _sse_clients:
                    _sse_clients.remove(q)

    return Response(
        _gen(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/dashboard")
def api_dashboard():
    bootstrap_if_empty()
    ejercicio = request.args.get("ejercicio", type=int)
    semana_id = request.args.get("semana_id", type=int)
    centro = (request.args.get("centro") or "").strip().upper()
    sku = (request.args.get("sku") or "").strip()
    vehiculo = (request.args.get("vehiculo") or "").strip()
    fecha = (request.args.get("fecha") or "").strip()
    payload = _build_dashboard_payload(ejercicio, semana_id, centro, sku, vehiculo, fecha)
    return jsonify(payload)


@app.route("/api/import/excel", methods=["POST"])
def api_import_excel():
    bootstrap_if_empty()
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No se recibió ningún archivo Excel o CSV."}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"ok": False, "error": "El archivo no tiene nombre."}), 400

    semana_override = request.form.get("numero_semana", type=int)
    ejercicio_override = request.form.get("ejercicio", type=int)
    replace_week = request.form.get("modo", "reemplazar") != "agregar"

    try:
        raw = f.read()
        ok_file, err_file = validar_archivo_hoja(raw, f.filename)
        if not ok_file:
            return jsonify({"ok": False, "error": err_file}), 400
        parsed = parse_programa_file(
            raw,
            filename=f.filename,
            semana_override=semana_override,
            ejercicio_override=ejercicio_override,
        )
        res = save_parsed_week(parsed, f.filename, replace_week=replace_week)
        registrar_auditoria(
            "import_excel",
            getattr(g, "user", {}).get("username", ""),
            get_client_ip(),
            f"{f.filename} -> {res['etiqueta']} ({res['pedidos_unicos']} viajes, {res['total_cajas']} cjs)",
        )
        broadcast_event("excel_imported", res)
        return jsonify({"ok": True, **res})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/export/excel")
def api_export_excel():
    bootstrap_if_empty()
    ejercicio = request.args.get("ejercicio", type=int)
    semana_id = request.args.get("semana_id", type=int)
    centro = (request.args.get("centro") or "").strip().upper()
    sku = (request.args.get("sku") or "").strip()
    vehiculo = (request.args.get("vehiculo") or "").strip()
    fecha = (request.args.get("fecha") or "").strip()

    with get_db() as db:
        rows = _fetch_filtered_rows(db, ejercicio, semana_id, centro, sku, vehiculo, fecha)
        centros_list = db.fetchall("SELECT * FROM centros")
        sem_label = "ACUMULADO_EJERCICIO"
        if semana_id:
            s = db.fetchone("SELECT etiqueta, ejercicio FROM semanas WHERE id = ?", (semana_id,))
            if s:
                sem_label = f"{s['etiqueta'].replace(' ', '_')}_EJ{s['ejercicio']}"
        elif ejercicio:
            sem_label = f"ACUMULADO_EJ{ejercicio}"

    centros_map = {c["codigo"]: c for c in centros_list}
    xlsx_bytes = export_programa_excel(
        rows,
        centros_map,
        titulo=f"PROGRAMA DE DISTRIBUCIÓN · {sem_label.replace('_', ' ')}",
    )
    import io

    return send_file(
        io.BytesIO(xlsx_bytes),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=f"Programa_Distribucion_Minalba_{sem_label}.xlsx",
    )


@app.route("/api/pedidos", methods=["POST"])
def api_create_pedido():
    bootstrap_if_empty()
    data = request.get_json(silent=True) or {}
    pedido = str(data.get("pedido") or "").strip()
    centro = str(data.get("centro") or "").strip().upper()
    fecha_salida = str(data.get("fecha_salida") or "").strip()
    fecha_entrega = str(data.get("fecha_entrega") or fecha_salida).strip()
    tipo_vehiculo = str(data.get("tipo_vehiculo") or "Gandola").strip()
    tipo_viaje = str(data.get("tipo_viaje") or "S/C").strip()
    estado_ruta = str(data.get("estado_ruta") or "AUTO").strip()
    if estado_ruta not in ESTADOS_RUTA_VALIDOS:
        estado_ruta = "AUTO"
    ejercicio = int(data.get("ejercicio") or 2027)
    numero_semana = int(data.get("numero_semana") or 49)
    posiciones = data.get("posiciones") or []

    if not pedido or not centro or not posiciones:
        return jsonify({"ok": False, "error": "Pedido, centro y al menos 1 SKU son obligatorios."}), 400
    if not is_centro_oficial(centro):
        return jsonify({"ok": False, "error": f"El centro {centro} no pertenece a los 21 centros oficiales de Planta Minalba."}), 400

    ts = now_iso()
    with get_db() as db:
        semana_id = _ensure_semana(
            db,
            ejercicio,
            numero_semana,
            f"Semana {numero_semana}",
            fecha_salida,
            fecha_salida,
            "Registro Web en Vivo",
        )
        upsert_centro(db, centro)
        skus_db = {s["codigo"]: s for s in db.fetchall("SELECT * FROM skus")}

        inserted = 0
        for pos in posiciones:
            sk = str(pos.get("sku") or "").strip()
            cajas = int(pos.get("cajas") or 0)
            if not sk or cajas <= 0:
                continue
            s_info = skus_db.get(sk, {})
            desc = str(pos.get("descripcion") or s_info.get("descripcion") or f"SKU {sk}").strip()
            cjp = int(pos.get("cjs_x_pal") or s_info.get("cajas_por_paleta") or 66)
            unidad = str(pos.get("unidad") or s_info.get("unidad") or "C24")
            paletas = round(cajas / cjp, 4) if cjp > 0 else 0.0
            upsert_sku(db, sk, desc, cjp, unidad)
            db.execute(
                """
                INSERT INTO despachos (
                    semana_id, planta, sku, descripcion, fecha_entrega, pedido, cajas,
                    unidad, centro, fecha_salida, creado_por, creado_el, paletas,
                    cjs_x_pal, tipo_vehiculo, tipo_viaje, estado_ruta, created_at
                ) VALUES (?, 'RP06', ?, ?, ?, ?, ?, ?, ?, ?, 'WEB_LOGISTICA', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    semana_id,
                    sk,
                    desc,
                    fecha_entrega,
                    pedido,
                    cajas,
                    unidad,
                    centro,
                    fecha_salida,
                    ts[:10],
                    paletas,
                    cjp,
                    tipo_vehiculo,
                    tipo_viaje,
                    estado_ruta,
                    ts,
                ),
            )
            inserted += 1

    if inserted == 0:
        return jsonify({"ok": False, "error": "Ninguna posición válida con cajas > 0."}), 400

    broadcast_event("pedido_created", {"pedido": pedido, "centro": centro, "posiciones": inserted})
    return jsonify({"ok": True, "pedido": pedido, "posiciones": inserted})


@app.route("/api/pedidos/<pedido>", methods=["DELETE"])
def api_delete_pedido(pedido: str):
    bootstrap_if_empty()
    semana_id = request.args.get("semana_id", type=int)
    with get_db() as db:
        if semana_id:
            db.execute("DELETE FROM despachos WHERE pedido = ? AND semana_id = ?", (pedido, semana_id))
        else:
            db.execute("DELETE FROM despachos WHERE pedido = ?", (pedido,))
    broadcast_event("pedido_deleted", {"pedido": pedido})
    return jsonify({"ok": True})


@app.route("/api/rutas/<centro>/estado", methods=["PATCH"])
def api_update_ruta_estado(centro: str):
    bootstrap_if_empty()
    data = request.get_json(silent=True) or {}
    estado = str(data.get("estado_ruta") or "AUTO").strip()
    if estado not in ESTADOS_RUTA_VALIDOS:
        return jsonify({"ok": False, "error": "Estado inválido. Use AUTO, Preparando, En Ruta o Entregado."}), 400
    semana_id = data.get("semana_id")
    ctr = centro.strip().upper()
    if not is_centro_oficial(ctr):
        return jsonify({"ok": False, "error": f"El centro {ctr} no pertenece al catálogo oficial."}), 400
    with get_db() as db:
        if semana_id:
            db.execute(
                "UPDATE despachos SET estado_ruta = ? WHERE centro = ? AND semana_id = ?",
                (estado, ctr, int(semana_id)),
            )
        else:
            db.execute("UPDATE despachos SET estado_ruta = ? WHERE centro = ?", (estado, ctr))
    broadcast_event("ruta_estado", {"centro": ctr, "estado_ruta": estado})
    return jsonify({"ok": True, "centro": ctr, "estado_ruta": estado})


@app.route("/api/centros", methods=["GET", "PUT"])
def api_centros():
    bootstrap_if_empty()
    if request.method == "GET":
        with get_db() as db:
            return jsonify({"centros": db.fetchall("SELECT * FROM centros ORDER BY codigo ASC")})
    data = request.get_json(silent=True) or {}
    codigo = str(data.get("codigo") or "").strip().upper()
    nombre = str(data.get("nombre") or "").strip()
    tipo = str(data.get("tipo") or "CL").strip().upper()
    region = str(data.get("region") or "Nacional").strip()
    dias_transito = data.get("dias_transito")
    hora_salida = data.get("hora_salida")
    hora_llegada = data.get("hora_llegada")
    if not codigo or not nombre:
        return jsonify({"ok": False, "error": "Código y nombre son obligatorios."}), 400
    if not is_centro_oficial(codigo):
        return jsonify({"ok": False, "error": f"El centro {codigo} no pertenece a los 21 centros oficiales activos."}), 400
    try:
        dias_int = max(0, min(7, int(dias_transito))) if dias_transito is not None and str(dias_transito) != "" else None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Días de tránsito inválido."}), 400
    with get_db() as db:
        upsert_centro(
            db,
            codigo,
            nombre,
            tipo,
            region,
            dias_transito=dias_int,
            hora_salida=str(hora_salida) if hora_salida is not None else None,
            hora_llegada=str(hora_llegada) if hora_llegada is not None else None,
        )
    broadcast_event("centro_updated", {"codigo": codigo, "nombre": nombre})
    return jsonify({"ok": True, "codigo": codigo, "nombre": nombre})


@app.route("/api/centros/import", methods=["POST"])
def api_import_centros():
    bootstrap_if_empty()
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No se recibió archivo."}), 400
    f = request.files["file"]
    try:
        raw = f.read()
        ok_file, err_file = validar_archivo_hoja(raw, f.filename or "centros.xlsx")
        if not ok_file:
            return jsonify({"ok": False, "error": err_file}), 400
        items = parse_catalogo_centros_file(raw, f.filename or "centros.xlsx")
        if not items:
            return jsonify({"ok": False, "error": "No se detectaron pares Código ↔ Nombre en el archivo."}), 400
        actualizados = []
        ignorados = 0
        with get_db() as db:
            for it in items:
                cod = str(it["codigo"] or "").strip().upper()
                if not is_centro_oficial(cod):
                    ignorados += 1
                    continue
                tipo = "CA" if cod.startswith(("RCM", "RP")) else ("CD" if "CD " in it["nombre"].upper() else "CL")
                upsert_centro(db, cod, it["nombre"], tipo)
                actualizados.append(it)
        broadcast_event("centros_imported", {"total": len(actualizados)})
        return jsonify({"ok": True, "actualizados": len(actualizados), "ignorados": ignorados, "centros": actualizados})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


if __name__ == "__main__":
    bootstrap_if_empty()
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
