"""Mandarina Rinde · Rendición de gastos con IA. Una Lambda detrás de API Gateway (HTTP API).

Público:   GET /            -> la web
           GET /health      -> estado
Protegido por el autorizador JWT de Cognito (API Gateway valida el token antes de invocar):
           GET  /api/me
           POST /api/extract                  {file_base64, mime, filename}  -> comprobantes leídos (+ archivo en S3)
           GET  /api/reports                  -> mis rendiciones (+ pendientes si soy aprobador)
           POST /api/reports                  {report_id?, cab, items, accion: guardar|enviar}
           GET  /api/reports/{id}
           POST /api/reports/{id}/decision    {decision: aprobada|observada, comentario}
           GET  /api/reports/{id}/xlsx
           GET  /api/files?key=...            -> URL firmada (10 min) para ver el comprobante
"""
import base64
import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import extractor
import rules
from xlsx import build_xlsx

TABLE_NAME = os.environ.get("TABLE_NAME", "mandarina")
BUCKET = os.environ.get("BUCKET_NAME", "")
COMPANY_RUC = re.sub(r"\D", "", os.environ.get("COMPANY_RUC", ""))
APPROVER_GROUP = os.environ.get("APPROVER_GROUP", "aprobadores")
DAILY_LIMIT = int(os.environ.get("DAILY_EXTRACT_LIMIT", "60"))
CLIENT_ID = os.environ.get("USER_POOL_CLIENT_ID", "")
REGION = os.environ.get("AWS_REGION", "us-east-2")
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "-5"))))  # Lima, sin horario de verano
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_ITEMS = 100
ID = r"[a-f0-9]{32}"
WEB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")
MAGIC = {"application/pdf": [b"%PDF"], "image/jpeg": [b"\xff\xd8\xff"], "image/png": [b"\x89PNG"], "image/webp": [b"RIFF"]}
EXT = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
ESTADOS_EDITABLES = ("borrador", "observada")

SECURITY_HEADERS = {
    "content-security-policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               f"img-src 'self' data: blob: https://*.amazonaws.com; connect-src 'self' https://cognito-idp.{REGION}.amazonaws.com; "
                               "frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "strict-transport-security": "max-age=31536000",
}

_table = _s3 = _web = None


def table():
    global _table
    if _table is None:
        _table = boto3.resource("dynamodb").Table(TABLE_NAME)
    return _table


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3", region_name=REGION, config=Config(signature_version="s3v4"))
    return _s3


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def resp(status: int, payload, content_type: str = "application/json", headers: dict | None = None, b64: bool = False):
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    h = {"content-type": f"{content_type}; charset=utf-8" if not b64 else content_type, "cache-control": "no-store",
         "x-content-type-options": "nosniff"}
    h.update(headers or {})
    return {"statusCode": status, "headers": h, "body": body, "isBase64Encoded": b64}


def parse_body(event) -> dict:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise HttpError(400, "El cuerpo debe ser JSON válido.")
    if not isinstance(data, dict):
        raise HttpError(400, "El cuerpo debe ser un objeto JSON.")
    return data


def today() -> date:
    return datetime.now(TZ).date()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- identidad (claims que API Gateway ya validó) ----------

def current_user(event) -> dict:
    claims = (event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}) or {}).get("claims") or {}
    sub = claims.get("sub")
    if not sub:
        raise HttpError(401, "No autenticado.")
    groups = claims.get("cognito:groups") or ""
    if isinstance(groups, str):  # HTTP API entrega listas como "[a b]"
        groups = [g for g in re.split(r"[\s,\[\]]+", groups) if g]
    return {
        "sub": sub,
        "email": claims.get("email", ""),
        "nombre": claims.get("name") or claims.get("email", "").split("@")[0],
        "aprobador": APPROVER_GROUP in groups,
    }


def check_quota(user: dict):
    """Tope diario de lecturas con IA por usuario: protege los US$100 de la cuenta."""
    d = today().isoformat()
    try:
        table().update_item(
            Key={"pk": f"q#{user['sub']}#{d}"},
            UpdateExpression="ADD n :one SET expira = :ttl",
            ConditionExpression="attribute_not_exists(n) OR n < :lim",
            ExpressionAttributeValues={":one": 1, ":lim": DAILY_LIMIT, ":ttl": int(time.time()) + 3 * 86400},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise HttpError(429, f"Llegaste al límite de {DAILY_LIMIT} comprobantes leídos hoy. Vuelve mañana o pide más cupo.")
        raise


# ---------- handlers ----------

def handle_web():
    global _web
    if _web is None:
        with open(WEB_FILE, encoding="utf-8") as f:
            cfg = json.dumps({"region": REGION, "clientId": CLIENT_ID})
            _web = f.read().replace("/*__CONFIG__*/{}", cfg)
    return resp(200, _web, content_type="text/html", headers={**SECURITY_HEADERS, "cache-control": "no-cache"})


def handle_extract(user: dict, body: dict):
    b64 = body.get("file_base64") or ""
    if b64.startswith("data:") and "," in b64[:200]:
        b64 = b64.split(",", 1)[1]
    if not b64:
        raise HttpError(400, "Falta el archivo.")
    try:
        data = base64.b64decode(b64, validate=False)
    except Exception:
        raise HttpError(400, "Archivo inválido.")
    if len(data) > MAX_FILE_BYTES:
        raise HttpError(400, "El archivo pesa más de 4 MB.")
    mime = (body.get("mime") or "").lower().replace("image/jpg", "image/jpeg")
    if mime not in MAGIC or not any(data.startswith(m) for m in MAGIC[mime]):
        raise HttpError(400, "Solo se aceptan fotos JPG, PNG o WebP y PDF.")
    check_quota(user)
    key = f"u/{user['sub']}/{today():%Y-%m}/{uuid.uuid4().hex}.{EXT[mime]}"
    if BUCKET:
        s3().put_object(Bucket=BUCKET, Key=key, Body=data, ContentType=mime, ServerSideEncryption="AES256")
    t0 = time.time()
    try:
        raw = extractor.extract(extractor.build_content(data, mime, body.get("filename") or "comprobante"))
    except extractor.ExtractionError as e:
        raise HttpError(400, str(e))
    items = extractor.normalize(raw)
    for it in items:
        it["file_key"] = key
    return resp(200, {"comprobantes": items, "file_key": key, "segundos": round(time.time() - t0, 1)})


ITEM_FIELDS = ("tipo", "serie", "numero", "fecha", "ruc_emisor", "emisor", "ruc_cliente", "moneda",
               "subtotal", "igv", "total", "categoria", "descripcion", "confianza", "file_key")


def clean_item(it: dict, user: dict) -> dict | None:
    if not isinstance(it, dict):
        return None
    out = {}
    for k in ITEM_FIELDS:
        v = it.get(k)
        if k in ("subtotal", "igv", "total"):
            try:
                v = round(float(v), 2) if v not in (None, "") else None
            except (TypeError, ValueError):
                v = None
        elif v is not None:
            v = str(v).strip()[:200]
        out[k] = v
    for k in ("ruc_emisor", "ruc_cliente", "numero"):
        out[k] = re.sub(r"\D", "", out.get(k) or "")[:11] or None
    out["serie"] = re.sub(r"[^A-Za-z0-9]", "", out.get("serie") or "").upper()[:4] or None
    if out["tipo"] not in extractor.TIPOS:
        out["tipo"] = "otro"
    if out["categoria"] not in extractor.CATEGORIAS:
        out["categoria"] = "otros"
    if out["moneda"] not in extractor.MONEDAS:
        out["moneda"] = "PEN"
    if out.get("fecha"):
        try:
            out["fecha"] = date.fromisoformat(out["fecha"][:10]).isoformat()
        except ValueError:
            out["fecha"] = None
    # Solo se puede adjuntar un archivo propio
    if out.get("file_key") and not out["file_key"].startswith(f"u/{user['sub']}/"):
        out["file_key"] = None
    return out


def clean_cab(cab: dict, user: dict) -> dict:
    cab = cab if isinstance(cab, dict) else {}
    out = {k: str(cab.get(k) or "").strip()[:120] for k in ("area", "centro_costo", "motivo")}
    out["colaborador"] = user["nombre"]
    out["email"] = user["email"]
    for k in ("desde", "hasta"):
        try:
            out[k] = date.fromisoformat(str(cab.get(k))[:10]).isoformat()
        except ValueError:
            out[k] = None
    try:
        tc = float(cab.get("tipo_cambio"))
        out["tipo_cambio"] = tc if 0 < tc < 20 else None
    except (TypeError, ValueError):
        out["tipo_cambio"] = None
    return out


def load_report(report_id: str) -> dict:
    item = table().get_item(Key={"pk": f"r#{report_id}"}).get("Item")
    if not item:
        raise HttpError(404, "Rendición no encontrada.")
    return {
        "report_id": report_id, "owner": item["owner"], "estado": item.get("estado", "borrador"),
        "cab": json.loads(item.get("cab") or "{}"), "items": json.loads(item.get("items") or "[]"),
        "resumen": json.loads(item.get("resumen") or "{}"), "updated_at": item.get("updated_at"),
        "decision": json.loads(item.get("decision") or "null"),
    }


def can_view(user: dict, rep: dict) -> bool:
    return rep["owner"] == user["sub"] or user["aprobador"]


def public_report(rep: dict, user: dict) -> dict:
    r = {k: v for k, v in rep.items() if k != "owner"}
    r["es_mio"] = rep["owner"] == user["sub"]
    r["puedo_aprobar"] = user["aprobador"] and not r["es_mio"] and rep["estado"] == "enviada"
    return r


def register_comprobantes(report_id: str, owner: str, items: list):
    """Bloquea que un mismo comprobante se rinda dos veces (en cualquier rendición, de cualquier persona)."""
    keys = list(dict.fromkeys(k for k in (rules.comprobante_key(i) for i in items) if k))
    if not keys:
        return
    client = table().meta.client
    try:
        client.transact_write_items(TransactItems=[{
            "Put": {
                "TableName": TABLE_NAME,
                # El cliente del "resource" serializa tipos de Python (no usar {"S": ...} aquí)
                "Item": {"pk": f"c#{k}", "report_id": report_id, "dueno": owner},
                "ConditionExpression": "attribute_not_exists(pk) OR report_id = :rid",
                "ExpressionAttributeValues": {":rid": report_id},
            }} for k in keys])
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        reasons = e.response.get("CancellationReasons") or []
        dup = [keys[i] for i, r in enumerate(reasons) if r.get("Code") == "ConditionalCheckFailed"]
        if not dup:
            raise
        raise HttpError(409, "Estos comprobantes ya fueron rendidos en otra rendición: " + ", ".join(dup))


def handle_save(user: dict, body: dict):
    report_id = body.get("report_id")
    existing = None
    if report_id:
        if not re.fullmatch(ID, str(report_id)):
            raise HttpError(400, "report_id inválido.")
        existing = load_report(report_id)
        if existing["owner"] != user["sub"]:
            raise HttpError(403, "Solo el dueño puede editar esta rendición.")
        if existing["estado"] not in ESTADOS_EDITABLES:
            raise HttpError(409, f"La rendición está {existing['estado']} y ya no se puede editar.")
    else:
        report_id = uuid.uuid4().hex
    raw_items = body.get("items") or []
    if not isinstance(raw_items, list) or len(raw_items) > MAX_ITEMS:
        raise HttpError(400, f"Máximo {MAX_ITEMS} comprobantes por rendición.")
    items = [c for c in (clean_item(i, user) for i in raw_items) if c]
    cab = clean_cab(body.get("cab"), user)
    resumen = rules.validate(items, cab, today(), COMPANY_RUC)
    estado = existing["estado"] if existing else "borrador"
    if body.get("accion") == "enviar":
        if not items:
            raise HttpError(400, "Agrega al menos un comprobante.")
        if not cab.get("motivo"):
            raise HttpError(400, "Indica el motivo de la rendición.")
        if resumen["errores"]:
            raise HttpError(400, f"Corrige los {resumen['errores']} comprobantes con error antes de enviar.")
        register_comprobantes(report_id, user["sub"], items)
        estado = "enviada"
    ts = now_iso()
    table().put_item(Item={
        "pk": f"r#{report_id}", "owner": user["sub"], "estado": estado, "updated_at": ts,
        "created_at": ts if not existing else (existing.get("created_at") or ts),
        "motivo": cab.get("motivo") or "", "colaborador": cab["colaborador"],
        "total": str(resumen["total_a_reembolsar_pen"]),
        "cab": json.dumps(cab, ensure_ascii=False), "items": json.dumps(items, ensure_ascii=False),
        "resumen": json.dumps(resumen), "decision": json.dumps(existing.get("decision") if existing else None),
    })
    rep = {"report_id": report_id, "owner": user["sub"], "estado": estado, "cab": cab, "items": items,
           "resumen": resumen, "updated_at": ts, "decision": existing.get("decision") if existing else None}
    return resp(200, public_report(rep, user))


def summary_rows(query_kwargs: dict) -> list:
    out = table().query(**query_kwargs, ScanIndexForward=False, Limit=50).get("Items", [])
    return [{"report_id": i["pk"][2:], "estado": i.get("estado"), "motivo": i.get("motivo"),
             "colaborador": i.get("colaborador"), "total": float(i.get("total") or 0), "updated_at": i.get("updated_at")}
            for i in out]


def handle_list(user: dict):
    from boto3.dynamodb.conditions import Key
    data = {"mias": summary_rows({"IndexName": "por-owner", "KeyConditionExpression": Key("owner").eq(user["sub"])})}
    if user["aprobador"]:
        pend = summary_rows({"IndexName": "por-estado", "KeyConditionExpression": Key("estado").eq("enviada")})
        data["por_aprobar"] = [p for p in pend if p["report_id"] not in {m["report_id"] for m in data["mias"]}]
    return resp(200, data)


def handle_dashboard(user: dict, event):
    """Agrega el gasto por categoría, proveedor, mes y estado. Mío; si soy aprobador, de todo el equipo."""
    from boto3.dynamodb.conditions import Key
    ambito_equipo = ((event.get("queryStringParameters") or {}).get("ambito") == "equipo")
    if user["aprobador"] and ambito_equipo:
        items = []
        for estado in ("enviada", "aprobada", "observada"):
            items += table().query(IndexName="por-estado", KeyConditionExpression=Key("estado").eq(estado),
                                   ScanIndexForward=False, Limit=200).get("Items", [])
    else:
        items = table().query(IndexName="por-owner", KeyConditionExpression=Key("owner").eq(user["sub"]),
                              ScanIndexForward=False, Limit=200).get("Items", [])
    por_categoria, por_proveedor, por_mes, por_estado = {}, {}, {}, {}
    estados_n = {}
    total = aprobado = pendiente = igv = 0.0
    n_rend = 0
    tc = 3.75
    for it in items:
        n_rend += 1
        estado = it.get("estado", "borrador")
        estados_n[estado] = estados_n.get(estado, 0) + 1
        res = json.loads(it.get("resumen") or "{}")
        cab = json.loads(it.get("cab") or "{}")
        tc = cab.get("tipo_cambio") or tc
        monto = res.get("total_a_reembolsar_pen", 0) or 0
        total += monto
        igv += res.get("igv_credito_fiscal", 0) or 0
        por_estado[estado] = round(por_estado.get(estado, 0) + monto, 2)
        if estado == "aprobada":
            aprobado += monto
        elif estado in ("enviada", "observada"):
            pendiente += monto
        for cat, v in (res.get("por_categoria") or {}).items():
            por_categoria[cat] = round(por_categoria.get(cat, 0) + v, 2)
        for item in json.loads(it.get("items") or "[]"):
            prov = (item.get("emisor") or "Sin nombre").strip()[:40]
            mon = item.get("total") or 0
            pen = mon * (tc if item.get("moneda") == "USD" and isinstance(tc, (int, float)) else 1)
            por_proveedor[prov] = round(por_proveedor.get(prov, 0) + pen, 2)
            if item.get("fecha"):
                mes = item["fecha"][:7]
                por_mes[mes] = round(por_mes.get(mes, 0) + pen, 2)
    top_prov = sorted(por_proveedor.items(), key=lambda kv: -kv[1])[:8]
    # % de cumplimiento de aprobación: de las rendiciones que fueron enviadas a revisión,
    # qué proporción quedó aprobada (enviada/observada siguen pendientes de cerrar).
    n_sometidas = estados_n.get("enviada", 0) + estados_n.get("aprobada", 0) + estados_n.get("observada", 0)
    n_aprobadas = estados_n.get("aprobada", 0)
    cumplimiento = round(n_aprobadas / n_sometidas * 100, 1) if n_sometidas else 0.0
    return resp(200, {
        "total": round(total, 2), "aprobado": round(aprobado, 2), "pendiente": round(pendiente, 2),
        "igv_credito": round(igv, 2), "rendiciones": n_rend,
        "cumplimiento_aprobacion": cumplimiento, "n_aprobadas": n_aprobadas, "n_sometidas": n_sometidas,
        "por_categoria": por_categoria, "por_estado": por_estado,
        "por_proveedor": [{"proveedor": p, "monto": m} for p, m in top_prov],
        "por_mes": [{"mes": k, "monto": v} for k, v in sorted(por_mes.items())],
    })


def handle_get(user: dict, report_id: str):
    rep = load_report(report_id)
    if not can_view(user, rep):
        raise HttpError(403, "No tienes acceso a esta rendición.")
    return resp(200, public_report(rep, user))


def handle_decision(user: dict, report_id: str, body: dict):
    if not user["aprobador"]:
        raise HttpError(403, "Solo los aprobadores pueden aprobar u observar.")
    rep = load_report(report_id)
    if rep["owner"] == user["sub"]:
        raise HttpError(403, "No puedes aprobar tu propia rendición (segregación de funciones).")
    decision = body.get("decision")
    comentario = str(body.get("comentario") or "").strip()[:500]
    if decision not in ("aprobada", "observada"):
        raise HttpError(400, "La decisión debe ser 'aprobada' u 'observada'.")
    if decision == "observada" and not comentario:
        raise HttpError(400, "Explica qué debe corregir.")
    dec = {"decision": decision, "comentario": comentario, "por": user["email"], "fecha": now_iso()}
    try:
        table().update_item(
            Key={"pk": f"r#{report_id}"},
            UpdateExpression="SET estado = :d, decision = :dec, updated_at = :ts",
            ConditionExpression="estado = :enviada",
            ExpressionAttributeValues={":d": decision, ":dec": json.dumps(dec, ensure_ascii=False), ":ts": now_iso(), ":enviada": "enviada"},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise HttpError(409, "La rendición ya no está pendiente de aprobación.")
        raise
    rep.update(estado=decision, decision=dec)
    return resp(200, public_report(rep, user))


TIPO_TXT = {"factura": "Factura", "boleta": "Boleta", "recibo_honorarios": "Recibo por honorarios", "ticket": "Ticket",
            "nota_credito": "Nota de crédito", "otro": "Otro"}


def handle_xlsx(user: dict, report_id: str):
    rep = load_report(report_id)
    if not can_view(user, rep):
        raise HttpError(403, "No tienes acceso a esta rendición.")
    cab, res, dec = rep["cab"], rep["resumen"], rep.get("decision") or {}
    head = [("N.°", 5), ("Fecha", 5), ("Tipo", 5), ("Serie-Número", 5), ("RUC emisor", 5), ("Razón social", 5),
            ("Categoría", 5), ("Descripción", 5), ("Moneda", 5), ("Subtotal", 5), ("IGV", 5), ("Total", 5), ("Observaciones", 5)]
    rows = [
        [("Rendición de gastos", 4)],
        [("Colaborador", 1), cab.get("colaborador"), "", ("Correo", 1), cab.get("email")],
        [("Área", 1), cab.get("area"), "", ("Centro de costo", 1), cab.get("centro_costo")],
        [("Motivo", 1), cab.get("motivo"), "", ("Periodo", 1), f"{cab.get('desde') or ''} al {cab.get('hasta') or ''}"],
        [("Estado", 1), rep["estado"].capitalize(), "", ("Revisado por", 1), dec.get("por", "")],
        [],
        head,
    ]
    for n, it in enumerate(rep["items"], start=1):
        sn = f"{it.get('serie') or ''}-{it.get('numero') or ''}".strip("-")
        obs = "; ".join(it.get("observaciones") or [])
        rows.append([n, it.get("fecha"), TIPO_TXT.get(it.get("tipo"), it.get("tipo")), sn, it.get("ruc_emisor"), it.get("emisor"),
                     rules.CATEGORIA_TXT.get(it.get("categoria"), it.get("categoria")), it.get("descripcion"), it.get("moneda"),
                     (it.get("subtotal"), 2), (it.get("igv"), 2), (it.get("total"), 2),
                     (obs, 6) if it.get("estado") == "error" else obs])
    rows += [[], [("Total en soles", 1), "", "", "", "", "", "", "", "", "", "", (res.get("total_pen"), 3)]]
    if res.get("total_usd"):
        rows.append([("Total en dólares", 1), "", "", "", "", "", "", "", "", "", "", (res.get("total_usd"), 3)])
    rows += [[("Total a reembolsar (S/)", 1), "", "", "", "", "", "", "", "", "", "", (res.get("total_a_reembolsar_pen"), 3)],
             [("IGV con crédito fiscal (facturas)", 1), "", "", "", "", "", "", "", "", "", (res.get("igv_credito_fiscal"), 3)],
             [], [("Por categoría", 1)]]
    for cat, v in sorted((res.get("por_categoria") or {}).items(), key=lambda kv: -kv[1]):
        rows.append([rules.CATEGORIA_TXT.get(cat, cat), "", "", "", "", "", "", "", "", "", "", (v, 2)])
    if dec.get("comentario"):
        rows += [[], [("Comentario del aprobador", 1), dec["comentario"]]]
    data = build_xlsx(rows, widths=[22, 11, 14, 15, 13, 28, 16, 28, 8, 11, 10, 11, 48])
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", f"rendicion_{cab.get('colaborador', '')}_{report_id[:6]}")
    return resp(200, base64.b64encode(data).decode(), b64=True,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"content-disposition": f'attachment; filename="{name}.xlsx"'})


def handle_file(user: dict, event):
    key = ((event.get("queryStringParameters") or {}).get("key") or "")
    if not re.fullmatch(r"u/[A-Za-z0-9-]+/\d{4}-\d{2}/[a-f0-9]{32}\.(jpg|png|webp|pdf)", key):
        raise HttpError(400, "Archivo inválido.")
    if not (key.startswith(f"u/{user['sub']}/") or user["aprobador"]):
        raise HttpError(403, "No tienes acceso a este archivo.")
    url = s3().generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=600)
    return resp(200, {"url": url})


# ---------- router ----------

def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET").upper()
    path = (event.get("rawPath") or "/").rstrip("/") or "/"
    try:
        if method == "GET" and path in ("/", "/index.html"):
            return handle_web()
        if method == "GET" and path == "/health":
            return resp(200, {"ok": True, "servicio": "gastos-tech", "modelo": extractor.MODEL_ID})
        if not path.startswith("/api/"):
            raise HttpError(404, "Ruta no encontrada.")
        user = current_user(event)
        if method == "GET" and path == "/api/me":
            return resp(200, {"email": user["email"], "nombre": user["nombre"], "aprobador": user["aprobador"],
                              "ruc_empresa": COMPANY_RUC, "topes": rules.topes(), "limite_diario": DAILY_LIMIT})
        if method == "POST" and path == "/api/extract":
            return handle_extract(user, parse_body(event))
        if method == "GET" and path == "/api/dashboard":
            return handle_dashboard(user, event)
        if method == "GET" and path == "/api/reports":
            return handle_list(user)
        if method == "POST" and path == "/api/reports":
            return handle_save(user, parse_body(event))
        if method == "GET" and path == "/api/files":
            return handle_file(user, event)
        m = re.fullmatch(rf"/api/reports/({ID})(/decision|/xlsx)?", path)
        if m:
            rid, sub = m.group(1), m.group(2)
            if method == "GET" and not sub:
                return handle_get(user, rid)
            if method == "POST" and sub == "/decision":
                return handle_decision(user, rid, parse_body(event))
            if method == "GET" and sub == "/xlsx":
                return handle_xlsx(user, rid)
        raise HttpError(404, f"Ruta no encontrada: {method} {path}")
    except HttpError as e:
        return resp(e.status, {"error": str(e)})
    except ClientError as e:
        err = e.response.get("Error", {})
        print("AWS ERROR", json.dumps(err))
        hint = ""
        if "model" in str(err.get("Message", "")).lower() or err.get("Code") == "AccessDeniedException":
            hint = " Revisa que el modelo responda en el Playground de Bedrock (misma región) y que MODEL_ID sea correcto."
        return resp(502, {"error": f"{err.get('Code')}: {err.get('Message')}.{hint}"})
    except Exception as e:  # visible en CloudWatch Logs; al usuario solo el tipo de error
        print("ERROR", repr(e))
        return resp(500, {"error": f"Error interno ({type(e).__name__}). Revisa CloudWatch Logs."})
