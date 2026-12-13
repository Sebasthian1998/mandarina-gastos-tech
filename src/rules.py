"""Reglas de validación de la rendición (la fuente de verdad está en el servidor, no en el navegador)."""
import os
from datetime import date

from extractor import ruc_valido

IGV = 0.18
# Topes por comprobante en soles (política de ejemplo: cámbiala con la variable POLICY_TOPES o aquí).
TOPES_DEFAULT = {
    "consultoria": 8000, "licencias": 2000, "cloud": 3000, "hardware": 5000, "capacitacion": 2500,
    "servicios": 800, "alimentacion": 150, "movilidad": 80, "otros": 500,
}
CATEGORIA_TXT = {
    "consultoria": "consultoría", "licencias": "licencias y SaaS", "cloud": "nube y hosting",
    "hardware": "hardware", "capacitacion": "capacitación", "servicios": "servicios",
    "alimentacion": "alimentación", "movilidad": "movilidad", "otros": "otros",
}


def topes() -> dict:
    t = dict(TOPES_DEFAULT)
    raw = os.environ.get("POLICY_TOPES", "")
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                t[k.strip()] = float(v)
            except ValueError:
                pass
    return t


def to_pen(item: dict, tipo_cambio) -> float | None:
    total = item.get("total")
    if not isinstance(total, (int, float)):
        return None
    if item.get("moneda") == "USD":
        return round(total * tipo_cambio, 2) if isinstance(tipo_cambio, (int, float)) and tipo_cambio > 0 else None
    return float(total)


def comprobante_key(item: dict) -> str | None:
    if item.get("ruc_emisor") and item.get("serie") and item.get("numero"):
        return f"{item['ruc_emisor']}-{item['serie']}-{int(item['numero'])}"
    return None


def validate(items: list, cab: dict, today: date, company_ruc: str = "") -> dict:
    """Agrega a cada ítem 'estado' (ok | aviso | error) y 'observaciones'. Devuelve totales."""
    t = topes()
    desde, hasta = cab.get("desde"), cab.get("hasta")
    tc = cab.get("tipo_cambio")
    seen = {}
    tot_pen = tot_usd = igv_credito = 0.0
    por_categoria = {}
    for idx, it in enumerate(items):
        errores, avisos = [], []
        tipo = it.get("tipo")
        total = it.get("total")
        # 1. Monto
        if not isinstance(total, (int, float)) or total <= 0:
            errores.append("Falta el total")
        # 2. RUC del emisor
        if tipo != "otro":
            if not it.get("ruc_emisor"):
                errores.append("Falta el RUC del emisor")
            elif not ruc_valido(it["ruc_emisor"]):
                errores.append("RUC del emisor inválido (dígito verificador)")
        # 3. Factura a nombre de la empresa
        if tipo == "factura" and company_ruc:
            if not it.get("ruc_cliente"):
                errores.append("Factura sin RUC del cliente")
            elif it["ruc_cliente"] != company_ruc:
                errores.append(f"Factura no está a nombre de la empresa (RUC {company_ruc})")
        if tipo == "boleta":
            avisos.append("Boleta: no da crédito fiscal")
        # 4. Cuadre de montos
        sub, igv = it.get("subtotal"), it.get("igv")
        if all(isinstance(x, (int, float)) for x in (sub, igv, total)) and sub > 0:
            if abs(sub + igv - total) > 0.10:
                avisos.append("Subtotal + IGV no suma el total")
            tasa = igv / sub
            if 0.095 <= tasa <= 0.115:
                avisos.append("IGV con tasa reducida (restaurante/hotel MYPE)")
            elif igv > 0 and not (0.17 <= tasa <= 0.19):
                avisos.append(f"El IGV no es 18 % ({tasa:.1%})")
        # 5. Fecha
        f = it.get("fecha")
        try:
            fd = date.fromisoformat(f) if f else None
        except ValueError:
            fd = None
        if not fd:
            errores.append("Falta la fecha")
        elif fd > today:
            errores.append("Fecha en el futuro")
        elif (desde and f < desde) or (hasta and f > hasta):
            avisos.append("Fuera del periodo de la rendición")
        # 6. Duplicado dentro de la rendición
        key = comprobante_key(it)
        if key:
            if key in seen:
                errores.append(f"Duplicado del comprobante n.° {seen[key] + 1}")
            else:
                seen[key] = idx
        # 7. Política de topes
        pen = to_pen(it, tc)
        cat = it.get("categoria") or "otros"
        if pen is not None and pen > t.get(cat, float("inf")):
            avisos.append(f"Supera el tope de S/ {t[cat]:g} en {CATEGORIA_TXT.get(cat, cat)}")
        if it.get("moneda") == "USD" and pen is None:
            avisos.append("En dólares: indica el tipo de cambio")
        # 8. Lectura dudosa
        if it.get("confianza") == "baja":
            avisos.append("Lectura dudosa: revisa los datos")
        it["observaciones"] = errores + avisos
        it["estado"] = "error" if errores else ("aviso" if avisos else "ok")
        # Totales
        if isinstance(total, (int, float)) and total > 0:
            if it.get("moneda") == "USD":
                tot_usd += total
            else:
                tot_pen += total
            if pen is not None:
                por_categoria[cat] = round(por_categoria.get(cat, 0) + pen, 2)
            if tipo == "factura" and isinstance(igv, (int, float)) and not errores:
                igv_credito += igv if it.get("moneda") != "USD" else (igv * tc if isinstance(tc, (int, float)) else 0)
    usd_en_pen = round(tot_usd * tc, 2) if isinstance(tc, (int, float)) and tc > 0 else 0
    return {
        "total_pen": round(tot_pen, 2),
        "total_usd": round(tot_usd, 2),
        "total_a_reembolsar_pen": round(tot_pen + usd_en_pen, 2),
        "igv_credito_fiscal": round(igv_credito, 2),
        "por_categoria": por_categoria,
        "errores": sum(1 for i in items if i["estado"] == "error"),
        "avisos": sum(1 for i in items if i["estado"] == "aviso"),
    }
