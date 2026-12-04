"""
excel_io.py — Importador inteligente y Exportador exacto en Excel (.xlsx / .csv)
calibrado con el Programa de Distribución semanal de Planta Minalba (RP06).
"""

import csv
import io
import re
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def _norm_header(val: Any) -> str:
    txt = str(val or "").strip().lower()
    txt = (
        txt.replace("á", "a")
        .replace("é", "e")
        .replace("í", "i")
        .replace("ó", "o")
        .replace("ú", "u")
        .replace(".", " ")
        .replace("_", " ")
    )
    return re.sub(r"\s+", " ", txt).strip()


def _parse_date_iso(val: Any) -> str:
    if val is None or val == "":
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).strip()
    if not s or s.lower() == "nan":
        return ""
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s[:10]


def _fmt_date_polar(iso: str) -> str:
    if not iso or len(iso) < 10:
        return iso or ""
    try:
        return datetime.strptime(iso[:10], "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        if val != val:  # NaN
            return default
        return int(round(val))
    s = str(val).strip().replace(",", "")
    if not s or s.lower() == "nan":
        return default
    try:
        return int(round(float(s)))
    except ValueError:
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        if val != val:  # NaN
            return default
        return float(val)
    s = str(val).strip().replace(",", ".")
    if not s or s.lower() == "nan":
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _clean_code(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float):
        if val != val:
            return ""
        if val.is_integer():
            return str(int(val))
    s = str(val).strip()
    if s.lower() == "nan":
        return ""
    if s.endswith(".0") and s[:-2].isdigit():
        return s[:-2]
    return s


# Mapeo flexible de columnas del Excel del Programa de Distribución
_COL_ALIASES = {
    "planta": ("planta",),
    "sku": ("sku", "codigo sku", "cod sku", "material"),
    "descripcion": ("descripcion", "descripcion sku", "producto"),
    "fecha_entrega": ("fe entrega", "fecha entrega", "f entrega"),
    "pedido": ("pedido", "nro pedido", "numero pedido", "orden"),
    "cajas": ("cajas", "cantidad", "cant cajas"),
    "unidad": ("unidad", "um", "und"),
    "centro": ("centro", "destino", "cod centro"),
    "fecha_salida": ("fe salida", "fecha salida", "f salida"),
    "creado_por": ("creado por", "usuario"),
    "creado_el": ("creado el", "fecha creacion"),
    "paletas": ("paletas", "cant paletas"),
    "cjs_x_pal": ("cjs x pal", "cajas x pal", "cajas por paleta"),
    "tipo_vehiculo": ("tipo de vehiculo", "tipo vehiculo", "vehiculo"),
    "tipo_viaje": ("tipo de viaje", "tipo viaje"),
}


def _match_header_row(row_vals: List[Any]) -> Optional[Dict[str, int]]:
    normed = [_norm_header(v) for v in row_vals]
    col_map: Dict[str, int] = {}
    for idx, h in enumerate(normed):
        if not h:
            continue
        for field, aliases in _COL_ALIASES.items():
            if field not in col_map and h in aliases:
                col_map[field] = idx
    required = {"sku", "pedido", "cajas", "centro"}
    if required.issubset(col_map.keys()):
        return col_map
    return None


def _extract_week_from_text(text: str) -> Optional[int]:
    if not text:
        return None
    m = re.search(r"(?:semana|sem|s)\s*[-_#:]?\s*(\d{1,2})\b", text, re.IGNORECASE)
    if m:
        num = int(m.group(1))
        if 1 <= num <= 53:
            return num
    return None


def parse_programa_file(
    raw_bytes: bytes,
    filename: str = "programa.xlsx",
    semana_override: Optional[int] = None,
    ejercicio_override: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Lee un archivo .xlsx / .xlsm / .csv del Programa de Distribución,
    detecta automáticamente la hoja de datos, ignora filas vacías o de plantilla
    y devuelve los registros normalizados + metadatos de semana y ejercicio.
    """
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    detected_week: Optional[int] = _extract_week_from_text(filename)
    rows_parsed: List[Dict[str, Any]] = []

    def _process_matrix(matrix: List[List[Any]], sheet_hint: str = "") -> List[Dict[str, Any]]:
        nonlocal detected_week
        if detected_week is None:
            detected_week = _extract_week_from_text(sheet_hint)
        best_col_map: Optional[Dict[str, int]] = None
        best_header_idx = -1

        # Buscar la fila de encabezados con más registros válidos debajo (por si hay bloque ejemplo arriba)
        candidates: List[Tuple[int, Dict[str, int]]] = []
        for idx, row in enumerate(matrix[:80]):
            if detected_week is None:
                for cell in row[:6]:
                    if cell and isinstance(cell, str) and "semana" in cell.lower():
                        w = _extract_week_from_text(cell)
                        if w:
                            detected_week = w
            cmap = _match_header_row(row)
            if cmap:
                candidates.append((idx, cmap))

        if not candidates:
            return []

        # Elegir el encabezado que tenga más filas de datos válidos inmediatamente debajo
        best_rows: List[Dict[str, Any]] = []
        for h_idx, cmap in candidates:
            extracted: List[Dict[str, Any]] = []
            for r_idx in range(h_idx + 1, len(matrix)):
                row = matrix[r_idx]
                if not row:
                    continue
                # Detener si aparece otro encabezado de bloque
                if _match_header_row(row):
                    break

                def _get(field: str) -> Any:
                    c = cmap.get(field)
                    return row[c] if (c is not None and c < len(row)) else None

                pedido = _clean_code(_get("pedido"))
                sku = _clean_code(_get("sku"))
                centro = _clean_code(_get("centro")).upper()
                cajas = _safe_int(_get("cajas"), 0)

                # Ignorar filas plantilla vacías (ej: ,,,,,,,,,,,,NaN,NaN,Kodiak,0,1,S/C)
                if not pedido or not sku or not centro or cajas <= 0:
                    continue

                planta = _clean_code(_get("planta")).upper() or "RP06"
                desc = str(_get("descripcion") or "").strip() or f"SKU {sku}"
                fe_entrega = _parse_date_iso(_get("fecha_entrega"))
                fe_salida = _parse_date_iso(_get("fecha_salida")) or fe_entrega
                unidad = _clean_code(_get("unidad")) or "C24"
                creado_por = _clean_code(_get("creado_por"))
                creado_el = _parse_date_iso(_get("creado_el"))
                cjs_x_pal = _safe_int(_get("cjs_x_pal"), 0)
                paletas = _safe_float(_get("paletas"), 0.0)
                if paletas <= 0 and cjs_x_pal > 0:
                    paletas = round(cajas / cjs_x_pal, 4)
                tipo_veh = str(_get("tipo_vehiculo") or "").strip() or "Gandola"
                tipo_viaje = str(_get("tipo_viaje") or "").strip() or "S/C"

                extracted.append(
                    {
                        "planta": planta,
                        "sku": sku,
                        "descripcion": desc,
                        "fecha_entrega": fe_entrega,
                        "pedido": pedido,
                        "cajas": cajas,
                        "unidad": unidad,
                        "centro": centro,
                        "fecha_salida": fe_salida,
                        "creado_por": creado_por,
                        "creado_el": creado_el,
                        "paletas": round(paletas, 4),
                        "cjs_x_pal": cjs_x_pal,
                        "tipo_vehiculo": tipo_veh,
                        "tipo_viaje": tipo_viaje,
                    }
                )
            if len(extracted) > len(best_rows):
                best_rows = extracted
        return best_rows

    if ext == "csv":
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(text))
        matrix = [list(r) for r in reader]
        rows_parsed = _process_matrix(matrix, filename)
    else:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        try:
            for name in wb.sheetnames:
                ws = wb[name]
                matrix = [list(r) for r in ws.iter_rows(values_only=True)]
                # También escanear títulos de hojas resumen por "SEMANA XX"
                for r in matrix[:12]:
                    for cell in r[:6]:
                        if cell and isinstance(cell, str) and "semana" in cell.lower():
                            w = _extract_week_from_text(cell)
                            if w and detected_week is None:
                                detected_week = w
                extracted = _process_matrix(matrix, name)
                if len(extracted) > len(rows_parsed):
                    rows_parsed = extracted
        finally:
            wb.close()

    if not rows_parsed:
        raise ValueError(
            "No se encontraron filas válidas de despachos. Verifica que el archivo tenga columnas: Planta, Sku, Pedido, Cajas, Centro y Fe.Salida."
        )

    fechas_salida = sorted({r["fecha_salida"] for r in rows_parsed if r["fecha_salida"]})
    fecha_inicio = fechas_salida[0] if fechas_salida else ""
    fecha_fin = fechas_salida[-1] if fechas_salida else ""

    # Inferir semana ISO si no vino explícita
    if semana_override is not None:
        numero_semana = int(semana_override)
    elif detected_week is not None:
        numero_semana = detected_week
    elif fecha_inicio:
        try:
            dt = datetime.strptime(fecha_inicio, "%Y-%m-%d")
            numero_semana = int(dt.isocalendar()[1])
        except ValueError:
            numero_semana = 1
    else:
        numero_semana = 1

    # Inferir ejercicio fiscal Polar (Septiembre -> Agosto/Septiembre del año siguiente)
    if ejercicio_override is not None:
        ejercicio = int(ejercicio_override)
    elif fecha_inicio:
        try:
            dt = datetime.strptime(fecha_inicio, "%Y-%m-%d")
            ejercicio = dt.year + 1 if dt.month >= 9 else dt.year
        except ValueError:
            ejercicio = 2027
    else:
        ejercicio = 2027

    return {
        "ejercicio": ejercicio,
        "numero_semana": numero_semana,
        "etiqueta": f"Semana {numero_semana}",
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
        "rows": rows_parsed,
    }


def parse_catalogo_centros_file(raw_bytes: bytes, filename: str = "centros.xlsx") -> List[Dict[str, str]]:
    """Importa un listado Código -> Nombre desde Excel o CSV (ej. Reporte de Abastecimiento)."""
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    found: Dict[str, str] = {}

    def _scan_rows(matrix: List[List[Any]]) -> None:
        for row in matrix:
            for i, val in enumerate(row):
                s = str(val or "").strip()
                # Detectar formato "V044 - CL San Cristóbal" o columnas adyacentes [V001, Agencia Los Ruices]
                m = re.match(r"^((?:V\d{3}|RCM\d+|RP\d{2}))\s*[-–:]\s*(.+)$", s, re.IGNORECASE)
                if m:
                    found[m.group(1).upper()] = m.group(2).strip()
                    continue
                if re.match(r"^(?:V\d{3}|RCM\d+|RP\d{2})$", s, re.IGNORECASE) and i + 1 < len(row):
                    nxt = str(row[i + 1] or "").strip()
                    if nxt and len(nxt) >= 3 and not re.match(r"^\d+(\.\d+)?$", nxt):
                        found[s.upper()] = nxt

    if ext == "csv":
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        _scan_rows([list(r) for r in csv.reader(io.StringIO(text))])
    else:
        wb = load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        try:
            for name in wb.sheetnames:
                _scan_rows([list(r) for r in wb[name].iter_rows(values_only=True)])
        finally:
            wb.close()

    return [{"codigo": k, "nombre": v} for k, v in sorted(found.items())]


def export_programa_excel(
    rows: List[Dict[str, Any]],
    centros_map: Dict[str, Dict[str, Any]],
    titulo: str = "PROGRAMA DE DISTRIBUCIÓN",
) -> bytes:
    """
    Exporta un libro Excel .xlsx con 4 hojas homologadas al formato oficial:
      1. Base (exactamente las mismas columnas + Suma Paletas y Cuenta Pedido)
      2. Resumen Viajes (Pedidos únicos por Centro x Fecha de Salida)
      3. Resumen SKU (Cajas por SKU x Fecha de Salida)
      4. Matriz Centro x SKU (Cajas por Centro x Descripción)
    """
    wb = Workbook()

    # Estilos Polar / Minalba
    navy_fill = PatternFill("solid", fgColor="002B49")
    cyan_fill = PatternFill("solid", fgColor="0077B6")
    soft_fill = PatternFill("solid", fgColor="EFF6FF")
    total_fill = PatternFill("solid", fgColor="E2E8F0")
    white_bold = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    reg_font = Font(name="Calibri", size=10, color="0F172A")
    title_font = Font(name="Calibri", size=13, bold=True, color="002B49")
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Pre-cálculo de Suma Paletas y Cuenta Pedido por pedido único
    suma_paletas_por_pedido: Dict[str, float] = defaultdict(float)
    for r in rows:
        suma_paletas_por_pedido[str(r["pedido"])] += float(r.get("paletas") or 0)

    # ── HOJA 1: Base ──────────────────────────────────────────────────────────
    ws_base = wb.active
    ws_base.title = "Base"
    headers = [
        "Clave",
        "Planta",
        "Sku",
        "Descripción",
        "Fe.entrega",
        "Pedido",
        "Cajas",
        "Unidad",
        "Centro",
        "Nombre Centro",
        "Fe.Salida",
        "Creado por",
        "Creado el",
        "Paletas",
        "Cjs x Pal",
        "Tipo de Vehículo",
        "Suma Paletas",
        "Cuenta Pedido",
        "Tipo de Viaje",
    ]
    ws_base.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws_base.cell(row=1, column=col_idx)
        c.fill = navy_fill
        c.font = white_bold
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    pedidos_vistos = set()
    for r in rows:
        ped = str(r["pedido"])
        cuenta = 0 if ped in pedidos_vistos else 1
        pedidos_vistos.add(ped)
        centro = str(r["centro"])
        c_info = centros_map.get(centro, {})
        c_nombre = c_info.get("nombre", centro)
        ws_base.append(
            [
                f"{centro}{r['sku']}",
                r.get("planta", "RP06"),
                r.get("sku", ""),
                r.get("descripcion", ""),
                _fmt_date_polar(r.get("fecha_entrega", "")),
                ped,
                int(r.get("cajas") or 0),
                r.get("unidad", ""),
                centro,
                c_nombre,
                _fmt_date_polar(r.get("fecha_salida", "")),
                r.get("creado_por", ""),
                _fmt_date_polar(r.get("creado_el", "")),
                round(float(r.get("paletas") or 0), 2),
                int(r.get("cjs_x_pal") or 0),
                r.get("tipo_vehiculo", "Gandola"),
                round(suma_paletas_por_pedido[ped], 2),
                cuenta,
                r.get("tipo_viaje", "S/C"),
            ]
        )

    ws_base.freeze_panes = "A2"
    ws_base.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(2, len(rows) + 1)}"

    # ── HOJA 2: Resumen Viajes (Centro x Fe.Salida) ───────────────────────────
    ws_viajes = wb.create_sheet("Resumen Viajes")
    ws_viajes["A1"] = titulo
    ws_viajes["A1"].font = title_font

    fechas = sorted({r.get("fecha_salida", "") for r in rows if r.get("fecha_salida")})
    centros = sorted({r.get("centro", "") for r in rows if r.get("centro")})
    # Conteo de pedidos únicos por (centro, fecha_salida)
    pedidos_cf: Dict[Tuple[str, str], set] = defaultdict(set)
    for r in rows:
        pedidos_cf[(r["centro"], r.get("fecha_salida", ""))].add(str(r["pedido"]))

    hdr_v = ["Planta", "Centro", "Nombre Centro"] + [_fmt_date_polar(f) for f in fechas] + ["Total general"]
    ws_viajes.append([])
    ws_viajes.append(hdr_v)
    for col_idx in range(1, len(hdr_v) + 1):
        c = ws_viajes.cell(row=3, column=col_idx)
        c.fill = navy_fill
        c.font = white_bold
        c.alignment = Alignment(horizontal="center")

    col_totals = [0] * len(fechas)
    grand_viajes = 0
    for centro in centros:
        c_nombre = centros_map.get(centro, {}).get("nombre", centro)
        vals = []
        row_tot = 0
        for i, f in enumerate(fechas):
            cnt = len(pedidos_cf.get((centro, f), set()))
            vals.append(cnt if cnt > 0 else "")
            col_totals[i] += cnt
            row_tot += cnt
        grand_viajes += row_tot
        ws_viajes.append(["RP06", centro, c_nombre] + vals + [row_tot])

    ws_viajes.append(["Total general", "", ""] + col_totals + [grand_viajes])
    tot_row = ws_viajes.max_row
    for col_idx in range(1, len(hdr_v) + 1):
        c = ws_viajes.cell(row=tot_row, column=col_idx)
        c.fill = total_fill
        c.font = bold_font

    # ── HOJA 3: Resumen SKU (Descripción x Fe.Salida) ─────────────────────────
    ws_sku = wb.create_sheet("Resumen SKU")
    ws_sku["A1"] = f"{titulo} · CAJAS POR SKU"
    ws_sku["A1"].font = title_font
    ws_sku.append([])

    skus_desc = sorted({r.get("descripcion", "") for r in rows if r.get("descripcion")})
    cajas_sf: Dict[Tuple[str, str], int] = defaultdict(int)
    for r in rows:
        cajas_sf[(r["descripcion"], r.get("fecha_salida", ""))] += int(r.get("cajas") or 0)

    hdr_s = ["Descripción"] + [_fmt_date_polar(f) for f in fechas] + ["Total general"]
    ws_sku.append(hdr_s)
    for col_idx in range(1, len(hdr_s) + 1):
        c = ws_sku.cell(row=3, column=col_idx)
        c.fill = cyan_fill
        c.font = white_bold
        c.alignment = Alignment(horizontal="center")

    s_col_totals = [0] * len(fechas)
    grand_cajas = 0
    for desc in skus_desc:
        vals = []
        row_tot = 0
        for i, f in enumerate(fechas):
            cj = cajas_sf.get((desc, f), 0)
            vals.append(cj if cj > 0 else "")
            s_col_totals[i] += cj
            row_tot += cj
        grand_cajas += row_tot
        ws_sku.append([desc] + vals + [row_tot])

    ws_sku.append(["Total general"] + s_col_totals + [grand_cajas])
    tot_r_s = ws_sku.max_row
    for col_idx in range(1, len(hdr_s) + 1):
        c = ws_sku.cell(row=tot_r_s, column=col_idx)
        c.fill = total_fill
        c.font = bold_font

    # ── HOJA 4: Matriz Centro x SKU ───────────────────────────────────────────
    ws_mat = wb.create_sheet("Matriz Centro x SKU")
    ws_mat["A1"] = f"{titulo} · MATRIZ CENTRO × SKU (CAJAS)"
    ws_mat["A1"].font = title_font
    ws_mat.append([])

    # Ordenar SKUs por volumen total descendente (igual que su tabla dinámica)
    sku_totals_global: Dict[str, int] = defaultdict(int)
    cajas_cs: Dict[Tuple[str, str], int] = defaultdict(int)
    for r in rows:
        cj = int(r.get("cajas") or 0)
        sku_totals_global[r["descripcion"]] += cj
        cajas_cs[(r["centro"], r["descripcion"])] += cj
    skus_ordered = sorted(sku_totals_global.keys(), key=lambda d: (-sku_totals_global[d], d))

    hdr_m = ["Centro", "Nombre Centro"] + skus_ordered + ["Total general"]
    ws_mat.append(hdr_m)
    for col_idx in range(1, len(hdr_m) + 1):
        c = ws_mat.cell(row=3, column=col_idx)
        c.fill = navy_fill
        c.font = white_bold
        c.alignment = Alignment(horizontal="center")

    for centro in centros:
        c_nombre = centros_map.get(centro, {}).get("nombre", centro)
        vals = []
        rtot = 0
        for desc in skus_ordered:
            cj = cajas_cs.get((centro, desc), 0)
            vals.append(cj if cj > 0 else "")
            rtot += cj
        ws_mat.append([centro, c_nombre] + vals + [rtot])

    ws_mat.append(["Total general", ""] + [sku_totals_global[d] for d in skus_ordered] + [grand_cajas])
    tot_r_m = ws_mat.max_row
    for col_idx in range(1, len(hdr_m) + 1):
        c = ws_mat.cell(row=tot_r_m, column=col_idx)
        c.fill = total_fill
        c.font = bold_font

    # Autoajustar anchos
    for ws in (ws_base, ws_viajes, ws_sku, ws_mat):
        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                val_len = len(str(cell.value or ""))
                if val_len > max_len:
                    max_len = val_len
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 11), 40)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
