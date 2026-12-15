"""Búsqueda dentro de los documentos de un solo proceso (RAG, paso 2).

Combina dos búsquedas y las fusiona por posición (Reciprocal Rank Fusion):
- por palabras: el índice de texto en español de Postgres (encuentra radicados, nombres, cifras y artículos exactos);
- por significado: el coseno entre el vector de la pregunta y el de cada fragmento (encuentra «se entrega tarde»
  cuando el contrato dice «retraso»).

Un proceso tiene pocos cientos de fragmentos: los vectores se comparan en Python, sin pgvector.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger(__name__)

RRF_K = 60            # constante usual de la fusión por posición
CANDIDATOS = 20       # de cada búsqueda se toman los 20 primeros
# Coseno mínimo para que un fragmento cuente solo por significado. Medido con bge-m3 sobre textos jurídicos
# (2026-12-15): las preguntas con respuesta en el expediente dieron 0,51-0,64 y las ajenas 0,27-0,46.
UMBRAL_SIGNIFICADO = 0.42
LOTE = 16             # fragmentos por llamada al modelo de vectores
MAXIMO_RONDAS = 100   # 100 rondas de 128 fragmentos: un proceso enorme termina en la siguiente sincronización


class ModeloEmbeddings(Protocol):
    nombre: str
    async def vectorizar(self, textos: list[str]) -> list[list[float]]: ...


@dataclass(frozen=True)
class Resultado:
    id_fragmento: int
    id_documento: int
    documento: str
    pagina: int
    texto: str
    similitud: float | None    # coseno con la pregunta (None si no hubo vectores)
    por_texto: bool            # también apareció en la búsqueda por palabras

    def como_dict(self) -> dict:
        return {"idDocumento": self.id_documento, "documento": self.documento, "pagina": self.pagina,
                "texto": self.texto, "similitud": None if self.similitud is None else round(self.similitud, 3),
                "porTexto": self.por_texto}


class RepositorioBusqueda(Protocol):
    async def buscar_texto(self, id_proceso: int, consulta: str, limite: int) -> list[int]: ...
    async def vectores(self, id_proceso: int, modelo: str) -> list[tuple[int, list[float]]]: ...
    async def detalle_fragmentos(self, ids: list[int]) -> list[dict]: ...
    async def sin_vector(self, id_proceso: int, modelo: str, limite: int) -> list[tuple[int, str]]: ...
    async def guardar_vectores(self, vectores: list[tuple[int, list[float]]], modelo: str) -> None: ...


def consulta_de_texto(pregunta: str) -> str:
    """Palabras de la pregunta unidas con O para to_tsquery. Solo letras y números: nada de operadores.

    Postgres guarda los números que siguen a un guion con el guion («11001-31-03-032-…» → 11001, -032, -2024…):
    cada número va también con esa forma, para que un radicado con guiones encuentre su documento."""
    terminos = []
    for p in re.findall(r"[^\W_]{3,}", pregunta or ""):
        terminos.append(p.lower())
        if p.isdigit():
            terminos.append(f"-{p}")
    return " | ".join(dict.fromkeys(terminos))[:500]


def coseno(a: list[float], b: list[float]) -> float:
    prod = sum(x * y for x, y in zip(a, b))
    normas = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return prod / normas if normas else 0.0


class Buscador:
    def __init__(self, repositorio: RepositorioBusqueda, embeddings: ModeloEmbeddings | None,
                 umbral: float = UMBRAL_SIGNIFICADO):
        self.repositorio = repositorio
        self.embeddings = embeddings
        self.umbral = umbral

    async def vectorizar_pendientes(self, id_proceso: int) -> int:
        """Calcula los vectores que faltan (fragmentos nuevos o de otro modelo). Si el modelo falla, quedan para
        la próxima vez y la búsqueda sigue por palabras. Devuelve cuántos quedaron sin vector."""
        if self.embeddings is None:
            return 0
        for _ in range(MAXIMO_RONDAS):
            pendientes = await self.repositorio.sin_vector(id_proceso, self.embeddings.nombre, LOTE * 8)
            if not pendientes:
                return 0
            try:
                for i in range(0, len(pendientes), LOTE):
                    lote = pendientes[i:i + LOTE]
                    vectores = await self.embeddings.vectorizar([texto for _, texto in lote])
                    if len(vectores) != len(lote):
                        raise ValueError(f"el modelo devolvió {len(vectores)} vectores para {len(lote)} textos")
                    await self.repositorio.guardar_vectores([(id_f, v) for (id_f, _), v in zip(lote, vectores)],
                                                            self.embeddings.nombre)
            except Exception as e:   # noqa: BLE001 - sin vectores, Lawy aún busca por palabras
                log.warning("No se pudieron calcular los vectores del proceso %s: %s", id_proceso, type(e).__name__)
                break
        return len(await self.repositorio.sin_vector(id_proceso, self.embeddings.nombre, 10_000))

    async def buscar(self, id_proceso: int, pregunta: str, cuantos: int = 5) -> list[Resultado]:
        por_texto = await self.repositorio.buscar_texto(id_proceso, consulta_de_texto(pregunta), CANDIDATOS)
        similitudes: dict[int, float] = {}
        if self.embeddings is not None:
            try:
                [vector] = await self.embeddings.vectorizar([pregunta])
                similitudes = {id_f: coseno(vector, v)
                               for id_f, v in await self.repositorio.vectores(id_proceso, self.embeddings.nombre)}
            except Exception as e:   # noqa: BLE001
                log.warning("Búsqueda solo por palabras en el proceso %s: %s", id_proceso, type(e).__name__)
        por_significado = sorted((i for i, s in similitudes.items() if s >= self.umbral),
                                 key=lambda i: -similitudes[i])[:CANDIDATOS]

        puntaje: dict[int, float] = {}
        for lista in (por_texto, por_significado):
            for posicion, id_f in enumerate(lista):
                puntaje[id_f] = puntaje.get(id_f, 0.0) + 1 / (RRF_K + posicion + 1)
        elegidos = sorted(puntaje, key=lambda i: -puntaje[i])[:cuantos]
        if not elegidos:
            return []
        datos = {f["id_fragmento"]: f for f in await self.repositorio.detalle_fragmentos(elegidos)}
        en_texto = set(por_texto)
        return [Resultado(i, datos[i]["id_documento"], datos[i]["documento"], datos[i]["pagina"], datos[i]["texto"],
                          similitudes.get(i), i in en_texto)
                for i in elegidos if i in datos]
