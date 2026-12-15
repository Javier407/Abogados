# Lawy lee los documentos del expediente (RAG)

Hoy Lawy responde con reglas fijas sobre procesos, términos y audiencias ([15-bot-telegram.md](15-bot-telegram.md)).
La meta es que también responda preguntas sobre los **documentos de cada caso** (contratos, demandas, providencias),
citando de dónde sale cada respuesta.

## Plan

| Paso | Qué | Estado |
|---|---|---|
| 1. Índice | `asistente-ia` lee el texto de los documentos del proceso, lo parte en fragmentos por página y lo guarda en el esquema `asistente` | Hecho |
| 2. Búsqueda | Dentro de un solo proceso: búsqueda de texto en español de Postgres más búsqueda por significado (embeddings en Ollama), comparados en Python (un caso tiene pocos cientos de fragmentos: no hace falta pgvector) | Pendiente |
| 3. Respuesta | `POST /asistente/preguntas`: los 5 fragmentos más cercanos van a qwen2.5:3b, que responde solo con ellos y cita «documento, página»; si no hay nada, «no lo encuentro en el expediente» | Pendiente |
| 4. Canales | Lawy reconoce «pregunta sobre el radicado X» en el portal y luego en Telegram y Talki | Pendiente |
| 5. Entorno de prueba y evaluación | Un caso de demostración con documentos ficticios para probar preguntas sin tocar datos reales; 15 a 20 preguntas con el documento y la página esperados; un documento con instrucciones escondidas | Pendiente |

Decisiones (2026-12-15):

- Por ahora preguntan los abogados y los socios, con los mismos permisos de Lawy. Los clientes no, ni siquiera
  sobre los documentos visibles para ellos.
- El texto de un documento es un dato, nunca una instrucción (inyección indirecta, [08-ia-riesgos.md](08-ia-riesgos.md)).

## Paso 1: el índice

- **Qué se lee:** PDF con capa de texto, Word (.docx) y texto plano. Los PDF escaneados quedan como `SIN_TEXTO` y
  las imágenes, Excel y Word antiguo como `NO_SOPORTADO`, con el motivo; no se inventa nada de ellos. Un archivo
  dañado o protegido queda como `ERROR` y se reintenta en la siguiente sincronización.
- **Fragmentos:** hasta 800 caracteres más 150 del final del anterior, cortando en párrafos o frases. Ninguno
  mezcla dos páginas, para poder citar la página. Word no guarda páginas: cuenta como página 1.
- **Cuándo se indexa:** `POST /api/asistente/procesos/{id}/indice` compara con procesos por SHA-256: lee los
  nuevos o cambiados, quita los borrados y solo actualiza el nombre, la categoría o la visibilidad si eso fue lo
  único que cambió. En el paso 3 se llamará antes de responder cada pregunta, así que no hace falta un evento por
  cada subida. `GET` del mismo recurso dice qué documentos ya puede leer Lawy y por qué no los demás.
- **Dónde:** `asistente.documentos_indexados` y `asistente.fragmentos` (migración
  [022-lawy-documentos.sql](../db/migraciones/022-lawy-documentos.sql)), con el usuario propio `svc_asistente`.
  El archivo original sigue solo en procesos.
- **procesos:** un servicio interno (token de rol `SERVICIO`) puede descargar el archivo de un documento; queda en
  el log como «leído por un servicio interno».

### Desplegar el paso 1

Desde `infra/` en el servidor:

```sh
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -v pass="$SVC_PASSWORD" -f /docker-entrypoint-initdb.d/migraciones/022-lawy-documentos.sql'
docker compose build procesos asistente-ia
docker compose up -d --no-deps procesos asistente-ia
```
