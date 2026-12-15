"""Pruebas locales sin AWS real: DynamoDB y S3 con moto, Bedrock simulado, claims de Cognito simulados.
Ejecutar:  pip install moto boto3 openpyxl && python tests/test_local.py
"""
import base64
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
os.environ.update(AWS_DEFAULT_REGION="us-east-2", AWS_REGION="us-east-2", AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x",
                  TABLE_NAME="mandarina-test", BUCKET_NAME="mandarina-test-bucket", COMPANY_RUC="20100047218",
                  DAILY_EXTRACT_LIMIT="5", USER_POOL_CLIENT_ID="cliente123")

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

import app
import extractor
import rules

# RUC con dígito verificador válido (calculado con el algoritmo de SUNAT)
def ruc_ok(base10: str) -> str:
    pesos = [5, 4, 3, 2, 7, 6, 5, 4, 3, 2]
    dv = 11 - sum(int(d) * p for d, p in zip(base10, pesos)) % 11
    dv = 0 if dv == 10 else 1 if dv == 11 else dv
    return base10 + str(dv)

RUC_REST = ruc_ok("2060123456")
RUC_TAXI = ruc_ok("1045678912")
RUC_HOTEL = ruc_ok("2050987654")

FAKE = {"comprobantes": [
    {"tipo": "factura", "serie": "F001", "numero": "00012345", "fecha_emision": "2026-12-02", "ruc_emisor": RUC_REST,
     "razon_social_emisor": "La Mar Cebichería SAC", "ruc_cliente": "20100047218", "moneda": "PEN",
     "subtotal": 50.85, "igv": 9.15, "total": 60.00, "categoria": "alimentacion", "descripcion": "Almuerzo con cliente", "confianza": "alta"},
]}
OTHER = {"comprobantes": [
    {"tipo": "boleta", "serie": "B002", "numero": "777", "fecha_emision": "2026-12-03", "ruc_emisor": RUC_TAXI,
     "moneda": "PEN", "total": "1,250.50", "categoria": "servicios", "confianza": "media"},
    {"tipo": "factura", "serie": "F010", "numero": "55", "fecha_emision": "2026-12-04", "ruc_emisor": RUC_HOTEL,
     "ruc_cliente": "20999999999", "moneda": "USD", "subtotal": 100, "igv": 18, "total": 118, "categoria": "cloud", "confianza": "alta"},
]}


class FakeBedrock:
    def __init__(self, payload=None, reject_tool_choice=False):
        self.payload, self.reject, self.calls = payload or FAKE, reject_tool_choice, []

    def converse(self, **kw):
        self.calls.append(kw)
        if self.reject and "tool" in kw["toolConfig"].get("toolChoice", {}):
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "toolChoice tool not supported"}}, "Converse")
        return {"output": {"message": {"content": [{"toolUse": {"toolUseId": "1", "name": "registrar_comprobantes", "input": self.payload}}]}}}


ANA = {"sub": "11111111-aaaa", "email": "ana@empresa.com", "name": "Ana Torres"}
LUIS = {"sub": "22222222-bbbb", "email": "luis@empresa.com", "name": "Luis Rojas", "cognito:groups": "[aprobadores]"}
PEDRO = {"sub": "33333333-cccc", "email": "pedro@empresa.com", "name": "Pedro"}


def call(method, path, body=None, user=None, query=None):
    ev = {"rawPath": path, "requestContext": {"http": {"method": method}}, "body": json.dumps(body) if body is not None else None,
          "isBase64Encoded": False, "queryStringParameters": query}
    if user:
        ev["requestContext"]["authorizer"] = {"jwt": {"claims": user}}
    r = app.handler(ev, None)
    ct = r["headers"]["content-type"]
    if r.get("isBase64Encoded"):
        return r["statusCode"], base64.b64decode(r["body"]), r
    return r["statusCode"], (json.loads(r["body"]) if ct.startswith("application/json") else r["body"]), r


JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 100).decode()


@mock_aws
def run_all():
    ddb = boto3.client("dynamodb")
    ddb.create_table(
        TableName="mandarina-test", BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in ("pk", "owner", "estado", "updated_at")],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[
            {"IndexName": "por-owner", "KeySchema": [{"AttributeName": "owner", "KeyType": "HASH"}, {"AttributeName": "updated_at", "KeyType": "RANGE"}], "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "por-estado", "KeySchema": [{"AttributeName": "estado", "KeyType": "HASH"}, {"AttributeName": "updated_at", "KeyType": "RANGE"}], "Projection": {"ProjectionType": "ALL"}},
        ])
    boto3.client("s3").create_bucket(Bucket="mandarina-test-bucket")
    app._table = app._s3 = app._web = None

    # --- RUC
    assert extractor.ruc_valido("20100047218")  # RUC real conocido (BCP)
    assert extractor.ruc_valido(RUC_REST) and not extractor.ruc_valido(RUC_REST[:-1] + str((int(RUC_REST[-1]) + 1) % 10))
    assert not extractor.ruc_valido("12345678901")

    # --- Web pública con config y cabeceras de seguridad
    s, html, r = call("GET", "/")
    assert s == 200 and '"clientId": "cliente123"' in html and "/*__CONFIG__*/" not in html
    assert "frame-ancestors 'none'" in r["headers"]["content-security-policy"] and r["headers"]["x-frame-options"] == "DENY"
    assert "cognito-idp.us-east-2.amazonaws.com" in r["headers"]["content-security-policy"]
    assert call("GET", "/health")[0] == 200

    # --- Sin token: 401 (defensa en profundidad además del autorizador de API Gateway)
    assert call("GET", "/api/me")[0] == 401
    s, me, _ = call("GET", "/api/me", user=LUIS)
    assert me["aprobador"] is True and me["nombre"] == "Luis Rojas"
    assert call("GET", "/api/me", user=ANA)[1]["aprobador"] is False

    # --- Extracción: valida tipo real de archivo, guarda en S3 con prefijo del usuario
    fake = FakeBedrock()
    extractor._bedrock = fake
    assert call("POST", "/api/extract", {"file_base64": base64.b64encode(b"<html>").decode(), "mime": "image/jpeg"}, ANA)[0] == 400
    s, ex, _ = call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpeg", "filename": "boleta.jpg"}, ANA)
    assert s == 200, ex
    c1 = ex["comprobantes"][0]
    assert c1["ruc_emisor"] == RUC_REST and c1["total"] == 60.0 and c1["serie"] == "F001" and c1["numero"] == "00012345"
    assert ex["file_key"].startswith(f"u/{ANA['sub']}/")
    assert boto3.client("s3").head_object(Bucket="mandarina-test-bucket", Key=ex["file_key"])["ServerSideEncryption"] == "AES256"
    assert fake.calls[0]["toolConfig"]["toolChoice"] == {"tool": {"name": "registrar_comprobantes"}}

    # toolChoice no soportado -> reintenta
    extractor._bedrock = FakeBedrock(OTHER, reject_tool_choice=True)
    s, ex2, _ = call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpg"}, ANA)
    assert s == 200 and len(ex2["comprobantes"]) == 2 and ex2["comprobantes"][0]["total"] == 1250.5
    extractor._bedrock = fake

    # --- Guardar borrador y validar reglas
    cab = {"motivo": "Viaje a Arequipa", "area": "Ventas", "desde": "2026-12-01", "hasta": "2026-12-10", "tipo_cambio": 3.75}
    items = ex["comprobantes"] + ex2["comprobantes"] + [dict(ex["comprobantes"][0])]  # el último es duplicado
    s, rep, _ = call("POST", "/api/reports", {"cab": cab, "items": items}, ANA)
    assert s == 200, rep
    rid = rep["report_id"]
    st = [i["estado"] for i in rep["items"]]
    assert st[0] == "ok", rep["items"][0]
    assert st[1] == "aviso" and any("Boleta" in o for o in rep["items"][1]["observaciones"]) and any("tope" in o for o in rep["items"][1]["observaciones"])
    assert st[2] == "error" and any("a nombre de la empresa" in o for o in rep["items"][2]["observaciones"])
    assert st[3] == "error" and any("Duplicado" in o for o in rep["items"][3]["observaciones"])
    assert rep["resumen"]["total_pen"] == 1370.5 and rep["resumen"]["total_usd"] == 118
    assert rep["resumen"]["total_a_reembolsar_pen"] == round(1370.5 + 118 * 3.75, 2)
    assert rep["resumen"]["igv_credito_fiscal"] == 9.15  # solo facturas válidas
    assert rep["cab"]["colaborador"] == "Ana Torres"  # viene del token, no del navegador

    # No se puede enviar con errores
    s, e, _ = call("POST", "/api/reports", {"report_id": rid, "cab": cab, "items": items, "accion": "enviar"}, ANA)
    assert s == 400 and "Corrige" in e["error"]

    # Otro usuario no puede ver ni editar; un archivo ajeno no se puede adjuntar
    assert call("GET", f"/api/reports/{rid}", user=PEDRO)[0] == 403
    assert call("POST", "/api/reports", {"report_id": rid, "cab": cab, "items": []}, PEDRO)[0] == 403
    s, rp, _ = call("POST", "/api/reports", {"cab": cab, "items": [{**items[0], "file_key": ex["file_key"]}]}, PEDRO)
    assert rp["items"][0]["file_key"] is None
    assert call("GET", "/api/files", user=PEDRO, query={"key": ex["file_key"]})[0] == 403
    s, f, _ = call("GET", "/api/files", user=ANA, query={"key": ex["file_key"]})
    assert s == 200 and "X-Amz-Signature" in f["url"]
    assert call("GET", "/api/files", user=ANA, query={"key": "../../etc/passwd"})[0] == 400

    # Corrige y envía
    good = [items[0], items[1]]
    s, sent, _ = call("POST", "/api/reports", {"report_id": rid, "cab": cab, "items": good, "accion": "enviar"}, ANA)
    assert s == 200 and sent["estado"] == "enviada", sent
    assert call("POST", "/api/reports", {"report_id": rid, "cab": cab, "items": good}, ANA)[0] == 409  # ya no se edita

    # Mismo comprobante en otra rendición (de otra persona) -> bloqueado
    s, other, _ = call("POST", "/api/reports", {"cab": cab, "items": [items[0]]}, PEDRO)
    s, e, _ = call("POST", "/api/reports", {"report_id": other["report_id"], "cab": cab, "items": [items[0]], "accion": "enviar"}, PEDRO)
    assert s == 409 and "ya fueron rendidos" in e["error"], e

    # --- Aprobación
    s, lst, _ = call("GET", "/api/reports", user=LUIS)
    assert any(p["report_id"] == rid for p in lst["por_aprobar"])
    assert "por_aprobar" not in call("GET", "/api/reports", user=ANA)[1]
    assert call("POST", f"/api/reports/{rid}/decision", {"decision": "aprobada"}, ANA)[0] == 403        # no es aprobador
    assert call("POST", f"/api/reports/{rid}/decision", {"decision": "observada"}, LUIS)[0] == 400     # falta comentario
    s, obs, _ = call("POST", f"/api/reports/{rid}/decision", {"decision": "observada", "comentario": "Falta la factura del hotel"}, LUIS)
    assert s == 200 and obs["estado"] == "observada"
    # Ana corrige y reenvía (sus comprobantes registrados siguen siendo suyos)
    s, re2, _ = call("POST", "/api/reports", {"report_id": rid, "cab": cab, "items": good, "accion": "enviar"}, ANA)
    assert s == 200 and re2["estado"] == "enviada", re2
    s, ok, _ = call("POST", f"/api/reports/{rid}/decision", {"decision": "aprobada", "comentario": "Conforme"}, LUIS)
    assert s == 200 and ok["estado"] == "aprobada" and ok["decision"]["por"] == "luis@empresa.com"
    assert call("POST", f"/api/reports/{rid}/decision", {"decision": "aprobada"}, LUIS)[0] == 409       # ya no está pendiente

    # Segregación de funciones: un aprobador no aprueba lo suyo
    s, own, _ = call("POST", "/api/reports", {"cab": cab, "items": [ex2["comprobantes"][0] | {"numero": "999"}]}, LUIS)
    call("POST", "/api/reports", {"report_id": own["report_id"], "cab": cab, "items": [ex2["comprobantes"][0] | {"numero": "999"}], "accion": "enviar"}, LUIS)
    s, e, _ = call("POST", f"/api/reports/{own['report_id']}/decision", {"decision": "aprobada"}, LUIS)
    assert s == 403 and "propia" in e["error"], e

    # --- Excel
    s, data, r = call("GET", f"/api/reports/{rid}/xlsx", user=ANA)
    assert s == 200 and r["headers"]["content-type"].startswith("application/vnd.openxml")
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb.active
    vals = [[c for c in row] for row in ws.iter_rows(values_only=True)]
    flat = [str(v) for row in vals for v in row if v is not None]
    assert "Rendición de gastos" in flat and "Ana Torres" in flat and "Aprobada" in flat and "La Mar Cebichería SAC" in flat
    assert any(row and row[0] == "Total a reembolsar (S/)" and row[11] == 1310.5 for row in vals), vals
    assert call("GET", f"/api/reports/{rid}/xlsx", user=PEDRO)[0] == 403

    # --- Cuota diaria (5 en pruebas): ya se usaron 2
    for _ in range(3):
        assert call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpeg"}, ANA)[0] == 200
    s, e, _ = call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpeg"}, ANA)
    assert s == 429 and "límite" in e["error"]
    assert call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpeg"}, PEDRO)[0] == 200  # la cuota es por usuario

    # --- Errores de Bedrock -> 502 con pista; errores internos no filtran detalles
    class Denied:
        def converse(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not authorized to invoke model"}}, "Converse")
    extractor._bedrock = Denied()
    s, e, _ = call("POST", "/api/extract", {"file_base64": JPEG, "mime": "image/jpeg"}, PEDRO)
    assert s == 502 and "Playground" in e["error"]
    assert call("GET", "/nada")[0] == 404 and call("GET", "/api/nada", user=ANA)[0] == 404

    # --- Dashboard: agrega por categoría, proveedor y estado
    s, dash, _ = call("GET", "/api/dashboard", user=ANA)
    assert s == 200 and dash["rendiciones"] >= 1, dash
    assert dash["total"] > 0 and "por_categoria" in dash
    assert "cumplimiento_aprobacion" in dash and 0 <= dash["cumplimiento_aprobacion"] <= 100
    assert any(p["proveedor"] == "La Mar Cebichería SAC" for p in dash["por_proveedor"])
    # ámbito equipo solo para aprobador
    s, de, _ = call("GET", "/api/dashboard", user=LUIS, query={"ambito": "equipo"})
    assert s == 200 and de["rendiciones"] >= 1

    print("OK: todas las pruebas pasaron")


def test_all():
    run_all()


if __name__ == "__main__":
    run_all()
