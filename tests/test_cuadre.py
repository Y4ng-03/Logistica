"""Verificación automática de cuadre Semana 49, 21 centros oficiales y motor de horarios."""

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as m
from db import CENTROS_OFICIALES_SET, get_db, upsert_user
from excel_io import parse_programa_file


def _auth_client(client):
    with get_db() as db:
        u = db.fetchone("SELECT id, username, nombre, rol, session_version FROM usuarios WHERE activo = 1 LIMIT 1")
        if not u:
            upsert_user(db, "test_admin", "TestPass#2027!", "Admin Test", "admin", 1)
            u = db.fetchone("SELECT id, username, nombre, rol, session_version FROM usuarios WHERE username = 'test_admin'")
    csrf = "test-csrf-token-1234567890-abcdef"
    now_ts = datetime.now().timestamp()
    with client.session_transaction() as sess:
        sess["user_id"] = int(u["id"])
        sess["username"] = u["username"]
        sess["nombre"] = u["nombre"]
        sess["rol"] = u["rol"]
        sess["session_version"] = int(u["session_version"] or 1)
        sess["login_ts"] = now_ts
        sess["last_seen"] = now_ts
        sess["csrf_token"] = csrf
    return {"X-CSRF-Token": csrf}


def run_checks() -> None:
    m.bootstrap_if_empty()
    client = m.app.test_client()

    # 1. Healthz público y protección OWASP en rutas privadas
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 302
    assert client.get("/api/dashboard").status_code == 401

    headers = _auth_client(client)

    r1 = client.get("/")
    assert r1.status_code == 200 and b"Planta Minalba" in r1.data

    # 2. Catálogo exacto de 21 centros oficiales + días de tránsito
    centros_resp = client.get("/api/centros").get_json()["centros"]
    assert len(centros_resp) == 21, f"Esperados 21 centros oficiales, hay {len(centros_resp)}"
    codigos_db = {c["codigo"] for c in centros_resp}
    assert codigos_db == set(CENTROS_OFICIALES_SET), "Los códigos en BD no coinciden con los 21 oficiales"
    dias_map = {c["codigo"]: int(c["dias_transito"]) for c in centros_resp}
    for c1 in ("RP09", "V088", "V099", "V068", "V044", "V019"):
        assert dias_map[c1] == 1, f"{c1} debe tener dias_transito=1, tiene {dias_map[c1]}"
    assert dias_map["V041"] == 2, f"V041 debe tener dias_transito=2, tiene {dias_map['V041']}"
    for c0 in ("RCM4", "RP02", "V010", "V001", "V078", "V046", "V035", "V007", "V084", "V067", "V065", "V062", "V025", "V006"):
        assert dias_map[c0] == 0, f"{c0} debe tener dias_transito=0, tiene {dias_map[c0]}"

    # 3. Cuadre exacto Semana 49
    d_all = client.get("/api/dashboard?ejercicio=2027").get_json()
    sem49 = next((s for s in d_all["meta"]["semanas"] if s["numero_semana"] == 49), None)
    assert sem49 is not None, "Semana 49 no encontrada"
    d = client.get(f"/api/dashboard?ejercicio=2027&semana_id={sem49['id']}").get_json()
    k = d["kpis"]
    print(
        f"KPIs Semana 49: {k['total_viajes']} viajes | {k['total_cajas']:,} cajas | "
        f"{k['centros_activos']} centros | {k['skus_activos']} SKUs"
    )
    assert k["total_viajes"] == 53, f"Esperado 53 viajes, dio {k['total_viajes']}"
    assert k["total_cajas"] == 100999, f"Esperado 100999 cajas, dio {k['total_cajas']}"
    assert k["centros_activos"] == 20, f"Esperado 20 centros, dio {k['centros_activos']}"
    assert k["skus_activos"] == 9, f"Esperado 9 SKUs, dio {k['skus_activos']}"

    por_centro = {c["centro"]: c for c in d["por_centro"]}
    assert por_centro["RCM4"]["viajes"] == 9 and por_centro["RCM4"]["cajas"] == 16729
    assert por_centro["V001"]["viajes"] == 13 and por_centro["V001"]["cajas"] == 24614
    assert por_centro["V078"]["viajes"] == 5 and por_centro["V078"]["cajas"] == 9252

    por_fecha = {f["fecha"]: (f["viajes"], f["cajas"]) for f in d["por_fecha"]}
    assert por_fecha["2026-11-30"] == (8, 15825)
    assert por_fecha["2026-12-01"] == (10, 18313)
    assert por_fecha["2026-12-02"] == (8, 16318)
    assert por_fecha["2026-12-03"] == (14, 27865)
    assert por_fecha["2026-12-04"] == (13, 22678)

    por_sku = {s["sku"]: s["cajas"] for s in d["por_sku"]}
    assert por_sku["123517"] == 31878
    assert por_sku["1013371"] == 20943
    assert por_sku["95722"] == 13420
    assert por_sku["95723"] == 12978

    # 4. Motor automático de horarios (Preparando -> En Ruta -> Entregado)
    c_mismo_dia = {"dias_transito": 0, "hora_salida": "07:00", "hora_llegada": "12:00"}
    r_prep = m.calcular_estado_dinamico("2026-12-07", "2026-12-07", c_mismo_dia, "AUTO", ahora=datetime(2026, 12, 7, 6, 30))
    assert r_prep["estado_ruta"] == "Preparando" and r_prep["progreso_pct"] == 0.0 and r_prep["modo_estado"] == "AUTO"

    r_ruta = m.calcular_estado_dinamico("2026-12-07", "2026-12-07", c_mismo_dia, "AUTO", ahora=datetime(2026, 12, 7, 9, 30))
    assert r_ruta["estado_ruta"] == "En Ruta" and r_ruta["progreso_pct"] == 50.0 and r_ruta["modo_estado"] == "AUTO"

    r_entr = m.calcular_estado_dinamico("2026-12-07", "2026-12-07", c_mismo_dia, "AUTO", ahora=datetime(2026, 12, 7, 12, 5))
    assert r_entr["estado_ruta"] == "Entregado" and r_entr["progreso_pct"] == 100.0

    # +1 día (ej. V088 CD ANZOATEGUI) y +2 días (V041 CL NUEVA ESPARTA)
    c_1d = {"dias_transito": 1, "hora_salida": "07:00", "hora_llegada": "09:00"}
    assert m.calcular_estado_dinamico("2026-12-07", "", c_1d, "AUTO", ahora=datetime(2026, 12, 7, 22, 0))["estado_ruta"] == "En Ruta"
    assert m.calcular_estado_dinamico("2026-12-07", "", c_1d, "AUTO", ahora=datetime(2026, 12, 8, 9, 1))["estado_ruta"] == "Entregado"

    c_2d = {"dias_transito": 2, "hora_salida": "07:00", "hora_llegada": "10:00"}
    assert m.calcular_estado_dinamico("2026-12-07", "", c_2d, "AUTO", ahora=datetime(2026, 12, 8, 18, 0))["estado_ruta"] == "En Ruta"
    assert m.calcular_estado_dinamico("2026-12-07", "", c_2d, "AUTO", ahora=datetime(2026, 12, 9, 10, 5))["estado_ruta"] == "Entregado"

    # Override manual
    r_man = m.calcular_estado_dinamico("2026-12-07", "", c_mismo_dia, "Preparando", ahora=datetime(2026, 12, 7, 15, 0))
    assert r_man["estado_ruta"] == "Preparando" and r_man["modo_estado"] == "MANUAL"

    # 5. Filtro estricto al subir Excel: ignora centros externos (V002, V999)
    fake_parsed = {
        "ejercicio": 2099,
        "numero_semana": 1,
        "etiqueta": "Semana 1",
        "fecha_inicio": "2099-01-01",
        "fecha_fin": "2099-01-01",
        "rows": [
            {
                "planta": "RP06", "sku": "123517", "descripcion": "MINALBA AGUA PET TR 600MLx24UN",
                "fecha_entrega": "2099-01-01", "pedido": "TEST001", "cajas": 500, "unidad": "C24",
                "centro": "V001", "fecha_salida": "2099-01-01", "creado_por": "TEST",
                "creado_el": "2099-01-01", "paletas": 7.5, "cjs_x_pal": 66,
                "tipo_vehiculo": "Gandola", "tipo_viaje": "S/C",
            },
            {
                "planta": "RP06", "sku": "123517", "descripcion": "MINALBA AGUA PET TR 600MLx24UN",
                "fecha_entrega": "2099-01-01", "pedido": "TEST002", "cajas": 999, "unidad": "C24",
                "centro": "V002", "fecha_salida": "2099-01-01", "creado_por": "TEST",
                "creado_el": "2099-01-01", "paletas": 15.0, "cjs_x_pal": 66,
                "tipo_vehiculo": "Gandola", "tipo_viaje": "S/C",
            },
            {
                "planta": "RP06", "sku": "123517", "descripcion": "MINALBA AGUA PET TR 600MLx24UN",
                "fecha_entrega": "2099-01-01", "pedido": "TEST003", "cajas": 888, "unidad": "C24",
                "centro": "V999", "fecha_salida": "2099-01-01", "creado_por": "TEST",
                "creado_el": "2099-01-01", "paletas": 13.0, "cjs_x_pal": 66,
                "tipo_vehiculo": "Gandola", "tipo_viaje": "S/C",
            },
        ],
    }
    res_imp = m.save_parsed_week(fake_parsed, "test_filtro.xlsx", replace_week=True)
    assert res_imp["filas"] == 1 and res_imp["filas_ignoradas"] == 2
    assert res_imp["centros_ignorados"] == ["V002", "V999"]
    assert res_imp["total_cajas"] == 500
    # Limpiar semana temporal de prueba
    with get_db() as db:
        db.execute("DELETE FROM semanas WHERE id = ?", (res_imp["semana_id"],))
        db.execute("DELETE FROM import_logs WHERE archivo = 'test_filtro.xlsx'")

    # 6. Round-trip Excel export -> re-parse
    exp = client.get(f"/api/export/excel?ejercicio=2027&semana_id={sem49['id']}")
    assert exp.status_code == 200 and len(exp.data) > 5000
    re_parsed = parse_programa_file(exp.data, "Programa_Semana_49.xlsx")
    assert sum(x["cajas"] for x in re_parsed["rows"]) == 100999
    assert len({x["pedido"] for x in re_parsed["rows"]}) == 53

    # 7. API centros (rechaza no oficial, guarda horario oficial) y estado ruta
    bad_c = client.put("/api/centros", json={"codigo": "V999", "nombre": "Centro Falso"}, headers=headers)
    assert bad_c.status_code == 400

    ok_c = client.put(
        "/api/centros",
        json={"codigo": "V006", "nombre": "CL LA GUAIRA", "tipo": "CL", "region": "Capital", "dias_transito": 0, "hora_salida": "07:00", "hora_llegada": "11:30"},
        headers=headers,
    )
    assert ok_c.status_code == 200 and ok_c.get_json()["ok"] is True

    st = client.patch("/api/rutas/RCM4/estado", json={"estado_ruta": "Preparando", "semana_id": sem49["id"]}, headers=headers)
    assert st.status_code == 200 and st.get_json()["ok"] is True
    st_auto = client.patch("/api/rutas/RCM4/estado", json={"estado_ruta": "AUTO", "semana_id": sem49["id"]}, headers=headers)
    assert st_auto.status_code == 200 and st_auto.get_json()["ok"] is True

    print("OK: 21 CENTROS OFICIALES + MOTOR AUTOMATICO DE HORARIOS + FILTRO EXCEL + CUADRE 100% VERIFICADOS!")


if __name__ == "__main__":
    run_checks()
