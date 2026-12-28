# Manual de Operación y Traspaso (`RUNBOOK.md`)

Guía operativa para desplegar, auditar, mantener y adaptar `invoice-audit-hub` en el entorno de un cliente real (asesoría o PYME en España).

---

## 1. Despliegue Seguro y Configuración Fail-Closed

### Variables de entorno críticas en producción
Copie `.env.example` a `.env` y configure antes de exponer la API con `IAH_ENV=prod`:

| Variable | Obligatoria en `prod` | Descripción |
| :--- | :---: | :--- |
| `IAH_ENV` | Sí (`prod`) | Activa protección **fail-closed** (`HTTP 503 IAH-CFG-503` si faltan secretos). |
| `IAH_API_KEY` | Sí | Clave para endpoints internos (`/v1/invoices/audit`, `/v1/review-queue`, `/v1/erp/reconcile-unknown`). |
| `IAH_HMAC_SECRET` | Sí | Secreto compartido con `n8n` para verificar `X-IAH-Signature` sobre **raw body**. |
| `IAH_DB_PATH` | No | Ruta del ledger SQLite en modo WAL (recomendado volumen persistente con backup diario). |
| `IAH_AEAT_ROUNDING_TOLERANCE` | No (`0.02`) | Tolerancia de redondeo en EUR como cadena exacta `Decimal`. |
| `IAH_PO_TOLERANCE_PCT` | No (`0.001`) | Tolerancia exacta contra pedido (`0.001` = `0.1%`). |
| `IAH_DOCS_BASE_URL` | No (`RUNBOOK.md`) | URL o ruta base usada para componer `docs_url` en los envelopes de error (`<base>#<ancla>`). |
| `IAH_LLM_BASE_URL` | No (vacío) | Solo si se habilita fallback LLM (Ollama local o API externa). |

### Generación rápida de secretos (PowerShell)
```powershell
python -c "import secrets; print('IAH_API_KEY=' + secrets.token_urlsafe(32)); print('IAH_HMAC_SECRET=' + secrets.token_urlsafe(32))"
```

---

## 2. Cumplimiento RGPD (España / UE)

Las facturas de autónomos y proveedores contienen datos personales (NIF, nombre completo, dirección, IBAN). Checklist obligatorio antes de producción:

1. **Retención de logs en `n8n` self-hosted:**
   Configurar en el contenedor/servicio de `n8n`:
   - `EXECUTIONS_DATA_PRUNE=true` (política `EXECUTIONS_DATA_RETENTION` activa)
   - `EXECUTIONS_DATA_MAX_AGE=168` (máximo 7 días, o menos según política interna)
   - `EXECUTIONS_DATA_SAVE_ON_SUCCESS=none` (evita almacenar payloads con PII de facturas procesadas sin error)
   - `EXECUTIONS_DATA_SAVE_ON_ERROR=all` (solo para depurar fallos puntuales con purga automática)
2. **Privacidad de datos en el adaptador LLM opcional:**
   - Si no se configura `IAH_LLM_BASE_URL`, **ningún byte sale de la máquina local**.
   - Si apunta a Ollama local (`http://localhost:11434/v1`), los datos permanecen en local.
   - Si apunta a un endpoint externo, `warn_if_data_leaves_machine()` registra un aviso explícito `RGPD NOTICE` en logs. Antes de activarlo con un cliente real, exigir DPA/contrato de encargo de tratamiento con retención cero y exclusión de entrenamiento.
3. **Backup y cifrado de SQLite:** almacenar `ledger.sqlite` en disco cifrado (BitLocker/LUKS) y respetar el plazo legal de conservación fiscal en España (mínimo 4 años Ley General Tributaria / 6 años Código de Comercio).

---

## 3. Operación de Incidencias ERP (`ERP_UNKNOWN`, `403`, `422`)

### 3.1 Resolución de `ERP_UNKNOWN` (timeout tras posible grabación)
**Regla absoluta:** nunca reenviar manualmente una factura en estado `ERP_UNKNOWN` sin consultar antes al ERP.

1. Inspeccionar la alerta generada por la rama `ERP_UNKNOWN` en `n8n` o consultar `audit_events` en SQLite.
2. Ejecutar reconciliación automática segura:
   ```powershell
   curl.exe -X POST http://127.0.0.1:8000/v1/erp/reconcile-unknown -H "X-API-Key: $env:IAH_API_KEY"
   ```
3. Posibles resultados devueltos por el reconciliador:
   - `confirmed_already_posted`: el asiento sí existía en el ERP bajo `external_ref` (`idempotency_key`). El ledger actualiza el estado a `ERP_POSTED` sin crear duplicados.
   - `confirmed_not_posted_safe_to_retry`: el asiento no llegó a grabarse (`timeout_before_commit`). El ledger pasa el estado a `ERP_FAILED`, habilitando un reintento controlado.

### 3.2 Fallos determinísticos de cliente ERP (`403` / `422`)
- **HTTP 403 (`forbidden_403_readonly_key`):** el token de Holded/Odoo carece de permisos de escritura en facturas de compra. Renovar permisos del token y reintentar las facturas en estado `ERP_FAILED`.
- **HTTP 422 (`invalid_tax_code_422`):** el código de impuesto (ej. Recargo de Equivalencia `5,2%` o IRPF `-15%`) no existe en el plan contable del ERP destino. Mapear el código fiscal en el adaptador ERP y reintentar.

---

<a id="codigos-de-error"></a>
## 4. Catálogo de Códigos de Error Estables

Todas las respuestas de error siguen el contrato (la base de `docs_url` usa `RUNBOOK.md` por defecto y puede personalizarse con `IAH_DOCS_BASE_URL`):
```json
{
  "error": {
    "code": "IAH-PARSE-002",
    "message": "Descripcion tecnica clara.",
    "type": "document_unreadable",
    "request_id": "req_a1b2c3d4e5f6",
    "hint": "Instruccion accionable de 1 linea para el operador.",
    "docs_url": "RUNBOOK.md#iah-parse-002"
  }
}
```

| Código | HTTP | Causa | Acción inmediata (`hint`) |
| :--- | :---: | :--- | :--- |
| <a id="iah-parse-002"></a>`IAH-PARSE-002` | `422` | PDF vacío, corrupto o escaneo en imagen sin capa de texto. | Activar paso de OCR espacial o solicitar el PDF digital original al proveedor. |
| <a id="iah-auth-001"></a>`IAH-AUTH-001` | `401` | Firma `X-IAH-Signature` ausente o no coincide con los bytes crudos recibidos. | Verificar que `n8n` firma el texto exacto enviado en modo `contentType: raw` con el mismo `IAH_HMAC_SECRET`. |
| <a id="iah-auth-002"></a>`IAH-AUTH-002` | `401` | Cabecera `X-API-Key` ausente o inválida. | Comprobar clave activa del entorno. |
| <a id="iah-cfg-503"></a>`IAH-CFG-503` | `503` | Servicio arrancado en `IAH_ENV=prod` sin secretos configurados. | Definir `IAH_API_KEY` e `IAH_HMAC_SECRET` y reiniciar. |
| <a id="iah-erp-409"></a>`IAH-ERP-409` | `409` | Intento de reenvío ciego o resolución manual sobre una factura en `ERP_UNKNOWN`. | Ejecutar `POST /v1/erp/reconcile-unknown` primero. |
| <a id="iah-state-409"></a>`IAH-STATE-409` | `409` | Intento de rechazar o degradar una factura ya contabilizada (`ERP_POSTED`). | Emitir una factura rectificativa (`R1–R5`) en lugar de alterar un asiento confirmado. |
| <a id="iah-payload-001"></a>`IAH-PAYLOAD-001` | `400`/`422` | JSON mal formado, `pdf_base64` inválido o esquema de factura no reconocido. | Verificar el JSON UTF-8 y los campos requeridos antes de reenviar. |
| <a id="iah-notfound-404"></a>`IAH-NOTFOUND-404` | `404` | `invoice_id` inexistente al resolver la cola de revisión o aplicar un evento de estado. | Consultar `GET /v1/review-queue` o verificar el `invoice_id` en el ledger. |
| <a id="iah-llm-001"></a>`IAH-LLM-001` | `503` | Invocación del adaptador LLM opcional con `IAH_LLM_BASE_URL` vacío. | Configurar Ollama local o proveedor externo antes de usar el fallback LLM. |

---

## 5. Ciclo HITL: Cola de Revisión y Triage de Errores Sistemáticos

1. **Listar cola pendiente:** `GET /v1/review-queue` (o abrir la pestaña `Cola_Revision` en `outputs/auditoria_facturas.xlsx`).
2. **Resolver una factura registrando correcciones campo por campo:**
   ```powershell
   curl.exe -X POST http://127.0.0.1:8000/v1/review-queue/<invoice_id>/resolve `
     -H "Content-Type: application/json" `
     -H "X-API-Key: $env:IAH_API_KEY" `
     -d '{"decision":"approve","reviewer":"contable","field_reviews":{"vendor_tax_id":["B1034565O","B10345650"],"total_amount":["363.00","363.00"]}}'
   ```
3. **Ejecutar triage semanal:**
   ```powershell
   python -m invoice_audit_hub.cli triage --db outputs/ledger.sqlite --xlsx outputs/auditoria_facturas.xlsx
   ```
   - **`SystematicError` (`tasa >= 60%`, `n >= 5`):** dejar de parchear a mano y corregir la regla/regex/prompt del campo afectado; después re-correr `pytest` y `selftest`.
   - **`HealthyField` (`< 60%`, `n >= 5`):** mantener monitorización rutinaria.
   - **`InsufficientData` (`n < 5`):** no tocar reglas hasta reunir evidencia suficiente.

---

## 6. Protocolo de Adaptación en 48 Horas a las Facturas Reales de un Cliente Nuevo

Metodología operativa estándar para incorporar el sistema a los proveedores reales de una asesoría o PYME sin romper regresiones ni prometer porcentajes inventados:

### Fase 1 — Muestreo Real (Horas 0–4)
- Solicitar al cliente **20 facturas reales anonimizadas** (o bajo NDA/DPA) representativas de sus proveedores habituales:
  - 10 facturas digitales estándar (incluyendo sus 3–5 proveedores con más volumen).
  - 5 facturas con fricciones conocidas (multi-IVA, IRPF, recargo, descuentos, multipágina o rectificativas).
  - 5 escaneos/tickets difíciles o PDFs con layouts inusuales.
- Solicitar además su tolerancia contable de pedido (`PO`), lista de regímenes especiales (ej. Canarias/IGIC, intracomunitarias) y el ERP destino (Holded, Odoo, A3, Sage).

### Fase 2 — Etiquetado de Referencia Congelado (15–30 minutos, Horas 4–6)
- Crear `data/client_<nombre>/ground_truth.json` **antes** de modificar una sola línea de código.
- Anotar los 7 campos contables (`vendor_name`, `vendor_tax_id`, `invoice_no`, `invoice_date`, `base_total`, `vat_total`, `total_amount`) y el `expected_gate` esperado para cada una de las 20 facturas.
- Separar `14` facturas para ajuste (`dev`) y congelar `6` como conjunto ciego (`held-out test`).

### Fase 3 — Medición Baseline Sin Maquillaje (Horas 6–10)
- Ejecutar `invoice-audit run --input data/client_<nombre> --xlsx outputs/baseline_cliente.xlsx` y registrar:
  - Exact-match inicial por campo.
  - Tasa de auto-contabilización limpia vs `over_review_rate`.
  - Lista de PDFs sin capa de texto (`IAH-PARSE-002`) para decidir si el cliente necesita activar OCR previo o Ollama local.

### Fase 4 — Ajuste Acotado de Aliases, Layout y Reglas (Horas 10–36)
- Ajustar **únicamente** los patrones recurrentes observados en el split `dev` (nunca hardcodear nombres de archivos ni proveedores individuales):
  - Aliases de cabecera propios del sector del cliente (ej. `N/Fra`, `Su Ref.`, `O/C`, `Base Sujeta`).
  - Mapeo de impuestos específicos del cliente en el adaptador ERP (Holded/Odoo).
  - Si hay facturas escaneadas en imagen sin texto, activar OCR espacial o fallback local con Ollama (`num_ctx >= 16384`).

### Fase 5 — Freeze de Regresión y Entrega Diagnóstica (Horas 36–48)
1. Ejecutar `pytest`, `invoice-audit selftest` (`12/12` mutantes) y evaluar el conjunto ciego `held-out` de 6 facturas.
2. Entregar al cliente:
   - `outputs/auditoria_cliente.xlsx` (6 hojas con sus facturas reales clasificadas en `Contabilizadas`, `Cola_Revision`, `Rechazadas` y `Desglose_Fiscal_AEAT`).
   - Informe de viabilidad de 1 página indicando qué porcentaje de sus facturas puede automatizarse con `0` *false auto-posts*, qué proveedores conviene corregir en origen (ej. PDFs escaneados sin texto), y el plan de conexión al ERP mediante `n8n/invoice_intake_erp.json`.
