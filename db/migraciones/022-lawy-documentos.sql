-- Lawy lee los documentos del expediente (RAG, pasos 1 y 2: el índice y la búsqueda). Idempotente.
-- Base existente (desde infra/; la clave del usuario sale del .env, nadie la escribe):
--   docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -v pass="$SVC_PASSWORD" -f /docker-entrypoint-initdb.d/migraciones/022-lawy-documentos.sql'
--
-- 1) svc_asistente: el servicio asistente-ia ya no es solo un cliente de los demás; ahora guarda su índice.
-- 2) documentos_indexados: qué documento del expediente se leyó, con qué SHA-256 y cómo quedó (INDEXADO,
--    SIN_TEXTO, NO_SOPORTADO o ERROR, con el motivo). Si el SHA-256 cambia, se vuelve a leer.
-- 3) fragmentos: el texto partido por página (hasta unos 950 caracteres), con su índice de búsqueda en español
--    y su vector de significado (embedding). No guarda el archivo: el original sigue solo en procesos.
SET client_encoding = 'UTF8';

SELECT 'CREATE ROLE svc_asistente LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'svc_asistente') \gexec

\if :{?pass}
SELECT format('ALTER ROLE svc_asistente PASSWORD %L', :'pass') \gexec
\endif

BEGIN;

CREATE SCHEMA IF NOT EXISTS asistente AUTHORIZATION svc_asistente;

CREATE TABLE IF NOT EXISTS asistente.documentos_indexados (
    id_documento     integer      PRIMARY KEY,           -- procesos.documentos.id_documento
    id_proceso       integer      NOT NULL,
    nombre           varchar(200) NOT NULL,
    tipo_mime        varchar(120) NOT NULL,
    sha256           char(64)     NOT NULL,
    categoria        varchar(20)  NOT NULL,
    visible_cliente  boolean      NOT NULL DEFAULT false,
    estado           varchar(15)  NOT NULL CHECK (estado IN ('INDEXADO', 'SIN_TEXTO', 'NO_SOPORTADO', 'ERROR')),
    detalle          varchar(300),
    fragmentos       integer      NOT NULL DEFAULT 0,
    indexado         timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS documentos_indexados_proceso ON asistente.documentos_indexados (id_proceso);

CREATE TABLE IF NOT EXISTS asistente.fragmentos (
    id_fragmento  bigserial  PRIMARY KEY,
    id_documento  integer    NOT NULL REFERENCES asistente.documentos_indexados ON DELETE CASCADE,
    id_proceso    integer    NOT NULL,
    pagina        integer    NOT NULL CHECK (pagina > 0),
    orden         integer    NOT NULL CHECK (orden >= 0),
    texto         text       NOT NULL,
    busqueda      tsvector   GENERATED ALWAYS AS (to_tsvector('spanish', texto)) STORED,
    embedding     real[],                -- vector de significado (bge-m3: 1024 números); null hasta calcularlo
    modelo        varchar(60),           -- con qué modelo se calculó: si cambia, se vuelve a calcular
    UNIQUE (id_documento, orden)
);
CREATE INDEX IF NOT EXISTS fragmentos_proceso ON asistente.fragmentos (id_proceso);
CREATE INDEX IF NOT EXISTS fragmentos_busqueda ON asistente.fragmentos USING gin (busqueda);

GRANT USAGE ON SCHEMA asistente TO svc_asistente;
GRANT SELECT, INSERT, UPDATE, DELETE ON asistente.documentos_indexados, asistente.fragmentos TO svc_asistente;
GRANT USAGE ON SEQUENCE asistente.fragmentos_id_fragmento_seq TO svc_asistente;

COMMIT;
