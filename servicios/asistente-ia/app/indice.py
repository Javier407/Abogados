"""Caso de uso: mantener al día el índice de los documentos de un proceso (RAG, paso 1).

sincronizar(id_proceso) compara los documentos que tiene procesos con lo ya indexado (por SHA-256):
lee los nuevos o cambiados, quita los borrados y reintenta los que fallaron. Se llama antes de responder una
pregunta sobre el caso, o a mano desde la API; no hace falta un evento por cada subida.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Protocol

from .expediente import Estado, Extraccion, Fragmento, extraer_texto, fragmentar

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentoExpediente:
    """Lo que procesos dice de un documento (sin el contenido)."""
    id_documento: int
    id_proceso: int
    nombre: str
    tipo_mime: str
    sha256: str
    categoria: str
    visible_cliente: bool

    @staticmethod
    def de(d: dict) -> "DocumentoExpediente":
        return DocumentoExpediente(int(d["idDocumento"]), int(d["idProceso"]), d.get("nombre") or "documento",
                                   d.get("tipoMime") or "", d.get("sha256") or "", d.get("categoria") or "OTRO",
                                   bool(d.get("visibleCliente")))


@dataclass(frozen=True)
class Indexado:
    """Lo que el índice ya tiene de un documento."""
    documento: DocumentoExpediente
    estado: Estado
    fragmentos: int
    detalle: str = ""


@dataclass
class Resumen:
    id_proceso: int
    nuevos: int = 0
    actualizados: int = 0
    quitados: int = 0
    sin_cambios: int = 0
    pendientes: list[dict] = field(default_factory=list)   # los que no quedaron con texto, y por qué

    def como_dict(self) -> dict:
        return {"idProceso": self.id_proceso, "nuevos": self.nuevos, "actualizados": self.actualizados,
                "quitados": self.quitados, "sinCambios": self.sin_cambios, "sinTexto": self.pendientes}


class DocumentosProcesos(Protocol):
    async def documentos(self, id_proceso: int) -> list[dict] | None: ...   # None: el proceso no existe
    async def archivo(self, id_proceso: int, id_documento: int) -> bytes: ...


class RepositorioIndice(Protocol):
    async def indexados(self, id_proceso: int) -> list[Indexado]: ...
    async def guardar(self, documento: DocumentoExpediente, estado: Estado, detalle: str,
                      fragmentos: list[Fragmento]) -> None: ...
    async def actualizar_datos(self, documento: DocumentoExpediente) -> None: ...
    async def quitar(self, ids_documento: list[int]) -> None: ...


class ProcesoSinDocumentos(LookupError):
    """El proceso no existe en procesos."""


class Indexador:
    def __init__(self, procesos: DocumentosProcesos, repositorio: RepositorioIndice):
        self.procesos = procesos
        self.repositorio = repositorio
        # Dos sincronizaciones del mismo proceso a la vez leerían dos veces los mismos archivos.
        self._candados: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def estado(self, id_proceso: int) -> list[dict]:
        return [{"idDocumento": i.documento.id_documento, "nombre": i.documento.nombre, "estado": i.estado.value,
                 "fragmentos": i.fragmentos, "detalle": i.detalle}
                for i in await self.repositorio.indexados(id_proceso)]

    async def sincronizar(self, id_proceso: int) -> Resumen:
        async with self._candados[id_proceso]:
            return await self._sincronizar(id_proceso)

    async def _sincronizar(self, id_proceso: int) -> Resumen:
        listado = await self.procesos.documentos(id_proceso)
        if listado is None:
            raise ProcesoSinDocumentos(f"No existe el proceso {id_proceso}")
        actuales = {d.id_documento: d for d in map(DocumentoExpediente.de, listado)}
        previos = {i.documento.id_documento: i for i in await self.repositorio.indexados(id_proceso)}
        resumen = Resumen(id_proceso)

        quitados = [i for i in previos if i not in actuales]
        if quitados:
            await self.repositorio.quitar(quitados)
            resumen.quitados = len(quitados)

        for doc in actuales.values():
            previo = previos.get(doc.id_documento)
            if previo and previo.documento.sha256 == doc.sha256 and previo.estado != Estado.ERROR:
                if previo.documento != doc:   # cambió el nombre, la categoría o si lo ve el cliente
                    await self.repositorio.actualizar_datos(doc)
                resumen.sin_cambios += 1
                if previo.estado != Estado.INDEXADO:
                    resumen.pendientes.append(self._pendiente(doc, previo.estado, previo.detalle))
                continue
            extraccion = await self._leer(doc)
            fragmentos = fragmentar(extraccion.paginas) if extraccion.estado == Estado.INDEXADO else []
            await self.repositorio.guardar(doc, extraccion.estado, extraccion.detalle, fragmentos)
            if previo:
                resumen.actualizados += 1
            else:
                resumen.nuevos += 1
            if extraccion.estado != Estado.INDEXADO:
                resumen.pendientes.append(self._pendiente(doc, extraccion.estado, extraccion.detalle))
            log.info("Documento %s del proceso %s: %s, %s fragmentos", doc.id_documento, id_proceso,
                     extraccion.estado.value, len(fragmentos))
        return resumen

    async def _leer(self, doc: DocumentoExpediente) -> Extraccion:
        try:
            contenido = await self.procesos.archivo(doc.id_proceso, doc.id_documento)
        except Exception as e:   # noqa: BLE001 - un documento que no baja no detiene a los demás
            log.warning("No se pudo descargar el documento %s: %s", doc.id_documento, type(e).__name__)
            return Extraccion(Estado.ERROR, detalle="No se pudo descargar el archivo; se reintentará")
        # Leer un PDF ocupa la CPU: se hace en otro hilo para no frenar las demás peticiones.
        try:
            return await asyncio.to_thread(extraer_texto, contenido, doc.tipo_mime)
        except Exception as e:   # noqa: BLE001 - un archivo raro no debe tumbar la sincronización
            log.exception("Falló la lectura del documento %s", doc.id_documento)
            return Extraccion(Estado.ERROR, detalle=f"No se pudo leer el archivo ({type(e).__name__})")

    @staticmethod
    def _pendiente(doc: DocumentoExpediente, estado: Estado, detalle: str) -> dict:
        return {"idDocumento": doc.id_documento, "nombre": doc.nombre, "estado": estado.value, "detalle": detalle}
