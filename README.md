# Mandarina Rinde · rendición de gastos con IA en AWS

**Equipo Mandarina · Hackathon AWS.** Le tomas foto a tus facturas y boletas; Amazon Bedrock lee RUC, serie, fecha, montos e IGV; el sistema valida con reglas peruanas y arma la rendición en Excel; tu jefe la aprueba u observa desde el celular.

```
Navegador ──HTTPS──► API Gateway (HTTP API) ──► Lambda (Python 3.12, arm64) ──► Amazon Bedrock (Nova 2 Lite)
   │                  · autorizador JWT Cognito      │                         ──► DynamoDB (rendiciones, cuotas, registro antiduplicados)
   └─► Cognito (login)  · límite 10 req/s            └────────────────────────► S3 privado (fotos, cifrado, 90 días)
                        · logs de acceso                                       CloudWatch Logs (14 días) · AWS Budgets
```

| Archivo | Qué hace |
| --- | --- |
| `src/app.py` | API y web: rutas, permisos por usuario, aprobación, Excel, cuota diaria |
| `src/extractor.py` | Bedrock (Converse API + tool use) y dígito verificador del RUC |
| `src/rules.py` | Reglas de validación (fuente de verdad en el servidor) |
| `src/xlsx.py` | Excel sin librerías externas |
| `src/web/index.html` | La web completa (login, cámara, edición, aprobación) |
| `template.yaml` | Todo en AWS SAM: Cognito, API, Lambda, DynamoDB, S3, logs y presupuesto |
| `ARQUITECTURA_Y_EVALUACION.md` / `.pdf` | Arquitectura, interacción entre servicios AWS y sustento para la rúbrica de evaluación |
| `deploy.sh` / `usuario.sh` | Despliegue en cualquiera de las dos cuentas y alta de usuarios |
| `tests/test_local.py` | 40+ verificaciones sin AWS (moto + Bedrock simulado) |

## Desplegar (10 minutos por cuenta, desde AWS CloudShell)

1. Entra a la consola de la cuenta en **us-east-2**.
2. **Bedrock → Playground → Chat**, elige **Amazon Nova 2 Lite** y escribe "hola". Confirma que el modelo responde.
3. Abre **CloudShell**, *Actions → Upload file*, sube `mandarina-rinde.zip` y ejecuta:

   ```bash
   unzip mandarina-rinde.zip && cd mandarina
   ./deploy.sh demo tu-correo@equipo.com       # en la cuenta A
   # ./deploy.sh dev tu-correo@equipo.com      # en la cuenta B
   ```

   Opcional: `COMPANY_RUC=20XXXXXXXXX ./deploy.sh demo correo` para exigir que las facturas estén a nombre de la empresa. Debe ser el RUC válido de tu empresa; no se configura como RUC del emisor del comprobante.
   No hace falta `sam build`: no hay dependencias externas.
4. Crea usuarios (no hay registro abierto):

   ```bash
   ./usuario.sh demo ana@empresa.com "Ana Torres"
   ./usuario.sh demo luis@empresa.com "Luis Rojas" aprobador
   ```

5. Abre el **AppUrl** que imprime el script, en la laptop o el celular.
6. **Confirma el correo de AWS Budgets** que llega a tu bandeja (sin confirmar, no recibes alertas).

## Dos cuentas de US$100

| | Cuenta A · `demo` | Cuenta B · `dev` |
| --- | --- | --- |
| Uso | La versión que ve el jurado | Pruebas y cambios durante el día |
| Cuándo desplegar | Hora 1 y luego una sola vez, a mediodía | Cada vez que cambies algo |
| Presupuesto | US$15 con alertas al 50 %, 80 % y pronóstico al 100 % | Igual |
| Si algo falla en la demo | — | Es el respaldo: tiene su propio link |

**Costo estimado** con Nova 2 Lite: unos US$0.002 por comprobante leído (una foto ≈ 2 300 tokens de entrada y 400 de salida). Mil comprobantes salen en unos US$2. API Gateway, Lambda, DynamoDB, S3, Cognito y CloudWatch quedan en centavos o dentro de la capa gratuita. El riesgo real es un abuso, y para eso están la cuota diaria por usuario, el límite de API Gateway y el presupuesto.

**Créditos y modelos.** Nova es un modelo de Amazon y lo cubren los créditos. Los modelos Claude en Bedrock se facturan por AWS Marketplace, y hay reportes de que los créditos no siempre los cubren. Si cambias de modelo, revisa primero en *Billing → Credits* qué productos cubren tus créditos.

## Controles de seguridad

| Capa | Control |
| --- | --- |
| Identidad | Cognito sin registro abierto (solo el admin crea usuarios), contraseñas de 10+ caracteres con mayúscula, número y símbolo, MFA opcional con app autenticadora, tokens de 60 min y revocables |
| API | Autorizador JWT de API Gateway antes de invocar la Lambda; la Lambda vuelve a exigir identidad (defensa en profundidad); límite de 10 req/s con ráfaga de 20; logs de acceso con IP y usuario |
| Autorización | Cada usuario solo ve y edita lo suyo; el grupo `aprobadores` revisa; **nadie aprueba su propia rendición**; una rendición enviada o aprobada ya no se edita |
| IAM | Rol de Lambda con mínimo privilegio: 5 acciones de DynamoDB en una tabla, `PutObject` y `GetObject` solo en `u/*` del bucket, `InvokeModel` solo del modelo configurado |
| Datos | S3 privado (Block Public Access, solo HTTPS, cifrado AES-256, borrado a 90 días); fotos visibles solo con URL firmada de 10 minutos; DynamoDB cifrado con recuperación a un punto en el tiempo |
| Entrada | Se verifica el tipo real del archivo (bytes iniciales), máximo 4 MB, campos limpiados y con tope de longitud |
| Fraude | Registro global de comprobantes (RUC + serie + número): no se puede rendir dos veces el mismo, ni en otra rendición ni otra persona |
| Costos | Cuota diaria de lecturas con IA por usuario (60 por defecto), presupuesto con alertas por correo, logs con retención de 14 días |
| Navegador | CSP estricta, `X-Frame-Options: DENY`, `nosniff`, `no-referrer`, HSTS; token solo en `sessionStorage` |

## Reglas de validación (en `src/rules.py`)

| Regla | Resultado |
| --- | --- |
| RUC del emisor con dígito verificador inválido o ausente | Error |
| Factura sin RUC del cliente o a nombre de otra empresa (si configuras `COMPANY_RUC`) | Error |
| Fecha ausente o en el futuro | Error |
| Comprobante duplicado en la rendición | Error |
| Total ausente | Error |
| Boleta (no da crédito fiscal) | Aviso |
| Subtotal + IGV no suma el total, o IGV distinto de 18 % (avisa la tasa reducida de restaurantes y hoteles MYPE) | Aviso |
| Fecha fuera del periodo | Aviso |
| Supera el tope de la política por categoría | Aviso |
| Monto en dólares sin tipo de cambio, o lectura dudosa | Aviso |

Con errores no se puede enviar. Los topes se cambian en `TOPES_DEFAULT` o con la variable `POLICY_TOPES` (ej. `alimentacion=100,movilidad=40`).

## Probar sin AWS

```bash
pip install moto boto3 openpyxl
python tests/test_local.py
```

## Problemas comunes

| Síntoma | Solución |
| --- | --- |
| Error 502 que menciona el modelo | Prueba Nova 2 Lite en el Playground de Bedrock, en us-east-2 |
| "Correo o contraseña incorrectos" | Vuelve a correr `usuario.sh`, o en Cognito usa *Reset password* |
| 429 al leer comprobantes | Se llegó a la cuota diaria: `DAILY_LIMIT=200 ./deploy.sh demo correo` |
| Ver errores | CloudWatch Logs → `/aws/lambda/mandarina-demo-api` |

## Borrar todo al terminar

```bash
aws s3 rm "s3://$(aws cloudformation describe-stacks --stack-name mandarina-demo --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text)" --recursive
sam delete --stack-name mandarina-demo --region us-east-2
```

## Siguientes pasos

1. Validar cada comprobante contra SUNAT con la API de Consulta Integrada de Comprobantes de Pago.
2. Planilla de movilidad (gastos sin comprobante) con firma del colaborador.
3. Aviso por correo al aprobador con Amazon SES cuando llega una rendición.
4. Exportar al ERP (SAP o Concar) con un CSV en su formato.
