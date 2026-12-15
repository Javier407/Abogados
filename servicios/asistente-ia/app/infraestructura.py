"""Adaptadores: Ollama (modelo local), los servicios procesos y gabinete, y el índice de documentos en Postgres."""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator

import httpx

log = logging.getLogger(__name__)


class ModeloOllama:
    """Modelo local servido por Ollama (sin GPU: unas decenas de palabras por segundo como mucho)."""

    def __init__(self, url: str, nombre: str, cliente: httpx.AsyncClient | None = None,
                 max_tokens: int = 1500, temperatura: float = 0.3):
        self.url = url.rstrip("/")
        self.nombre = nombre
        self.max_tokens = max_tokens
        self.temperatura = temperatura
        # La redacción en CPU puede tardar minutos: sin límite para leer, pero sí para conectar.
        self.cliente = cliente or httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=None, write=30, pool=10))

    async def disponible(self) -> tuple[bool, str]:
        try:
            r = await self.cliente.get(f"{self.url}/api/tags", timeout=5)
            r.raise_for_status()
        except httpx.HTTPError as e:
            return False, f"Ollama no responde: {type(e).__name__}"
        modelos = {m.get("name") for m in r.json().get("models", [])}
        if self.nombre not in modelos and f"{self.nombre}:latest" not in modelos:
            return False, f"el modelo {self.nombre} no está descargado"
        return True, "listo"

    async def redactar(self, conversacion: list[dict]) -> AsyncIterator[str]:
        cuerpo = {"model": self.nombre, "messages": conversacion, "stream": True,
                  "options": {"temperature": self.temperatura, "num_predict": self.max_tokens, "num_ctx": 4096}}
        async with self.cliente.stream("POST", f"{self.url}/api/chat", json=cuerpo) as r:
            r.raise_for_status()
            async for linea in r.aiter_lines():
                if not linea.strip():
                    continue
                dato = json.loads(linea)
                if dato.get("error"):
                    raise RuntimeError(f"Ollama: {dato['error']}")
                texto = (dato.get("message") or {}).get("content") or ""
                if texto:
                    yield texto
                if dato.get("done"):
                    break


class EmbeddingsOllama:
    """Vectores de significado con un modelo de Ollama (bge-m3: multilingüe, 1024 dimensiones)."""

    def __init__(self, url: str, nombre: str, cliente: httpx.AsyncClient | None = None):
        self.url = url.rstrip("/")
        self.nombre = nombre
        # Si Ollama tiene cargado el modelo de redacción, cambiar de modelo tarda unos segundos.
        self.cliente = cliente or httpx.AsyncClient(timeout=httpx.Timeout(connect=5, read=300, write=30, pool=10))

    async def vectorizar(self, textos: list[str]) -> list[list[float]]:
        r = await self.cliente.post(f"{self.url}/api/embed",
                                    json={"model": self.nombre, "input": textos, "truncate": True})
        r.raise_for_status()
        dato = r.json()
        if dato.get("error"):
            raise RuntimeError(f"Ollama: {dato['error']}")
        return dato["embeddings"]


class ClienteProcesos:
    def __init__(self, url: str, token=None):
        self.url = url.rstrip("/")
        self.token = token   # TokenServicio: estas llamadas llevan el token del servicio (F9)

    async def _get(self, ruta: str, params: dict | None = None):
        async with httpx.AsyncClient(timeout=10, headers=await self.token.cabeceras() if self.token else {}) as http:
            r = await http.get(f"{self.url}{ruta}", params=params)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()

    async def proceso(self, id_proceso: int) -> dict | None:
        return await self._get(f"/procesos/{id_proceso}")

    async def providencias(self, id_proceso: int) -> list[dict]:
        return await self._get(f"/procesos/{id_proceso}/providencias") or []

    async def terminos(self, id_proceso: int) -> list[dict]:
        return await self._get("/terminos", {"idProceso": id_proceso}) or []

    async def partes(self, id_proceso: int) -> list[dict]:
        return await self._get(f"/procesos/{id_proceso}/partes") or []

    async def documentos(self, id_proceso: int) -> list[dict] | None:
        return await self._get(f"/procesos/{id_proceso}/documentos")

    async def archivo(self, id_proceso: int, id_documento: int) -> bytes:
        """El contenido del documento (procesos ya limita la subida a 20 MB; aquí se corta igual por si acaso)."""
        maximo = 21 * 1024 * 1024
        cabeceras = await self.token.cabeceras() if self.token else {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, read=60), headers=cabeceras) as http:
            async with http.stream("GET", f"{self.url}/procesos/{id_proceso}/documentos/{id_documento}/archivo") as r:
                r.raise_for_status()
                partes, total = [], 0
                async for trozo in r.aiter_bytes():
                    total += len(trozo)
                    if total > maximo:
                        raise ValueError("El documento supera el tamaño máximo")
                    partes.append(trozo)
                return b"".join(partes)


class ClienteGabinete:
    def __init__(self, url: str, token=None):
        self.url = url.rstrip("/")
        self.token = token   # TokenServicio: estas llamadas llevan el token del servicio (F9)

    async def _get(self, ruta: str):
        async with httpx.AsyncClient(timeout=10, headers=await self.token.cabeceras() if self.token else {}) as http:
            r = await http.get(f"{self.url}{ruta}")
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()

    async def cliente(self, id_cliente: int) -> dict | None:
        return await self._get(f"/clientes/{id_cliente}")

    async def abogado(self, id_persona: int) -> dict | None:
        return await self._get(f"/abogados/{id_persona}")


class RepositorioIndicePostgres:
    """Esquema asistente (db/migraciones/022-lawy-documentos.sql). Solo lo usa el servicio asistente-ia."""

    def __init__(self, pool):
        self.pool = pool   # psycopg_pool.AsyncConnectionPool

    async def indexados(self, id_proceso: int):
        from .expediente import Estado
        from .indice import DocumentoExpediente, Indexado

        async with self.pool.connection() as con:
            cur = await con.execute(
                "SELECT id_documento, id_proceso, nombre, tipo_mime, sha256, categoria, visible_cliente, estado, "
                "fragmentos, coalesce(detalle, '') FROM asistente.documentos_indexados WHERE id_proceso = %s "
                "ORDER BY id_documento", (id_proceso,))
            filas = await cur.fetchall()
        return [Indexado(DocumentoExpediente(f[0], f[1], f[2], f[3], f[4], f[5], f[6]), Estado(f[7]), f[8], f[9])
                for f in filas]

    async def guardar(self, documento, estado, detalle: str, fragmentos) -> None:
        d = documento
        async with self.pool.connection() as con, con.transaction():
            await con.execute("DELETE FROM asistente.fragmentos WHERE id_documento = %s", (d.id_documento,))
            await con.execute(
                "INSERT INTO asistente.documentos_indexados (id_documento, id_proceso, nombre, tipo_mime, sha256, "
                "categoria, visible_cliente, estado, detalle, fragmentos, indexado) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT (id_documento) DO UPDATE SET id_proceso = EXCLUDED.id_proceso, nombre = EXCLUDED.nombre, "
                "tipo_mime = EXCLUDED.tipo_mime, sha256 = EXCLUDED.sha256, categoria = EXCLUDED.categoria, "
                "visible_cliente = EXCLUDED.visible_cliente, estado = EXCLUDED.estado, detalle = EXCLUDED.detalle, "
                "fragmentos = EXCLUDED.fragmentos, indexado = now()",
                (d.id_documento, d.id_proceso, d.nombre, d.tipo_mime, d.sha256, d.categoria, d.visible_cliente,
                 estado.value, detalle or None, len(fragmentos)))
            if fragmentos:
                async with con.cursor() as cur:
                    await cur.executemany(
                        "INSERT INTO asistente.fragmentos (id_documento, id_proceso, pagina, orden, texto) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        [(d.id_documento, d.id_proceso, f.pagina, f.orden, f.texto) for f in fragmentos])

    async def actualizar_datos(self, documento) -> None:
        d = documento
        async with self.pool.connection() as con:
            await con.execute(
                "UPDATE asistente.documentos_indexados SET nombre = %s, categoria = %s, visible_cliente = %s "
                "WHERE id_documento = %s", (d.nombre, d.categoria, d.visible_cliente, d.id_documento))

    async def quitar(self, ids_documento: list[int]) -> None:
        async with self.pool.connection() as con:
            # Los fragmentos se van con el documento (ON DELETE CASCADE).
            await con.execute("DELETE FROM asistente.documentos_indexados WHERE id_documento = ANY(%s)",
                              (list(ids_documento),))

    # ------------------------------------------------------------ búsqueda (paso 2)

    async def buscar_texto(self, id_proceso: int, consulta: str, limite: int) -> list[int]:
        if not consulta:
            return []
        async with self.pool.connection() as con:
            # La consulta solo trae palabras unidas con «|» (busqueda.consulta_de_texto): no admite operadores.
            cur = await con.execute(
                "SELECT f.id_fragmento FROM asistente.fragmentos f, to_tsquery('spanish', %s) q "
                "WHERE f.id_proceso = %s AND f.busqueda @@ q "
                "ORDER BY ts_rank_cd(f.busqueda, q) DESC, f.id_fragmento LIMIT %s", (consulta, id_proceso, limite))
            return [f[0] for f in await cur.fetchall()]

    async def vectores(self, id_proceso: int, modelo: str) -> list[tuple[int, list[float]]]:
        async with self.pool.connection() as con:
            cur = await con.execute(
                "SELECT id_fragmento, embedding FROM asistente.fragmentos "
                "WHERE id_proceso = %s AND modelo = %s AND embedding IS NOT NULL", (id_proceso, modelo))
            return [(f[0], f[1]) for f in await cur.fetchall()]

    async def detalle_fragmentos(self, ids: list[int]) -> list[dict]:
        async with self.pool.connection() as con:
            cur = await con.execute(
                "SELECT f.id_fragmento, f.id_documento, d.nombre, f.pagina, f.texto FROM asistente.fragmentos f "
                "JOIN asistente.documentos_indexados d USING (id_documento) WHERE f.id_fragmento = ANY(%s)",
                (list(ids),))
            return [{"id_fragmento": f[0], "id_documento": f[1], "documento": f[2], "pagina": f[3], "texto": f[4]}
                    for f in await cur.fetchall()]

    async def sin_vector(self, id_proceso: int, modelo: str, limite: int) -> list[tuple[int, str]]:
        async with self.pool.connection() as con:
            cur = await con.execute(
                "SELECT id_fragmento, texto FROM asistente.fragmentos WHERE id_proceso = %s "
                "AND (embedding IS NULL OR modelo IS DISTINCT FROM %s) ORDER BY id_fragmento LIMIT %s",
                (id_proceso, modelo, limite))
            return [(f[0], f[1]) for f in await cur.fetchall()]

    async def guardar_vectores(self, vectores: list[tuple[int, list[float]]], modelo: str) -> None:
        async with self.pool.connection() as con, con.cursor() as cur:
            await cur.executemany("UPDATE asistente.fragmentos SET embedding = %s, modelo = %s WHERE id_fragmento = %s",
                                  [(v, modelo, id_f) for id_f, v in vectores])
