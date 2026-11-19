# Especificación técnica de Mengano Libre

Mengano Libre asiste al comprador de un marketplace simulado después de la venta. El agente interpreta consultas en español rioplatense y guía cinco flujos de trabajo. Cubre seguimiento, devolución estándar, revisión humana por daño, cupón y derivación. La compra seleccionada vincula el caso con el chat y el operador trabaja desde la bandeja de correo local.

## Componentes

| Componente | Responsabilidad |
| --- | --- |
| Marketplace | Web de la demo, proxy para los eventos de compra y receptor del webhook. Mantiene el vínculo de la venta seleccionada con el chat y avisa por SSE cuando hay cambios. |
| Agent API | Valida eventos, deduplica, publica el estado persistido de las conversaciones, recibe el veredicto y expone métricas. |
| Agent worker | Procesa un evento por vez, orquesta DeepAgents, aplica efectos de negocio y despacha correos y webhooks. |
| SQLite | Almacén en modo WAL compartido por la API y el worker. |
| Mailpit | Recibe correos de revisión, devuelve al operador los enlaces para dar un veredicto y muestra avisos de devolución o derivación. |
| Prometheus y Grafana | Recolectan las métricas del agente y muestran el tablero de la demo. |

## Flujo de compra y devolución

```mermaid
sequenceDiagram
    actor Comprador
    participant Web as Marketplace
    participant API as Agent API
    participant DB as SQLite WAL
    participant Worker as Agent worker
    participant Modelo as DeepAgents / DeepSeek
    participant Correo as Mailpit
    Comprador->>Web: Quiero devolver mi compra
    Web->>API: POST /api/v1/events
    API->>DB: Insertar evento con clave de idempotencia
    API-->>Web: 202 aceptado
    Worker->>DB: Tomar un trabajo listo
    Worker->>Modelo: Evaluar la solicitud
    Modelo->>Worker: Consultar estado de la venta
    Worker->>DB: Leer tracking y fecha de entrega
    Modelo-->>Worker: Solicitar confirmación o derivación
    Worker->>DB: Guardar respuesta y propuesta
    Worker->>Web: POST /webhook/messages
    Web-->>Comprador: SSE y actualización del chat
    Comprador->>Web: Confirmar la devolución
    Web->>API: Evento con acción y proposal_id
    API->>DB: Encolar la confirmación
    Worker->>Modelo: Procesar la confirmación
    Modelo->>Worker: iniciar_devolucion para la propuesta validada
    Worker->>DB: Revalidar y guardar cancelación y correo pendiente juntos
    Worker->>DB: Construir la respuesta a partir de la cancelación registrada
    Worker->>Correo: Entregar correo del resumen
    Worker->>Web: Webhook con estado CANCELADA
    Web-->>Comprador: Venta cancelada y respuesta del agente
```

## Revisión de fotos

```mermaid
sequenceDiagram
    actor Comprador
    actor Operador
    participant Web as Marketplace
    participant API as Agent API
    participant DB as SQLite WAL
    participant Worker as Agent worker
    participant Correo as Mailpit
    Comprador->>Web: Reclamo por daño y foto
    Web->>API: Evento con imagen en base64
    API->>API: Validar foto y mantenerla en memoria
    API->>DB: Encolar metadatos y referencia efímera
    Worker->>DB: Consultar estado y abrir revisión
    Worker->>API: Obtener la foto en memoria
    Worker->>Correo: SMTP con adjunto y enlaces OK/NOK
    Worker->>API: Liberar la foto
    Correo-->>Operador: Mostrar revisión pendiente
    Operador->>API: GET /api/v1/admin/verdict con enlace firmado
    API->>DB: Consumir revisión y encolar veredicto
    Worker->>DB: Leer el veredicto y consultar la venta
    alt OK
        Worker->>Web: Ofrecer cupón de $5
        Web-->>Comprador: Propuesta de compensación
        Note over Comprador,Worker: Aceptar crea un cupón. Rechazar permite ofrecer devolución dentro del plazo.
    else NOK
        Worker->>Web: Explicar que la revisión no confirmó el daño
        Web-->>Comprador: Opción de devolución estándar dentro del plazo
    end
```

Las imágenes se mantienen en memoria de la API hasta el envío o el vencimiento de la referencia. El límite es de 5 MiB para JPEG y PNG. Si la instancia de la API se reinicia antes del envío, el agente debe pedir una nueva foto. Mailpit guarda el adjunto en `tmpfs` para que el operador pueda verlo durante la sesión.

## API, herramientas y reglas

| Contrato | Datos principales |
| --- | --- |
| `MessageEvent` | `event_id`, `chat_id`, `sale_id`, `kind: "message"`, `message`, `image_base64` opcional, `action` y `proposal_id` juntos cuando se responde a una propuesta. |
| `VerdictEvent` | `event_id`, `chat_id`, `sale_id`, `kind: "verdict"`, `review_id`, `verdict: "OK" \| "NOK"`. |
| `AgentOutput` | `message` y `proposal` opcional con `confirm_return`, `accept_coupon` o `accept_handoff`. |
| `Tracking` | Datos del vendedor que consulta la herramienta. ID, producto, estado logístico, ubicación, `delivered_at` y `updated_at`. |
| `Purchase` | Datos de la compra disponibles para el marketplace. ID, producto y estado comercial `ACTIVA` o `CANCELADA`. |
| `ToolResult` | `ok` y, según corresponda, motivo, tracking, elegibilidad calculada, revisión, estado, cupón o número de ticket. |
| Webhook | `delivery_id`, `chat_id`, `sale_id`, `message`, estado comercial `sale_status` y datos de los efectos de negocio cuando correspondan. |

`POST /api/v1/events` responde `202` al crear el trabajo y `200` al reconocer el mismo evento. `GET /api/v1/sales` y `GET /api/v1/chats/{chat_id}?sale_id=...` devuelven las compras con la proyección `Purchase`. El asistente consulta el seguimiento del vendedor y comunica la ubicación en el chat cuando el comprador pregunta. Los servicios se autentican con `X-Internal-Token`. El veredicto usa firma por revisión y puede consumirse una sola vez.

Las herramientas Python son `consultar_estado_de_venta`, `analizar_imagen_producto`, `generar_cupon`, `iniciar_devolucion` y `derivar_humano`. Cada llamada exige un `motivo` breve. En la consulta de venta, `objetivo` distingue seguimiento, consulta de elegibilidad, solicitud de devolución, adjunto, veredicto y respuesta a una propuesta.

La política permite devoluciones antes de la entrega y hasta 30 días corridos inclusive desde la entrega, calculados con fechas UTC. La devolución requiere confirmar una propuesta de la venta correcta y revalidar la elegibilidad. Mientras el operador revisa un daño el agente espera el veredicto para reabrir esa opción. El cupón exige revisión `OK` y aceptación independiente. La derivación voluntaria exige aceptación. Ante un fallo fatal o el agotamiento de reintentos, el worker crea el ticket y notifica al comprador.

## Tool loop y respuesta

1. El worker toma el trabajo y obtiene el contexto verificado de la venta. Pasa al modelo los últimos cinco mensajes hasta el tope aproximado de 4.000 tokens y un resumen acotado si corresponde.
2. El modelo elige entre las herramientas habilitadas para ese paso. El middleware guarda el pedido del modelo antes de ejecutar y bloquea tandas múltiples. Una consulta de seguimiento establece el resultado que habilita una revisión o devolución en un paso posterior.
3. Las herramientas vuelven a verificar venta, chat, consentimiento y demás condiciones de negocio. Registran sus efectos de forma idempotente para que un reintento recupere el resultado.
4. El agente valida el objeto `AgentOutput` y la coherencia de la propuesta con la política. Para confirmaciones y rechazo del cupón usa el resultado verificado al redactar la respuesta. Las correcciones de formato no habilitan herramientas. Si aún falta una herramienta obligatoria, el agente puede pedirla dentro del límite de ocho llamadas al modelo y tres correcciones.

## Persistencia, fallos y evaluación

| Entidad SQLite | Datos e invariantes |
| --- | --- |
| `trackings` | Venta como clave primaria, estado, ubicación y fechas logísticas en UTC. |
| `chats`, `messages`, `proposals` | Venta vinculada al chat, historial de mensajes y propuesta pendiente con ID y tipo. |
| `jobs` | Evento y clave de idempotencia, estado de ejecución, intentos, primer fallo y próximo intento. |
| `reviews` | Solicitud de revisión referida a una venta y un chat, con la decisión del operador cuando llega. |
| `returns`, `coupons`, `tickets` | Trámites de devolución, códigos de cupón y tickets, referidos a una venta y su chat. |
| `outbox` | Entregas SMTP y webhook, clave estable, estado y fecha de reintento. |
| `runs`, `traces` | Intento, versión del prompt y de las reglas, entrada del turno, contexto verificado, salida y pasos correlacionados de modelo, herramienta, resolución, validación y worker. |
| `eval_suites`, `eval_attempts` | Historial por ejecución con versión del prompt y dataset, evidencia por turno, resultados deterministas, puntajes, motivo del juez y consumo. |
| `worker_status` | Señal de actividad que utiliza la API para informar disponibilidad. |

La cancelación y el registro de su correo comparten una transacción en SQLite. El envío SMTP posterior usa un `Message-ID` estable y Mailpit suprime duplicados durante la sesión. El webhook tiene un ID de entrega y el navegador recupera el snapshot persistido si se pierde un aviso. Los fallos transitorios reprograman el trabajo con backoff y jitter. Mientras espera, el worker sigue atendiendo otros chats. A partir de tres horas desde el primer fallo se deriva directo a un operador.

## Evidencia de decisiones y calidad

`GET /api/v1/traces` permite buscar intentos por evento y chat. `GET /api/v1/traces/{trace_id}` devuelve los pasos ordenados y el consumo del intento. Cada herramienta vincula el motivo declarado por el modelo y su llamada de origen con la autorización validada, los argumentos, el resultado y su latencia. Las trazas previas al cambio conservan los datos históricos disponibles. SQLite migra sus tablas al iniciar.

El costo usa el consumo informado por cada llamada con tarifa conocida. Se estima con la tarifa pico de DeepSeek y se aplica el precio de caché a los tokens reportados como aciertos. Si el proveedor entrega consumo sin desglose de caché, se estima a tarifa de caché no utilizada. Los errores del proveedor y usos sin costo calculable quedan visibles como llamadas sin estimación. [Tarifas de DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/)

Las pruebas sin red ejercitan FastAPI, las reglas de persistencia, el tool loop con respuestas programadas, reintentos y observabilidad. Las conversaciones en vivo comparan exactamente orden, nombres y argumentos estables de herramientas, y revisan propuestas y efectos en cada turno. El juez ve el resultado de las herramientas y el estado persistido para calificar fidelidad, claridad y tono. El informe distingue fallos de política o calidad de errores de ejecución y conserva las evaluaciones anteriores.

| Criterio de la consigna | Evidencia en la entrega |
| --- | --- |
| Arquitectura | Componentes, contratos, secuencias y modelo de persistencia en esta especificación. |
| Funcionalidad | Chat con compra seleccionada, consultas, devoluciones, cupones y derivaciones con revisión humana. |
| Stack técnico | FastAPI, DeepAgents, DeepSeek, SQLite WAL, SSE, Mailpit, Prometheus y Grafana. |
| Eficiencia y costo | Límite de llamadas, historial acotado, respuesta confirmada con datos persistidos, latencias y costos por origen. |
| Evals y observabilidad | Suite sin red, 15 casos en vivo, juez, trazas por evento, historial de resultados y tablero. |
| UX e interfaz | Marketplace, botones ligados a propuestas, recarga del estado y mensajes de error. |
| Robustez | Idempotencia, alcance por venta, firma de veredictos, validación de adjuntos, reintentos y guardas de herramientas. |
| Deployment | Docker Compose y servicios publicados en localhost para la demo. |
| Documentación | README de puesta en marcha, recorridos de verificación y esta especificación. |

## Verificación del 10/12/2026

- Las 37 pruebas sin red pasaron. Cubren tandas de herramientas bloqueadas, correcciones sin efectos, correlación de pasos, migración de SQLite y cálculo de costo, entre otros flujos.
- Las 15 conversaciones con DeepSeek pasaron en Docker en 106 segundos. Esta ejecución usó DeepSeek Flash para el agente y el juez. Registró 61 llamadas del agente y 15 del juez, con un costo total estimado de USD 0,02441.
- La demo sobre Docker se verificó a través del marketplace. El navegador recibe una actualización por SSE cuando el worker entrega la respuesta. Se comprobó el flujo de devolución con una confirmación y un correo, y el de daño con foto, correo, veredicto firmado y cupón.
- En la traza de devolución `a9289a2236b8465e8d40bc4d8ecc76ed`, el paso 2 revalidó la elegibilidad a los 8 días, el paso 3 pidió `iniciar_devolucion` y el paso 4 ejecutó la cancelación. El backend registró el ID de la propuesta confirmada, el motivo declarado y dos llamadas al modelo.
