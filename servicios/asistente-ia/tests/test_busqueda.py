"""Búsqueda en los documentos de un proceso: palabras + significado, fusionadas (RAG, paso 2)."""
import re
import unicodedata

import pytest
from fastapi.testclient import TestClient

from app.aplicacion import ServicioAsistente
from app.busqueda import Buscador, consulta_de_texto, coseno
from app.indice import Indexador
from app.main import crear_app
from tests.documentos_prueba import pdf
from tests.test_asistente import GabineteFalso, ModeloFalso, ProcesosFalso
from tests.test_indice import IndiceEnMemoria, ProcesosConDocumentos, doc

# Conceptos que el modelo falso «entiende»: cada texto se vuelve un vector de cuántos de esos temas toca.
VACIAS = {"que", "pasa", "cual", "dijo", "para", "con", "por", "del", "las", "los", "una", "el", "la", "si", "se"}
TEMAS = {"plazo": ("retraso", "tarde", "demora", "entrega"), "dinero": ("pesos", "multa", "pago", "dinero", "$"),
         "audiencia": ("audiencia", "diligencia"), "perito": ("perito", "dictamen", "grieta", "fisura")}


def _sin_tildes(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if unicodedata.category(c) != "Mn")


class EmbeddingsFalsos:
    nombre = "falso-v1"

    def __init__(self, falla=False):
        self.falla = falla
        self.llamadas = 0

    async def vectorizar(self, textos):
        self.llamadas += 1
        if self.falla:
            raise ConnectionError("Ollama caído")
        # La última dimensión, pequeña y fija, evita vectores en cero: un texto sin temas no se parece a nada.
        return [[sum(_sin_tildes(t).count(p) for p in palabras) * 3.0 for palabras in TEMAS.values()] + [0.1]
                for t in textos]


class RepoBusquedaEnMemoria(IndiceEnMemoria):
    """El índice en memoria más las consultas de búsqueda (palabras sin tildes en vez de tsvector)."""

    def __init__(self):
        super().__init__()
        self.vecs: dict[int, tuple[str, list[float]]] = {}

    def _todos(self, id_proceso):
        for id_doc, frags in self.fragmentos.items():
            d = self.docs[id_doc].documento
            if d.id_proceso == id_proceso:
                for f in frags:
                    yield id_doc * 1000 + f.orden, d, f

    async def buscar_texto(self, id_proceso, consulta, limite):
        # Como el tsvector en español: palabras completas y sin las vacías.
        palabras = {_sin_tildes(p) for p in consulta.split(" | ") if p} - VACIAS
        return [i for i, _, f in self._todos(id_proceso)
                if palabras & set(re.findall(r"\w+", _sin_tildes(f.texto)))][:limite]

    async def vectores(self, id_proceso, modelo):
        ids = {i for i, _, _ in self._todos(id_proceso)}
        return [(i, v) for i, (m, v) in self.vecs.items() if i in ids and m == modelo]

    async def detalle_fragmentos(self, ids):
        return [{"id_fragmento": i, "id_documento": d.id_documento, "documento": d.nombre, "pagina": f.pagina,
                 "texto": f.texto} for i, d, f in self._todos(2) if i in ids]

    async def sin_vector(self, id_proceso, modelo, limite):
        return [(i, f.texto) for i, _, f in self._todos(id_proceso)
                if i not in self.vecs or self.vecs[i][0] != modelo][:limite]

    async def guardar_vectores(self, vectores, modelo):
        for i, v in vectores:
            self.vecs[i] = (modelo, v)


CONTRATO = pdf("CLÁUSULA QUINTA. Por cada día de retraso en la entrega el contratista pagará una multa del uno "
               "por mil del valor del contrato.",
               "El dictamen del perito concluye que las fisuras de la losa vienen del diseño estructural.")
AUTO = pdf("AUTO del 5 de noviembre de 2026. Se fija fecha para la audiencia inicial del artículo 372 del CGP.")


async def _preparar(embeddings):
    repo = RepoBusquedaEnMemoria()
    await Indexador(ProcesosConDocumentos([doc(1, nombre="Contrato.pdf"), doc(2, nombre="Auto.pdf")],
                                          {1: CONTRATO, 2: AUTO}), repo).sincronizar(2)
    buscador = Buscador(repo, embeddings, umbral=0.8)
    assert await buscador.vectorizar_pendientes(2) == 0
    return repo, buscador


def test_la_consulta_de_texto_solo_lleva_palabras():
    assert consulta_de_texto("¿Qué pasa si la obra se entrega tarde?") == "qué | pasa | obra | entrega | tarde"
    assert consulta_de_texto("x' & ! | (drop) <-> :*") == "drop"
    assert consulta_de_texto("¿y?") == ""
    assert consulta_de_texto("radicado 11001-31-03-032") == "radicado | 11001 | -11001 | 032 | -032"


def test_coseno():
    assert coseno([1, 0], [1, 0]) == pytest.approx(1)
    assert coseno([1, 0], [0, 1]) == pytest.approx(0)
    assert coseno([0, 0], [1, 1]) == 0


@pytest.mark.asyncio
async def test_encuentra_por_significado_lo_que_no_dice_con_las_mismas_palabras():
    _, buscador = await _preparar(EmbeddingsFalsos())

    resultados = await buscador.buscar(2, "¿Qué pasa si se demora la obra?", cuantos=2)

    assert resultados[0].documento == "Contrato.pdf" and resultados[0].pagina == 1
    assert "retraso" in resultados[0].texto and resultados[0].similitud > 0.8
    assert not resultados[0].por_texto   # «demora» no aparece en el contrato: lo encontró el significado


@pytest.mark.asyncio
async def test_encuentra_por_palabras_y_cita_la_pagina():
    _, buscador = await _preparar(EmbeddingsFalsos())

    [primero, *_] = await buscador.buscar(2, "artículo 372", cuantos=3)

    assert (primero.documento, primero.pagina, primero.por_texto) == ("Auto.pdf", 1, True)


@pytest.mark.asyncio
async def test_lo_que_aparece_en_las_dos_busquedas_sube():
    _, buscador = await _preparar(EmbeddingsFalsos())

    [primero, *_] = await buscador.buscar(2, "¿Qué dijo el perito en el dictamen?")

    assert primero.pagina == 2 and primero.por_texto and primero.similitud > 0.8


@pytest.mark.asyncio
async def test_si_no_hay_nada_parecido_no_devuelve_nada():
    _, buscador = await _preparar(EmbeddingsFalsos())

    assert await buscador.buscar(2, "¿Cuál es la capital de Francia?") == []


@pytest.mark.asyncio
async def test_sin_modelo_de_vectores_busca_solo_por_palabras():
    repo, _ = await _preparar(EmbeddingsFalsos())
    caido = EmbeddingsFalsos(falla=True)

    resultados = await Buscador(repo, caido).buscar(2, "audiencia inicial")

    assert [r.documento for r in resultados] == ["Auto.pdf"] and resultados[0].similitud is None


@pytest.mark.asyncio
async def test_los_vectores_que_fallan_quedan_pendientes_y_se_recalculan_al_cambiar_de_modelo():
    repo = RepoBusquedaEnMemoria()
    await Indexador(ProcesosConDocumentos([doc(1)], {1: CONTRATO}), repo).sincronizar(2)

    assert await Buscador(repo, EmbeddingsFalsos(falla=True)).vectorizar_pendientes(2) == 2
    assert await Buscador(repo, EmbeddingsFalsos()).vectorizar_pendientes(2) == 0

    otro = EmbeddingsFalsos()
    otro.nombre = "falso-v2"
    assert len(await repo.sin_vector(2, "falso-v2", 100)) == 2
    assert await Buscador(repo, otro).vectorizar_pendientes(2) == 0


@pytest.mark.asyncio
async def test_un_modelo_que_devuelve_menos_vectores_no_se_queda_en_bucle():
    class Corto(EmbeddingsFalsos):
        async def vectorizar(self, textos):
            return (await super().vectorizar(textos))[:-1]

    repo = RepoBusquedaEnMemoria()
    await Indexador(ProcesosConDocumentos([doc(1)], {1: CONTRATO}), repo).sincronizar(2)

    assert await Buscador(repo, Corto()).vectorizar_pendientes(2) == 2


def test_api_busca_y_avisa_si_no_esta_configurada():
    repo = RepoBusquedaEnMemoria()
    servicio = ServicioAsistente(ModeloFalso(), ProcesosFalso(), GabineteFalso())
    app = crear_app(servicio, indexador=Indexador(ProcesosConDocumentos([doc(1, nombre="Contrato.pdf")],
                                                                        {1: CONTRATO}), repo),
                    buscador=Buscador(repo, EmbeddingsFalsos(), umbral=0.8))
    with TestClient(app) as c:
        r = c.post("/asistente/procesos/2/busqueda", json={"pregunta": "¿Y si la entrega llega tarde?"})
        assert r.status_code == 200
        cuerpo = r.json()
        assert cuerpo["sinVector"] == 0
        assert cuerpo["resultados"][0]["documento"] == "Contrato.pdf" and cuerpo["resultados"][0]["pagina"] == 1
        assert c.post("/asistente/procesos/2/busqueda", json={"pregunta": "x"}).status_code == 400

    with TestClient(crear_app(servicio)) as c:
        assert c.post("/asistente/procesos/2/busqueda", json={"pregunta": "algo"}).status_code == 503
