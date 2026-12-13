"""Lectura de comprobantes de pago peruanos (facturas, boletas, recibos, tickets) con Amazon Bedrock.

Converse API + tool use = JSON estructurado. Las validaciones (RUC, IGV, duplicados, política)
se hacen con código, no con el modelo.
"""
import json
import os
import re
from datetime import date

import boto3
from botocore.exceptions import ClientError

MODEL_ID = os.environ.get("MODEL_ID", "us.amazon.nova-2-lite-v1:0")
_bedrock = None


def bedrock():
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime")
    return _bedrock


TIPOS = ["factura", "boleta", "recibo_honorarios", "ticket", "nota_credito", "otro"]
CATEGORIAS = ["consultoria", "licencias", "cloud", "hardware", "capacitacion", "servicios", "alimentacion", "movilidad", "otros"]
MONEDAS = ["PEN", "USD"]
TOOL_NAME = "registrar_comprobantes"

DOC_FORMATS = {"application/pdf": "pdf"}
IMAGE_FORMATS = {"image/png": "png", "image/jpeg": "jpeg", "image/jpg": "jpeg", "image/webp": "webp"}

SCHEMA = {
    "type": "object",
    "properties": {
        "comprobantes": {
            "type": "array",
            "description": "Un elemento por cada comprobante visible (una foto puede tener varios)",
            "items": {
                "type": "object",
                "properties": {
                    "tipo": {"type": "string", "enum": TIPOS},
                    "serie": {"type": "string", "description": "Serie, ej. F001, B002, E001, FA01 o 0001"},
                    "numero": {"type": "string", "description": "Número correlativo sin la serie, ej. 00012345"},
                    "fecha_emision": {"type": "string", "description": "YYYY-MM-DD. En Perú la fecha impresa es día/mes/año"},
                    "ruc_emisor": {"type": "string", "description": "RUC de 11 dígitos del que emite (el negocio)"},
                    "razon_social_emisor": {"type": "string"},
                    "ruc_cliente": {"type": "string", "description": "RUC del cliente/adquiriente si aparece (en facturas)"},
                    "moneda": {"type": "string", "enum": MONEDAS},
                    "subtotal": {"type": "number", "description": "Op. gravada / valor de venta / base imponible"},
                    "igv": {"type": "number", "description": "Monto de I.G.V."},
                    "total": {"type": "number", "description": "Importe total a pagar"},
                    "categoria": {"type": "string", "enum": CATEGORIAS},
                    "descripcion": {"type": "string", "description": "Qué se compró, en pocas palabras"},
                    "confianza": {"type": "string", "enum": ["alta", "media", "baja"], "description": "Qué tan legible y completo está"},
                },
                "required": ["tipo", "total", "moneda", "categoria", "confianza"],
            },
        }
    },
    "required": ["comprobantes"],
}

SYSTEM = """Eres un asistente contable peruano. Lees fotos o PDF de comprobantes de pago (facturas, boletas de venta, recibos por honorarios, tickets, notas de crédito) y extraes sus datos con exactitud.

Reglas:
- Copia los números tal cual: RUC (11 dígitos), serie y número, montos con 2 decimales. No redondees ni inventes.
- La fecha impresa en Perú es día/mes/año: 05/03/2026 es 5 de marzo de 2026 → 2026-03-05.
- 'OP. GRAVADA', 'VALOR DE VENTA' o 'SUBTOTAL' van en subtotal; 'I.G.V.' en igv; 'IMPORTE TOTAL' o 'TOTAL A PAGAR' en total.
- Si la boleta no separa el IGV, deja subtotal e igv vacíos.
- ruc_emisor es el del negocio que vende; ruc_cliente es el 'RUC' del cliente que figura en una factura.
- Moneda: 'S/' o 'soles' = PEN; 'US$' o 'dólares' = USD.
- Categoría según lo comprado (gastos de un equipo de tecnología): servicios de consultoría o desarrollo de terceros = consultoria; licencias de software, SaaS o suscripciones (GitHub, Figma, Jira, Microsoft 365, antivirus) = licencias; nube, hosting o dominios (AWS, Azure, Google Cloud, Vercel) = cloud; equipos, laptops, monitores, periféricos o repuestos = hardware; cursos, certificaciones, exámenes o conferencias = capacitacion; internet, telefonía o coworking = servicios; comida de reuniones de trabajo = alimentacion; taxi o movilidad a un cliente = movilidad.
- Si un dato no se lee bien, déjalo vacío y pon confianza 'baja'. Nunca adivines un RUC.
- Si la imagen no es un comprobante, devuelve una lista vacía.
Registra el resultado llamando a la herramienta registrar_comprobantes."""


class ExtractionError(Exception):
    pass


def safe_doc_name(filename: str) -> str:
    """Bedrock solo acepta letras, números, espacios simples, guiones, paréntesis y corchetes."""
    base = re.sub(r"\.[A-Za-z0-9]+$", "", filename or "comprobante")
    base = re.sub(r"[^A-Za-z0-9\-\(\)\[\] ]", " ", base)
    base = re.sub(r"\s+", " ", base).strip()
    return (base or "comprobante")[:60]


def build_content(data: bytes, mime: str, filename: str) -> list:
    mime = (mime or "").lower()
    if mime in DOC_FORMATS:
        return [{"document": {"format": DOC_FORMATS[mime], "name": safe_doc_name(filename), "source": {"bytes": data}}}]
    if mime in IMAGE_FORMATS:
        return [{"image": {"format": IMAGE_FORMATS[mime], "source": {"bytes": data}}}]
    raise ExtractionError("Formato no soportado. Sube una foto (JPG o PNG) o un PDF.")


def extract(content: list) -> dict:
    tools = [{"toolSpec": {"name": TOOL_NAME, "description": "Guarda los comprobantes leídos", "inputSchema": {"json": SCHEMA}}}]
    kwargs = dict(
        modelId=MODEL_ID,
        system=[{"text": SYSTEM}],
        messages=[{"role": "user", "content": content + [{"text": "Extrae los datos de todos los comprobantes."}]}],
        inferenceConfig={"maxTokens": 3000, "temperature": 0},
    )
    resp = None
    # Forzar la herramienta da JSON limpio; si el modelo no soporta esa opción, reintenta con "any" y luego "auto".
    for choice in ({"tool": {"name": TOOL_NAME}}, {"any": {}}, None):
        tool_config = {"tools": tools}
        if choice:
            tool_config["toolChoice"] = choice
        try:
            resp = bedrock().converse(toolConfig=tool_config, **kwargs)
            break
        except ClientError as e:
            err = e.response.get("Error", {})
            if err.get("Code") == "ValidationException" and "tool" in str(err.get("Message", "")).lower() and choice is not None:
                continue
            raise
    for part in resp.get("output", {}).get("message", {}).get("content", []):
        if "toolUse" in part:
            out = part["toolUse"].get("input")
            if isinstance(out, str):
                out = json.loads(out)
            return out
    raise ExtractionError("No se pudo leer el comprobante. Toma la foto de frente, con buena luz, e inténtalo de nuevo.")


def _money(v):
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    if isinstance(v, str):
        s = v.replace("S/", "").replace("US$", "").replace("$", "").replace(" ", "")
        if s.count(",") and s.count("."):
            s = s.replace(",", "")          # 1,234.50
        elif s.count(","):
            s = s.replace(",", ".")         # 1234,50
        try:
            return round(float(s), 2)
        except ValueError:
            return None
    return None


def _digits(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def normalize(raw: dict) -> list:
    items = []
    for c in (raw.get("comprobantes") or []):
        if not isinstance(c, dict):
            continue
        fecha = None
        if c.get("fecha_emision"):
            try:
                fecha = date.fromisoformat(str(c["fecha_emision"])[:10]).isoformat()
            except ValueError:
                fecha = None
        serie = re.sub(r"[^A-Za-z0-9]", "", str(c.get("serie") or "")).upper()[:4]
        numero = _digits(c.get("numero"))[:10]
        items.append({
            "tipo": c.get("tipo") if c.get("tipo") in TIPOS else "otro",
            "serie": serie,
            "numero": numero,
            "fecha": fecha,
            "ruc_emisor": _digits(c.get("ruc_emisor"))[:11],
            "emisor": str(c.get("razon_social_emisor") or "").strip()[:120],
            "ruc_cliente": _digits(c.get("ruc_cliente"))[:11],
            "moneda": c.get("moneda") if c.get("moneda") in MONEDAS else "PEN",
            "subtotal": _money(c.get("subtotal")),
            "igv": _money(c.get("igv")),
            "total": _money(c.get("total")),
            "categoria": c.get("categoria") if c.get("categoria") in CATEGORIAS else "otros",
            "descripcion": str(c.get("descripcion") or "").strip()[:200],
            "confianza": c.get("confianza") if c.get("confianza") in ("alta", "media", "baja") else "media",
        })
    return items


def ruc_valido(ruc: str) -> bool:
    """Dígito verificador del RUC (módulo 11, SUNAT). Misma lógica que la web."""
    ruc = _digits(ruc)
    if len(ruc) != 11 or ruc[:2] not in ("10", "15", "16", "17", "20"):
        return False
    pesos = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]
    s = sum(int(d) * p for d, p in zip(ruc[:10], pesos))
    dv = 11 - (s % 11)
    dv = 0 if dv == 10 else 1 if dv == 11 else dv
    return dv == int(ruc[10])
