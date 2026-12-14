# Mandarina Rinde

## Arquitectura, servicios de AWS y sustento de evaluación

**Equipo:** Mandarina · **Proyecto:** rendición de gastos asistida por IA  
**Base del documento:** implementación en este repositorio. La disponibilidad de una demo pública y de un video debe verificarse por separado.

## Resumen ejecutivo

Mandarina Rinde ayuda a los equipos a preparar y revisar rendiciones de gastos. La persona toma o sube una foto o PDF del comprobante; Amazon Bedrock propone los datos en un formato estructurado; la aplicación permite revisarlos y aplica reglas deterministas antes de guardar o enviar la rendición. Un aprobador puede aprobarla u observarla, y el colaborador puede descargar un Excel.

La aplicación usa una arquitectura serverless en AWS. Amazon API Gateway publica la web y la API; AWS Lambda contiene la lógica; Amazon Cognito administra la identidad; Amazon Bedrock extrae datos; Amazon S3 almacena los comprobantes; Amazon DynamoDB guarda rendiciones y controles; CloudWatch registra actividad técnica; AWS Budgets puede alertar sobre el gasto de la cuenta.

La IA ayuda a leer, pero no decide si una rendición cumple: las reglas de RUC, fechas, montos, duplicados y políticas se ejecutan en el servidor. La persona conserva la revisión final de los datos extraídos.

## 1. Problema e impacto tecnológico

### Necesidad

La preparación de una rendición suele requerir transcribir datos de muchas facturas y boletas, comprobar importes y adjuntar los documentos originales. El proceso manual consume tiempo y facilita errores de digitación, duplicados y devoluciones por datos incompletos.

### Respuesta de la propuesta

Mandarina Rinde reúne en un flujo digital:

1. La lectura asistida de comprobantes.
2. La revisión y corrección manual de los datos extraídos.
3. La validación uniforme de reglas antes del envío.
4. El almacenamiento del borrador y sus documentos.
5. La revisión por un aprobador distinto del colaborador.
6. La consulta de totales y la descarga de un Excel.

### Valor esperado

- **Colaboradores:** menos transcripción repetitiva y visibilidad del estado de cada rendición.
- **Aprobadores:** una cola de rendiciones pendientes, acceso a los comprobantes y decisiones registradas.
- **Organizaciones:** reglas centralizadas, control de duplicados y totales agrupados por proveedor, categoría, mes y estado.
- **Equipos de tecnología o educación:** una base demostrable para aprender integración de IA generativa, APIs, identidad, almacenamiento y automatización serverless.

La aplicación no consulta SUNAT ni sustituye una auditoría contable. Sus controles verifican consistencia y políticas configuradas; no certifican la autenticidad tributaria del documento.

## 2. Arquitectura general

```mermaid
flowchart LR
    U[Colaborador o aprobador<br/>Navegador web]
    C[Amazon Cognito<br/>User Pool y grupo aprobadores]
    G[Amazon API Gateway<br/>HTTP API y JWT]
    L[AWS Lambda<br/>Python 3.12 · API y web]
    B[Amazon Bedrock<br/>Nova 2 Lite · extracción]
    D[Amazon DynamoDB<br/>Rendiciones, cuotas e índice de duplicados]
    S[Amazon S3<br/>Comprobantes privados]
    W[Amazon CloudWatch Logs]
    BU[AWS Budgets<br/>Presupuesto y alertas opcionales]
    E[Correo de alertas]

    U <-->|Inicio de sesión y tokens| C
    U -->|HTTPS: web y solicitudes| G
    G -->|Rutas API autorizadas| L
    L -->|Converse API: PDF o imagen| B
    L <-->|Rendiciones, cuotas y consultas| D
    L <-->|Guardar y leer objetos| S
    L --> W
    G --> W
    BU -->|Si se configura un correo| E
```

La web estática se entrega desde la ruta pública `/` de la misma Lambda; no se usa un hosting separado. API Gateway deja públicas las rutas `/` y `/health`, y aplica el autorizador JWT de Cognito a las rutas `/api/{proxy+}`.

## 3. Servicios y herramientas utilizados

| Servicio o componente | Uso en la solución | Interacción principal |
|---|---|---|
| **Amazon API Gateway — HTTP API** | Punto de entrada HTTPS para la web y la API; valida JWT en rutas protegidas y limita el tráfico. | Sirve `/` y `/health`; envía `/api/*` a Lambda. Límite configurado: 10 solicitudes por segundo y ráfaga de 20. |
| **AWS Lambda** | Ejecuta el backend y entrega el HTML de la aplicación. Configurada con Python 3.12, arquitectura arm64, 512 MB y timeout de 29 segundos. | Coordina Cognito (claims ya validados por API Gateway), Bedrock, DynamoDB y S3. |
| **Amazon Cognito User Pools** | Inicio de sesión, tokens y grupos de usuarios. No hay registro público: el administrador crea las cuentas. | La web obtiene y renueva tokens; API Gateway los valida. El grupo `aprobadores` habilita las funciones de revisión. |
| **Amazon Bedrock — Nova 2 Lite** | Lee comprobantes con la Converse API y devuelve campos estructurados mediante tool use y un esquema JSON. | Lambda envía el PDF o imagen y recibe candidato(s) de comprobante. Los campos siguen siendo editables por la persona. |
| **Amazon DynamoDB** | Guarda rendiciones, estados, decisiones, contadores de uso y claves globales de comprobantes. | Lambda usa una tabla bajo demanda con índices por propietario y estado. Se habilitan TTL y recuperación a un punto en el tiempo. |
| **Amazon S3** | Guarda los archivos originales asociados a rendiciones. | Lambda escribe en el prefijo del usuario y entrega enlaces firmados de lectura con vigencia de 10 minutos. |
| **Amazon CloudWatch Logs** | Registra accesos de API y mensajes de error del backend. | Los grupos de logs definidos por la plantilla retienen datos 14 días. |
| **AWS Budgets** | Control opcional de gasto mensual de la cuenta. | Si se configura `AlertEmail`, envía avisos al 50 % y 80 % del gasto real y al 100 % del pronóstico. |
| **AWS SAM / AWS CloudFormation** | Infraestructura como código y despliegue repetible. | `template.yaml` define recursos, permisos, configuración y salida `AppUrl`; `deploy.sh` ejecuta el despliegue. |
| **Navegador (HTML/CSS/JavaScript)** | Interfaz de inicio de sesión, rendiciones, edición, aprobación y dashboard. | Se entrega desde Lambda; el token se conserva en `sessionStorage`. |

El proyecto no utiliza actualmente Amazon RDS, Aurora, EC2, SageMaker ni Amplify. No se debe presentar esos servicios como componentes desplegados.

## 4. Cómo interactúan los componentes

### 4.1 Inicio de sesión y permisos

1. La persona abre `AppUrl`, que apunta a API Gateway.
2. API Gateway envía la ruta `/` a Lambda; Lambda entrega el archivo web.
3. La web autentica al usuario en Cognito y guarda el token de sesión en el navegador.
4. Para `/api/*`, el navegador envía el token JWT. API Gateway lo valida antes de invocar Lambda.
5. El backend obtiene el identificador, correo y grupo de los claims. Cada lectura o cambio aplica controles de propietario y rol.

### 4.2 Lectura de un comprobante

1. El usuario carga un PDF o imagen admitidos (PDF, JPG/JPEG, PNG o WebP; máximo 4 MB).
2. Lambda comprueba el tipo a partir de la firma del archivo y aplica una cuota diaria por usuario.
3. Lambda guarda el archivo en S3 con cifrado del lado del servidor AES-256.
4. Lambda envía el documento a Amazon Bedrock y solicita los campos definidos por el esquema: tipo, serie, número, fecha, RUC, moneda, montos, categoría y descripción.
5. La aplicación normaliza la respuesta y presenta los campos para revisión o corrección.

### 4.3 Guardado, validación y aprobación

1. El navegador envía la cabecera de rendición y sus comprobantes a `/api/reports`.
2. Lambda normaliza la entrada y aplica las reglas de `src/rules.py`.
3. El borrador y su resumen se guardan en DynamoDB.
4. Al enviar, la aplicación impide continuar si hay errores y el backend intenta registrar las claves RUC-serie-número mediante una transacción para bloquear comprobantes ya rendidos.
5. Un aprobador consulta los pendientes y puede aprobarlos u observarlos con comentario. El backend impide que alguien apruebe su propia rendición y solo acepta la decisión mientras el estado siga enviado.
6. El colaborador puede consultar el resultado, descargar el Excel y abrir el comprobante mediante una URL firmada de S3.

### 4.4 Rutas principales

| Ruta | Función |
|---|---|
| `GET /` | Entrega la aplicación web. |
| `GET /health` | Devuelve el estado básico del servicio y el identificador del modelo. |
| `GET /api/me` | Devuelve el perfil, rol y configuración visible de la sesión. |
| `POST /api/extract` | Guarda y extrae datos de un comprobante. |
| `GET /api/reports` / `POST /api/reports` | Lista, crea, guarda o envía rendiciones. |
| `GET /api/reports/{id}` | Consulta una rendición con control de acceso. |
| `POST /api/reports/{id}/decision` | Aprueba u observa una rendición enviada. |
| `GET /api/reports/{id}/xlsx` | Genera y descarga el Excel. |
| `GET /api/files?key=...` | Devuelve una URL firmada para un archivo autorizado. |
| `GET /api/dashboard` | Agrega indicadores del usuario o, para aprobadores, del equipo. |

## 5. Validaciones y controles del negocio

La extracción de Bedrock no es la fuente de verdad para aceptar una rendición: la Lambda aplica reglas de forma determinista antes del envío.

- RUC del emisor presente y con dígito verificador válido para los tipos que lo requieren.
- En facturas, RUC del cliente obligatorio y coincidente con `COMPANY_RUC` cuando esa configuración está activada.
- Total positivo, fecha presente y no futura.
- Cuadre de subtotal, IGV y total; avisos para tasas distintas a la tasa estándar y casos previstos.
- Aviso para fechas fuera del período declarado.
- Control de duplicados dentro de la rendición y entre rendiciones enviadas.
- Topes por categoría y aviso si falta tipo de cambio para gastos en dólares.
- La boleta se marca como aviso porque no da crédito fiscal; no es por sí sola un error bloqueante.
- Campos editables y observaciones para que el usuario revise resultados de baja confianza.

Los errores bloquean el envío; los avisos requieren atención, pero no equivalen automáticamente a un error.

## 6. Seguridad, disponibilidad y control de costos

### Identidad y autorización

- Cognito limita la creación de usuarios al administrador; MFA con aplicación autenticadora está disponible como opción.
- API Gateway valida JWT y Lambda exige identidad nuevamente.
- Los datos de rendición se filtran por propietario; el grupo `aprobadores` obtiene vistas de revisión permitidas.
- La separación de funciones impide aprobar la propia rendición.
- La web aplica encabezados de seguridad y conserva los tokens en `sessionStorage`.

### Datos y permisos

- S3 bloquea el acceso público, exige transporte HTTPS y cifra los objetos con AES-256.
- El acceso a los archivos se realiza mediante URLs firmadas de 10 minutos; una regla de ciclo de vida elimina objetos a los 90 días.
- El rol de Lambda limita las operaciones de DynamoDB a la tabla e índices del proyecto, S3 al prefijo `u/*` y Bedrock al modelo configurado.
- DynamoDB usa capacidad bajo demanda, TTL y recuperación a un punto en el tiempo.
- API Gateway y Lambda escriben logs con retención configurada de 14 días.

### Costos y límites

- La cuota diaria de extracción por usuario es 60 por defecto; se puede configurar entre 1 y 1000.
- API Gateway limita el tráfico para reducir picos y abuso.
- AWS Budgets crea alertas solo cuando se proporciona correo de notificación.
- El backend es serverless y la tabla es bajo demanda, por lo que no se requiere mantener servidores o capacidad de base de datos reservada.

### Observación pendiente antes de validar el despliegue real

`src/app.py` llama a `TransactWriteItems` para registrar comprobantes sin duplicarlos al enviar una rendición. La política IAM de la Lambda en `template.yaml` enumera permisos de DynamoDB, pero no incluye explícitamente `dynamodb:TransactWriteItems`. Por ello, en una cuenta AWS el envío podría fallar con `AccessDenied` al llegar a ese paso. Antes de afirmar que el bloqueo global de duplicados funciona en producción, se debe verificar el rol desplegado y conceder el permiso transaccional mínimo necesario sobre esta tabla. Esta observación documenta el estado del código; no modifica ni corrige la política.

La solución tiene límites configurados, pero no se presenta una medición comparativa de latencia, costo o precisión frente a otros productos. Cualquier afirmación cuantitativa de ventaja debe respaldarse con mediciones de una prueba real.

## 7. Innovación y eficiencia frente a alternativas

La principal decisión técnica es combinar IA generativa con controles de negocio deterministas:

1. **Menos transcripción manual:** Bedrock propone los datos de documentos visuales y PDF.
2. **Salida estructurada:** tool use y un esquema explícito reducen el trabajo de convertir texto libre en registros.
3. **Reglas separadas del modelo:** la validación del RUC, montos, períodos y duplicados se ejecuta en código reproducible, no se delega a la IA.
4. **Revisión humana:** la persona puede corregir la lectura antes de enviar; la IA no aprueba gastos.
5. **Flujo integrado:** extracción, evidencia, aprobación, panel y Excel se resuelven desde una aplicación.
6. **Menor operación de infraestructura:** API Gateway, Lambda y DynamoDB bajo demanda evitan administrar un servidor web o una base de datos siempre encendidos.
7. **Mantenimiento acotado:** la plantilla SAM declara recursos y permisos; el generador de Excel usa la biblioteca estándar de Python y evita una dependencia de terceros para ese formato.

Estas son ventajas de diseño observables en el código, no resultados de un benchmark. Una comparación formal debería medir tiempo por rendición, precisión de extracción, costo por comprobante y tasa de correcciones usando datos equivalentes.

## 8. Correspondencia con los criterios de evaluación

### a) Impacto tecnológico

La propuesta resuelve el trabajo concreto de transcribir, validar, adjuntar y aprobar gastos. El impacto se sustenta en la reducción de tareas repetitivas, la detección temprana de errores y la visibilidad compartida entre colaborador y aprobador. La sección 1 presenta usuarios y valor esperado; la sección 4 muestra el flujo operativo.

### b) Innovación

La propuesta integra extracción multimodal con IA, validación determinista y revisión humana en un flujo serverless. Su eficiencia esperada proviene de reducir pasos manuales y evitar infraestructura persistente; no se afirma superioridad cuantitativa sin benchmarking. La sección 7 detalla las decisiones técnicas y cómo medirlas.

### c) Uso de servicios de AWS

La arquitectura utiliza API Gateway, Lambda, Cognito, Bedrock, DynamoDB, S3, CloudWatch y AWS Budgets, con AWS SAM/CloudFormation para despliegue. La sección 3 especifica el rol y la integración de cada servicio; la sección 4 describe su interacción.

### d) Software funcional y entregables

El repositorio contiene la aplicación, la plantilla de infraestructura y una guía de ejecución; `tests/test_local.py` contiene pruebas locales con servicios simulados. Sin embargo, la documentación por sí sola no acredita que el repositorio esté publicado, que exista una demo pública activa o que se haya grabado el video obligatorio. Completar y verificar estos elementos antes de la evaluación:

- **Repositorio público de GitHub:** [Completar con URL pública].
- **Demo en línea:** [Completar con el `AppUrl` del despliegue activo].
- **Video de presentación:** [Completar con el enlace al video; requisito excluyente].

## 9. Implementación, despliegue y verificación

### Archivos clave

| Archivo | Responsabilidad |
|---|---|
| [`template.yaml`](./template.yaml) | Recursos AWS, rutas, permisos, configuración y outputs. |
| [`src/app.py`](./src/app.py) | API, identidad, almacenamiento, reportes, aprobación, dashboard y exportación. |
| [`src/extractor.py`](./src/extractor.py) | Llamada a Bedrock, esquema de extracción, normalización y validación del RUC emisor. |
| [`src/rules.py`](./src/rules.py) | Validaciones de gastos y cálculos de resumen. |
| [`src/xlsx.py`](./src/xlsx.py) | Generación del archivo Excel. |
| [`src/web/index.html`](./src/web/index.html) | Interfaz web. |
| [`deploy.sh`](./deploy.sh) / [`usuario.sh`](./usuario.sh) | Despliegue y creación de usuarios, incluido el grupo aprobador. |
| [`tests/test_local.py`](./tests/test_local.py) | Pruebas locales con AWS simulado y Bedrock de prueba. |

### Despliegue de demostración

Desde AWS CloudShell, en la carpeta del proyecto y con permisos de despliegue:

```bash
./deploy.sh demo correo-de-alertas@empresa.com
```

El script imprime el `AppUrl` si el despliegue termina correctamente. Los usuarios se crean con `usuario.sh`; al pasar el argumento `aprobador`, se incorporan al grupo `aprobadores`. El despliegue se configura por defecto en `us-east-2`; verifica el modelo de Bedrock habilitado en esa región y la cuenta AWS antes de una demostración.

Si se configura `COMPANY_RUC`, debe corresponder al RUC de la empresa y las facturas deben incluirlo como RUC cliente. Verifica el valor con la empresa antes de usarlo.

### Pruebas locales

La guía del proyecto indica instalar las dependencias de prueba y ejecutar:

```bash
pip install moto boto3 openpyxl
python tests/test_local.py
```

Estas pruebas simulan AWS y Bedrock; no prueban una cuenta AWS real ni sustituyen la comprobación de la URL pública. Deben ejecutarse en un entorno con Python y dependencias disponibles.

## Conclusión

Mandarina Rinde convierte un proceso administrativo repetitivo en un flujo trazable: la IA reduce la captura manual, las reglas del servidor verifican los datos, el almacenamiento conserva la evidencia y Cognito más los controles del backend separan las funciones de colaborador y aprobador. La arquitectura aprovecha servicios administrados de AWS para mantener acotada la operación. Para completar la evaluación del proyecto, se deben publicar y comprobar la URL de GitHub, la demo activa y el video de presentación.
