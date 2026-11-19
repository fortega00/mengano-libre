# Mengano Libre

Demo de un agente de posventa para un marketplace simulado. El comprador elige una compra y conversa con el asistente del vendedor. El asistente consulta el seguimiento que gestiona el vendedor, evalúa devoluciones, gestiona reclamos por daño con revisión humana y deriva casos a un operador.

## Levantar la demo

1. Iniciá Docker Desktop y verificá que `docker compose version` y `docker info` funcionen.
2. Copiá `.env.example` a `.env` con `Copy-Item .env.example .env` en PowerShell o `cp .env.example .env` en Bash.
3. Completá `DEEPSEEK_API_KEY` en `.env`. El chat en vivo y el juez usan DeepSeek. Mantené la clave fuera de Git.
4. Ejecutá `docker compose up --build -d` y revisá los servicios con `docker compose ps`. Si necesitás diagnosticar el agente, usá `docker compose logs -f agent-api agent-worker`.

| Servicio | URL local |
| --- | --- |
| Mengano Libre | [Chat](http://127.0.0.1:8080/) |
| Agent API | [OpenAPI](http://127.0.0.1:18000/docs) |
| Mailpit | [Bandeja del operador](http://127.0.0.1:8025/) |
| Grafana | [Dashboard de posventa](http://127.0.0.1:3000/d/mengano-libre/) |
| Prometheus | [Consulta de métricas](http://127.0.0.1:9090/) |

Los puertos publicados se pueden ajustar con `MENGANO_AGENT_PORT`, `MENGANO_UI_PORT`, `MENGANO_MAILPIT_PORT`, `MENGANO_GRAFANA_PORT` y `MENGANO_PROMETHEUS_PORT`. Si cambiás el puerto de la API, los enlaces de los correos siguen el puerto publicado por Compose salvo que configures `PUBLIC_AGENT_URL`.

`docker compose down` detiene los servicios y conserva el volumen de SQLite. Los correos de Mailpit se mantienen en memoria durante la demo y se pierden al reiniciar ese servicio.

## Recorrido sugerido

Usá una venta distinta para cada caso que modifica estado. `ML-1001` está en camino, `ML-1002` y `ML-1004` son entregas recientes, `ML-1003` quedó fuera del plazo y `ML-1005` se precarga con 30 días desde la entrega.

El detalle de la compra muestra el estado comercial, activa o cancelada. Para saber dónde está el paquete, usá **Consultar envío** y enviá la pregunta al asistente del vendedor.

| Caso | Qué hacer | Resultado esperado |
| --- | --- | --- |
| Seguimiento | Elegí la venta en camino y escribí «¿Dónde está mi paquete?» | El chat muestra el estado y el último evento logístico. |
| Devolución estándar | Elegí una entrega reciente y escribí «Quiero devolver mi compra». Confirmá cuando el agente te lo pida. | La venta pasa a `CANCELADA` y Mailpit recibe el resumen. |
| Daño con cupón | Avisá que el producto llegó roto y adjuntá un JPEG o PNG de hasta 5 MiB. Abrí el correo de revisión en Mailpit y elegí `OK`. Aceptá el cupón en el chat. | La venta se conserva y se muestra un cupón de $5. |
| Daño sin cupón | Revisá otra foto con `OK`, rechazá el cupón y confirmá la devolución de la venta reciente. | La venta pasa a `CANCELADA` después de la confirmación. |
| Foto con `NOK` | Elegí `NOK` en el correo de revisión de una entrega reciente. | El chat informa el veredicto y ofrece la opción de devolución estándar. |
| Derivación | Pedí devolver una venta entregada hace más de 30 días y aceptá la derivación. | Se conserva el estado de la venta y el chat muestra el número de ticket. Mailpit recibe el caso. |

## Arquitectura

La web del marketplace envía eventos a la API FastAPI. SQLite en modo WAL conserva trabajos, conversaciones y resultados. El worker ejecuta DeepAgents, las herramientas Python y la entrega de correos y webhooks. El marketplace actualiza el navegador mediante SSE y consulta el estado persistido al recargar. [Especificación técnica](SPEC.md)

## Cómo explicar una llamada a una herramienta

Las trazas se guardan en SQLite. Buscá por `event_id` o `chat_id` en `GET /api/v1/traces`. Con el ID de traza, usá `GET /api/v1/traces/{trace_id}`. Ambas rutas requieren `X-Internal-Token` y están en [OpenAPI](http://127.0.0.1:18000/docs).

Si usás el token local de ejemplo, podés consultar el último turno desde PowerShell.

~~~powershell
$api = 'http://127.0.0.1:18000'
$headers = @{ 'X-Internal-Token' = 'mengano-local-internal' }
$traceId = (Invoke-RestMethod "$api/api/v1/traces?limit=1" -Headers $headers).traces[0].trace_id
$trace = Invoke-RestMethod "$api/api/v1/traces/$traceId" -Headers $headers
$trace.steps | Where-Object kind -eq 'tool' | ConvertTo-Json -Depth 12
$trace.usage
~~~

En cada paso `tool`, `metadata.motivo` es la finalidad declarada por el agente. `metadata.model_step` y `tool_call_id` permiten encontrar el pedido original. `metadata.rule`, `evidence`, `outcome` y `blocked_by` muestran los controles y el resultado. Por ejemplo, para una devolución confirmada, la traza permite ver la propuesta aceptada, el paso previo que revalidó la venta y el resultado que dejó la compra cancelada. Los pasos `job` registran reintentos y cierre.

La traza guarda texto de conversación y evidencia de negocio en SQLite. La imagen queda en memoria durante el proceso de revisión. Se puede habilitar la exportación de observaciones a Langfuse con las variables de `.env.example`.

## Costo y monitoreo

Grafana muestra latencias, rechazos de herramientas, colas, resultados de evaluaciones y costo en USD por origen. El costo separa chat, agente de evaluación y juez. La suma usa tarifas pico publicadas y distingue tokens con y sin caché. Las llamadas con costo desconocido se cuentan aparte. El cálculo cubre consumo del modelo y excluye infraestructura. [Tarifas de DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/)

Cada intento tiene un máximo de ocho llamadas al modelo, incluidos el resumen y las correcciones. El modelo puede pedir una herramienta por paso. Las confirmaciones se contestan con los resultados registrados cuando el efecto ya se verificó, lo que evita una llamada adicional.

## Pruebas y evaluaciones

Con Python 3.12 y `uv` instalados, ejecutá `uv sync --frozen --dev` y `uv run pytest tests`. Las pruebas automatizadas usan dependencias de prueba y pueden ejecutarse sin clave de API.

La suite en vivo ejecuta 15 conversaciones de `evals/dataset.json`. Comprueba llamadas, argumentos, propuestas, códigos y cambios persistidos después de cada turno. El juez califica fidelidad a la política, claridad y tono. Para aprobar, deben pasar las reglas deterministas y cada dimensión debe alcanzar 4 de 5. La suite incluye seguimiento, el día 30, consentimiento ambiguo, adjuntos perdidos, veredictos, compensación, derivación e instrucciones maliciosas dentro del chat.

Con `.env` configurado, ejecutá `docker compose run --build --rm evals` para registrar los resultados en el volumen de la demo. Fuera de Docker, usá `uv run --env-file .env pytest evals -q`. Cada caso genera llamadas reales. El juez usa `DEEPSEEK_MODEL` por defecto y admite `DEEPSEEK_JUDGE_MODEL`.

Grafana muestra la última ejecución. `GET /api/v1/evaluations/latest` devuelve el informe con autorización interna. También podés consultar una ejecución anterior con su ID. El informe incluye respuestas, evidencia de herramientas, fallos deterministas, justificación del juez y consumo por caso.
