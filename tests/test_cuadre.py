"""Verificación automática de cuadre exacto contra Programa de Distribución Semana 49."""

import app as m
from excel_io import parse_programa_file


def run_checks() -> None:
    m.bootstrap_if_empty()
    client = m.app.test_client()

    r0 = client.get("/healthz")
    assert r0.status_code == 200

    r1 = client.get("/")
    assert r1.status_code == 200 and b"Planta Minalba" in r1.data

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

    # Round-trip Excel export -> re-parse
    exp = client.get(f"/api/export/excel?ejercicio=2027&semana_id={sem49['id']}")
    assert exp.status_code == 200 and len(exp.data) > 5000
    re_parsed = parse_programa_file(exp.data, "Programa_Semana_49.xlsx")
    assert sum(x["cajas"] for x in re_parsed["rows"]) == 100999
    assert len({x["pedido"] for x in re_parsed["rows"]}) == 53

    # Test toggle estado ruta
    st = client.patch("/api/rutas/RCM4/estado", json={"estado_ruta": "Entregado"})
    assert st.status_code == 200 and st.get_json()["ok"] is True
    client.patch("/api/rutas/RCM4/estado", json={"estado_ruta": "En Ruta"})

    print("OK: CUADRE 100% EXACTO VERIFICADO + EXPORT/RE-IMPORT EXCEL + API EN VIVO!")


if __name__ == "__main__":
    run_checks()
