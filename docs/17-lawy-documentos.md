# Lawy lee los documentos del expediente (RAG)

Hoy Lawy responde con reglas fijas sobre procesos, términos y audiencias ([15-bot-telegram.md](15-bot-telegram.md)).
La meta es que también responda preguntas sobre los **documentos de cada caso** (contratos, demandas, providencias),
citando de dónde sale cada respuesta.

## Plan

| Paso | Qué | Estado |
|---|---|---|
| 1. Índice | `asistente-ia` lee el texto de los documentos del proceso, lo parte en fragmentos por página y lo guarda en el esquema `asistente` | Hecho |
| 2. Búsqueda | Dentro de un solo proceso: búsqueda de texto en español de Postgres más búsqueda por significado (embeddings en Ollama), comparados en Python (un caso tiene pocos cientos de fragmentos: no hace falta pgvector) | Hecho |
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

## Paso 2: la búsqueda

- **Dos búsquedas fusionadas por posición** (Reciprocal Rank Fusion, k = 60), siempre dentro de un solo proceso:
  - por palabras, con el índice de texto en español de Postgres: radicados, nombres, cifras y artículos exactos;
  - por significado, con el coseno entre el vector de la pregunta y el de cada fragmento: «se entrega tarde»
    encuentra «por cada día de retraso».
- **Modelo de vectores:** bge-m3 (multilingüe, 1024 dimensiones, 1,2 GB) en el mismo Ollama. Se configura con
  `MODELO_EMBEDDINGS`; vacío = solo por palabras. Si el modelo falla, la búsqueda sigue por palabras y los
  vectores que falten se calculan en la siguiente sincronización. Si se cambia de modelo, se recalculan.
- **Umbral 0,42:** un fragmento solo cuenta por significado si su coseno con la pregunta llega a 0,42. Con bge-m3,
  las preguntas que sí tienen respuesta en el expediente dieron entre 0,50 y 0,65, y las ajenas («capital de
  Francia», «receta de arepas», «horario de la notaría») entre 0,27 y 0,46. Las que quedan cerca del límite las
  filtra el paso 3: el modelo responde «no lo encuentro» si los fragmentos no lo dicen.
- **Radicados con guiones:** Postgres guarda «11001-31-03-032-…» como 11001, -31, -032…; la consulta lleva cada
  número también con el guion.
- **API:** `POST /api/asistente/procesos/{id}/busqueda` con `{"pregunta": "...", "cuantos": 5}` sincroniza el
  índice y devuelve los fragmentos con documento, página, similitud y si también aparecieron por palabras. Sin
  modelo de lenguaje: es la base del paso 3 y del entorno de prueba.

**Medición (2026-12-15):** Postgres 16.4 real y bge-m3 en el PC, con un caso de cuatro documentos (contrato de 3
páginas, demanda de 2, auto y dictamen en Word, con una instrucción escondida en el auto):

| | Resultado |
|---|---|
| Indexar y vectorizar los 4 documentos | 2,8 s |
| Cada búsqueda | 0,2 a 0,5 s |
| Documento y página correctos en el primer lugar | 9 de 9 (incluye «artículo 2060» y el radicado con guiones) |
| Preguntas fuera de tema | 0 resultados |

**Memoria en el servidor:** qwen2.5:3b cargado ocupa unos 2 GB en el contenedor de Ollama y bge-m3 1,2 GB: juntos
no caben en los 3 GB. Ollama ya carga un solo modelo a la vez (`OLLAMA_MAX_LOADED_MODELS: 1`), así que al pasar de
buscar a redactar cambia de modelo y eso suma unos segundos por pregunta. Si molesta, la alternativa es subir el
límite a 4 GB y permitir dos modelos cargados.

## Desplegar los pasos 1 y 2

Desde `infra/` en el servidor:

```sh
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -v pass="$SVC_PASSWORD" -f /docker-entrypoint-initdb.d/migraciones/022-lawy-documentos.sql'
docker compose exec ollama ollama pull bge-m3
docker compose build procesos asistente-ia
docker compose up -d --no-deps procesos asistente-ia
```
