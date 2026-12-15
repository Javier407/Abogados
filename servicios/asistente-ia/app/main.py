"""API del servicio asistente-ia. Contrato: docs/contratos/asistente.openapi.yaml."""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .aplicacion import LimiteBorradores, ProcesoNoEncontrado, ServicioAsistente
from .busqueda import Buscador
from .indice import Indexador, ProcesoSinDocumentos
from .seguridad import MiddlewareToken, TokenServicio, VerificadorTokens
from .dominio import SolicitudInvalida, TipoBorrador

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


class PedidoBorrador(BaseModel):
    idProceso: int = Field(..., gt=0)
    tipo: TipoBorrador
    instrucciones: str = Field("", max_length=800)
    idProvidencia: int | None = Field(None, gt=0)    # solo RECURSO: la providencia que se recurre


class PedidoBusqueda(BaseModel):
    pregunta: str = Field(..., min_length=3, max_length=500)
    cuantos: int = Field(5, ge=1, le=10)


def crear_app(servicio: ServicioAsistente | None = None, verificador: VerificadorTokens | None = None,
              limite: LimiteBorradores | None = None, indexador: Indexador | None = None,
              buscador: Buscador | None = None) -> FastAPI:
    limite = limite or LimiteBorradores(int(os.environ.get("BORRADORES_POR_USUARIO", "5")))

    @asynccontextmanager
    async def ciclo_de_vida(app: FastAPI):
        pool = None
        app.state.indexador = indexador
        app.state.buscador = buscador
        if servicio is None:
            from .infraestructura import (ClienteGabinete, ClienteProcesos, EmbeddingsOllama, ModeloOllama,
                                          RepositorioIndicePostgres)
            e = os.environ.get
            token = TokenServicio.desde_entorno("asistente-ia")
            procesos = ClienteProcesos(e("PROCESOS_URL", "http://localhost:8082"), token)
            app.state.servicio = ServicioAsistente(
                ModeloOllama(e("OLLAMA_URL", "http://localhost:11434"), e("MODELO", "qwen2.5:3b"),
                             max_tokens=int(e("MAX_TOKENS", "1500"))),
                procesos,
                ClienteGabinete(e("GABINETE_URL", "http://localhost:8081"), token))
            # Índice de documentos para Lawy (RAG). Sin DB_URL el servicio sigue redactando borradores.
            if e("DB_URL"):
                from psycopg_pool import AsyncConnectionPool
                pool = AsyncConnectionPool(e("DB_URL"), min_size=1, max_size=3, open=False)
                await pool.open()
                repo = RepositorioIndicePostgres(pool)
                app.state.indexador = Indexador(procesos, repo)
                # Vectores de significado; MODELO_EMBEDDINGS vacío = búsqueda solo por palabras.
                modelo_vectores = e("MODELO_EMBEDDINGS", "bge-m3")
                app.state.buscador = Buscador(
                    repo, EmbeddingsOllama(e("OLLAMA_URL", "http://localhost:11434"), modelo_vectores)
                    if modelo_vectores else None)
        else:
            app.state.servicio = servicio
        yield
        if pool is not None:
            await pool.close()

    app = FastAPI(title="Servicio asistente-ia", version="0.1.0", lifespan=ciclo_de_vida)
    # F9: cada petición trae un token válido (también verificado aquí, no solo en el gateway). En las pruebas
    # con dobles no se verifica, salvo que se pase un verificador.
    if servicio is None or verificador is not None:
        app.add_middleware(MiddlewareToken, verificador=verificador or VerificadorTokens.desde_entorno())

    def srv(request: Request) -> ServicioAsistente:
        return request.app.state.servicio

    @app.get("/salud")
    async def salud():
        return {"estado": "ok"}

    @app.get("/asistente/estado")
    async def estado(request: Request):
        return await srv(request).estado()

    @app.post("/asistente/borradores")
    async def borrador(request: Request, pedido: PedidoBorrador):
        """Redacta por partes (Server-Sent Events). Los errores del pedido llegan antes, como JSON normal."""
        s = srv(request)
        usuario = request.headers.get("x-usuario-id")   # el middleware la reescribe desde el token
        if not limite.permitir(usuario):
            raise HTTPException(429, "Pidió demasiados borradores seguidos; espere unos minutos e intente de nuevo.")
        caso = await s.preparar(pedido.tipo, pedido.idProceso, pedido.instrucciones, pedido.idProvidencia)

        async def eventos():
            async for ev in s.redactar(pedido.tipo, caso, pedido.instrucciones, usuario):
                if await request.is_disconnected():
                    break
                yield f"event: {ev['evento']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"

        return StreamingResponse(eventos(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def indice(request: Request) -> Indexador:
        if request.app.state.indexador is None:
            raise HTTPException(503, "El índice de documentos no está configurado en este servidor")
        return request.app.state.indexador

    async def al_dia(request: Request, id_proceso: int) -> dict:
        """Sincroniza el índice con procesos y calcula los vectores que falten."""
        resumen = (await indice(request).sincronizar(id_proceso)).como_dict()
        b = request.app.state.buscador
        resumen["sinVector"] = await b.vectorizar_pendientes(id_proceso) if b is not None else 0
        return resumen

    @app.get("/asistente/procesos/{id_proceso}/indice")
    async def estado_indice(request: Request, id_proceso: int):
        """Qué documentos del proceso ya puede leer Lawy, y los que no (con el motivo)."""
        return {"idProceso": id_proceso, "documentos": await indice(request).estado(id_proceso)}

    @app.post("/asistente/procesos/{id_proceso}/indice")
    async def sincronizar_indice(request: Request, id_proceso: int):
        """Lee los documentos nuevos o cambiados del proceso y quita los borrados."""
        return await al_dia(request, id_proceso)

    @app.post("/asistente/procesos/{id_proceso}/busqueda")
    async def buscar(request: Request, id_proceso: int, pedido: PedidoBusqueda):
        """Los fragmentos del expediente más cercanos a la pregunta, con documento y página (sin modelo de lenguaje)."""
        b = request.app.state.buscador
        if b is None:
            raise HTTPException(503, "La búsqueda en documentos no está configurada en este servidor")
        resumen = await al_dia(request, id_proceso)
        resultados = await b.buscar(id_proceso, pedido.pregunta, pedido.cuantos)
        return {"idProceso": id_proceso, "resultados": [r.como_dict() for r in resultados],
                "sinVector": resumen["sinVector"]}

    @app.exception_handler(ProcesoSinDocumentos)
    async def sin_documentos(request: Request, exc: ProcesoSinDocumentos):
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(ProcesoNoEncontrado)
    async def no_encontrado(request: Request, exc: ProcesoNoEncontrado):
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(SolicitudInvalida)
    async def invalida(request: Request, exc: SolicitudInvalida):
        return JSONResponse({"error": str(exc)}, status_code=422)

    @app.exception_handler(HTTPException)
    async def error_http(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def error_validacion(request: Request, exc: RequestValidationError):
        campos = {str(err["loc"][-1]): err["msg"] for err in exc.errors()}
        return JSONResponse({"error": "Hay datos inválidos en la petición", "campos": campos}, status_code=400)

    return app


app = crear_app()
