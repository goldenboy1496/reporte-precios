# -*- coding: utf-8 -*-
"""
Centro de Control de Precios: vista nueva en /control (y /control.html) y su API (/api/v2/...).
Incluye soporte para Credisiman, cupones de descuento, edición de precios base,
generación de PPTX y compilación estática para GitHub Pages.
"""
import importlib
import json
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, render_template, request

import precios_db

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UMBRAL_REVISAR = 25.0   # brecha (en %) a partir de la cual se sospecha del emparejamiento
PAISES = ["gt", "sv", "hn"]

bp = Blueprint("control", __name__)


def _status():
    try:
        return json.loads((DATA_DIR / "status.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def _familia(mobile, categoria):
    if categoria != "Smartphones":
        return categoria or "Otros"
    m = mobile.replace("Galaxy-", "Galaxy ")
    if m.startswith("Galaxy Z"):
        return "Serie Z"
    if m.startswith("Galaxy S"):
        return "Serie S"
    return "Serie A"


def _dias_en_desfase(pais, tol, actuales):
    """Para cada precio hoy fuera de regla, dias desde que cruzo el limite (segun la serie guardada)."""
    series = {}
    for o in precios_db.observaciones_pais(pais):
        series.setdefault((o["retailer"], o["mobile"], o["memoria"]), []).append((o["fecha"], o["precio"]))
    out = {}
    ahora = datetime.now()
    lim = precios_db.limites(pais) or {}
    for k, (precio, base) in actuales.items():
        limite = base * (1 - tol / 100.0)
        if precio >= limite:
            continue
        pts = series.get(k) or []
        inicio = None
        for f, p in reversed(pts):
            if p < limite:
                inicio = f
            else:
                break
        if inicio:
            try:
                al_inicio = inicio == pts[0][0]
                # si ya estaba fuera de regla cuando empezo el registro, se cuenta desde el primer dato del pais
                if al_inicio and lim.get("siembra") and inicio <= lim["siembra"] and lim.get("primera"):
                    inicio = lim["primera"]
                out[k] = {"dias": (ahora - datetime.strptime(inicio, precios_db.FMT)).days, "desde_inicio_registro": al_inicio}
            except Exception:
                pass
    return out


def tablero(pais, tol=None):
    import matching
    importlib.reload(matching)
    rep = matching.build_report(DATA_DIR, tolerancia_pct=tol, pais=pais)
    tol = (rep.get("resumen") or {}).get("tolerancia_pct", 5.0)
    rks = list((rep.get("retailers") or {}).keys())
    st = _status()
    actuales = {}
    filas = []
    for f in rep.get("filas", []):
        base = f.get("mi_precio")
        celdas = {}
        for rk in rks:
            p = f.get(rk)
            if p is None:
                celdas[rk] = None
                continue
            gap = (p - base) / base * 100 if base else None
            celdas[rk] = {
                "p": p,
                "p_pub": f.get(rk + "_precio_publicado"),
                "gap": gap,
                "revisar": bool(gap is not None and abs(gap) >= UMBRAL_REVISAR),
                "color": f.get(rk + "_color"),
                "nombre": f.get(rk + "_nombre"),
                "url": f.get(rk + "_url"),
                "cupon": f.get(rk + "_cupon"),
                "credisiman": f.get(rk + "_precio_credisiman") or "",
            }
            if base and gap is not None and abs(gap) < UMBRAL_REVISAR:
                actuales[(rk, f["mobile"], str(f.get("memoria", "")))] = (p, base)
        filas.append({
            "m": f["mobile"],
            "g": str(f.get("memoria", "")),
            "cat": f.get("categoria"),
            "fam": _familia(f["mobile"], f.get("categoria")),
            "base": base,
            "base_custom": bool(f.get("mi_precio_personalizado")),
            "mi_precio_cupon": f.get("mi_precio_cupon"),
            "rrp": f.get("rrp"),
            "msrp": f.get("msrp"),
            "c": celdas,
        })
    try:
        dias = _dias_en_desfase(pais, tol, actuales)
    except Exception:
        dias = {}
    for fila in filas:
        for rk, cel in fila["c"].items():
            d = dias.get((rk, fila["m"], fila["g"]))
            if cel and d:
                cel["dias"] = d["dias"]
                cel["dias_min"] = d["desde_inicio_registro"]
    estado_tiendas = {}
    for rk in rks:
        cands = [st.get(rk), st.get(rk + "_gt")]
        cands = [c for c in cands if isinstance(c, dict)]
        mejor = max(cands, key=lambda c: c.get("ultima_actualizacion", 0)) if cands else {}
        estado_tiendas[rk] = {"estado": mejor.get("estado"), "ts": mejor.get("ultima_actualizacion")}
    return {
        "pais": pais,
        "pais_nombre": rep.get("pais_nombre"),
        "bandera": rep.get("bandera", ""),
        "moneda": rep.get("moneda"),
        "tolerancia": tol,
        "retailers": rep.get("retailers") or {},
        "filas": filas,
        "estado_tiendas": estado_tiendas,
        "sin_coincidencia": rep.get("sin_coincidencia") or {},
        "umbral_revisar": UMBRAL_REVISAR,
        "cupones": rep.get("cupones") or [],
        "generado": time.time(),
    }


def _series_compactas_pais(pais, dias=365):
    """
    Devuelve series por 'mobile|memoria' -> retailer -> [[fecha_str, precio], ...]
    conservando solo primer punto, cambios de precio y último punto para mantener
    el HTML estático liviano sin perder fidelidad en la gráfica escalonada.
    """
    raw = {}
    for o in precios_db.observaciones_pais(pais, dias=dias):
        key = f"{o['mobile']}|{o['memoria']}"
        raw.setdefault(key, {}).setdefault(o["retailer"], []).append((o["fecha"], o["precio"]))

    compact = {}
    for key, por_ret in raw.items():
        compact[key] = {}
        for rk, pts in por_ret.items():
            if not pts:
                continue
            out = [list(pts[0])]
            for i in range(1, len(pts)):
                if pts[i][1] != out[-1][1]:
                    out.append(list(pts[i]))
            if pts[-1][0] != out[-1][0]:
                out.append(list(pts[-1]))
            compact[key][rk] = out
    return compact


def compilar_paquete_estatico():
    """Construye el bundle completo autocontenido para publicar control.html en GitHub Pages."""
    import matching
    import planificador

    tableros = {}
    eventos_por_pais = {}
    series_por_pais = {}

    for p in PAISES:
        t = tablero(p)
        try:
            evs = precios_db.eventos(p, dias=365)
        except Exception:
            evs = []
        # Guardar eventos completos una sola vez en eventos_por_pais; en tablero dejar vacío para no duplicar
        t["eventos"] = []
        tableros[p] = t
        eventos_por_pais[p] = evs
        try:
            series_por_pais[p] = _series_compactas_pais(p, dias=365)
        except Exception:
            series_por_pais[p] = {}

    try:
        salud = precios_db.salud()
        salud["planificador"] = planificador.estado()
    except Exception:
        salud = {"tiendas": [], "meta": {}, "totales": {}, "planificador": {}}

    return {
        "tableros": tableros,
        "eventos": eventos_por_pais,
        "series": series_por_pais,
        "salud": salud,
        "cupones": matching.load_cupones(DATA_DIR),
        "generado": time.time(),
    }


@bp.route("/control")
@bp.route("/control.html")
def vista_control():
    return render_template("control.html")


@bp.route("/api/v2/tablero")
def api_tablero():
    pais = request.args.get("pais", "gt").lower()
    if pais not in PAISES:
        pais = "gt"
    t = request.args.get("tolerancia")
    try:
        tol = float(t) if t else None
    except ValueError:
        tol = None
    data = tablero(pais, tol)
    try:
        data["eventos"] = precios_db.eventos(pais, dias=35)
    except Exception as e:
        data["eventos"] = []
        data["error_db"] = str(e)
    return jsonify(data)


@bp.route("/api/v2/regional")
def api_regional():
    t = request.args.get("tolerancia")
    try:
        tol = float(t) if t else None
    except ValueError:
        tol = None
    return jsonify({"paises": [tablero(p, tol) for p in PAISES]})


@bp.route("/api/v2/serie")
def api_serie():
    pais = request.args.get("pais", "gt").lower()
    try:
        dias = max(1, min(int(request.args.get("dias", 90)), 730))
    except ValueError:
        dias = 90
    return jsonify({"puntos": precios_db.serie(pais, request.args.get("mobile", ""), request.args.get("memoria", ""), dias)})


@bp.route("/api/v2/eventos")
def api_eventos():
    try:
        dias = max(1, min(int(request.args.get("dias", 35)), 730))
    except ValueError:
        dias = 35
    pais = request.args.get("pais")
    return jsonify({"eventos": precios_db.eventos(pais if pais in PAISES else None, dias)})


@bp.route("/api/v2/salud")
def api_salud():
    import planificador
    s = precios_db.salud()
    s["planificador"] = planificador.estado()
    return jsonify(s)


@bp.route("/api/v2/actualizar", methods=["POST"])
def api_actualizar():
    import planificador
    ok = planificador.lanzar("manual desde Centro de Control")
    return jsonify({"ok": ok, "mensaje": "Corrida iniciada" if ok else "Ya hay una corrida en curso"}), (200 if ok else 409)
