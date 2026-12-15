"""El índice de documentos de un proceso se mantiene al día comparando con procesos (RAG, paso 1)."""
import pytest
from fastapi.testclient import TestClient

from app.expediente import MIME_PDF, Estado
from app.indice import Indexado, Indexador, ProcesoSinDocumentos
from app.main import crear_app
from tests.documentos_prueba import pdf
from tests.test_asistente import GabineteFalso, ModeloFalso, ProcesosFalso
from app.aplicacion import ServicioAsistente


def doc(id_documento, sha="a" * 64, mime=MIME_PDF, nombre=None, visible=False):
    return {"idDocumento": id_documento, "idProceso": 2, "nombre": nombre or f"doc{id_documento}.pdf",
            "tipoMime": mime, "sha256": sha, "categoria": "PRUEBA", "visibleCliente": visible}


class ProcesosConDocumentos:
    def __init__(self, documentos, archivos):
        self.lista = documentos
        self.archivos = archivos
        self.descargas = []

    async def documentos(self, id_proceso):
        return self.lista if id_proceso == 2 else None

    async def archivo(self, id_proceso, id_documento):
        self.descargas.append(id_documento)
        contenido = self.archivos[id_documento]
        if isinstance(contenido, Exception):
            raise contenido
        return contenido


class IndiceEnMemoria:
    def __init__(self):
        self.docs: dict[int, Indexado] = {}
        self.fragmentos: dict[int, list] = {}

    async def indexados(self, id_proceso):
        return [i for i in self.docs.values() if i.documento.id_proceso == id_proceso]

    async def guardar(self, documento, estado, detalle, fragmentos):
        self.docs[documento.id_documento] = Indexado(documento, estado, len(fragmentos), detalle)
        self.fragmentos[documento.id_documento] = fragmentos

    async def actualizar_datos(self, documento):
        previo = self.docs[documento.id_documento]
        self.docs[documento.id_documento] = Indexado(documento, previo.estado, previo.fragmentos, previo.detalle)

    async def quitar(self, ids):
        for i in ids:
            self.docs.pop(i)
            self.fragmentos.pop(i)


CONTRATO = pdf("Contrato de obra. El contratista entregará la obra el 30 de junio de 2025.",
               "Por cada día de retraso pagará una multa del uno por mil del valor del contrato.")


@pytest.mark.asyncio
async def test_indexa_los_nuevos_y_no_vuelve_a_leer_los_que_no_cambian():
    procesos = ProcesosConDocumentos([doc(1), doc(2, mime="image/jpeg")], {1: CONTRATO, 2: b"\xff\xd8"})
    indice = IndiceEnMemoria()
    indexador = Indexador(procesos, indice)

    primero = await indexador.sincronizar(2)
    segundo = await indexador.sincronizar(2)

    assert (primero.nuevos, primero.sin_cambios) == (2, 0)
    assert indice.docs[1].estado == Estado.INDEXADO and indice.docs[1].fragmentos == 2
    assert [f.pagina for f in indice.fragmentos[1]] == [1, 2]
    assert primero.pendientes == [{"idDocumento": 2, "nombre": "doc2.pdf", "estado": "NO_SOPORTADO",
                                   "detalle": "Es una imagen: necesita reconocimiento de texto (OCR)"}]
    assert (segundo.nuevos, segundo.sin_cambios) == (0, 2)
    assert procesos.descargas == [1, 2]   # la segunda vez no descargó nada


@pytest.mark.asyncio
async def test_relee_el_que_cambio_y_quita_el_borrado():
    procesos = ProcesosConDocumentos([doc(1), doc(2)], {1: CONTRATO, 2: CONTRATO})
    indice = IndiceEnMemoria()
    indexador = Indexador(procesos, indice)
    await indexador.sincronizar(2)

    procesos.lista = [doc(1, sha="b" * 64)]
    resumen = await indexador.sincronizar(2)

    assert (resumen.actualizados, resumen.quitados) == (1, 1)
    assert set(indice.docs) == {1} and 2 not in indice.fragmentos
    assert indice.docs[1].documento.sha256 == "b" * 64


@pytest.mark.asyncio
async def test_un_cambio_de_nombre_o_visibilidad_no_relee_el_archivo():
    procesos = ProcesosConDocumentos([doc(1)], {1: CONTRATO})
    indice = IndiceEnMemoria()
    indexador = Indexador(procesos, indice)
    await indexador.sincronizar(2)

    procesos.lista = [doc(1, nombre="Contrato firmado.pdf", visible=True)]
    await indexador.sincronizar(2)

    assert procesos.descargas == [1]
    assert indice.docs[1].documento.nombre == "Contrato firmado.pdf" and indice.docs[1].documento.visible_cliente


@pytest.mark.asyncio
async def test_un_documento_que_falla_no_frena_los_demas_y_se_reintenta():
    procesos = ProcesosConDocumentos([doc(1), doc(2)], {1: ConnectionError("procesos caído"), 2: CONTRATO})
    indice = IndiceEnMemoria()
    indexador = Indexador(procesos, indice)

    await indexador.sincronizar(2)
    assert indice.docs[1].estado == Estado.ERROR and indice.docs[2].estado == Estado.INDEXADO

    procesos.archivos[1] = CONTRATO
    resumen = await indexador.sincronizar(2)
    assert resumen.actualizados == 1 and indice.docs[1].estado == Estado.INDEXADO


@pytest.mark.asyncio
async def test_un_proceso_que_no_existe():
    with pytest.raises(ProcesoSinDocumentos):
        await Indexador(ProcesosConDocumentos([], {}), IndiceEnMemoria()).sincronizar(99)


def _app(indexador=None):
    servicio = ServicioAsistente(ModeloFalso(), ProcesosFalso(), GabineteFalso())
    return TestClient(crear_app(servicio, indexador=indexador))


def test_api_sincroniza_y_muestra_el_estado():
    indexador = Indexador(ProcesosConDocumentos([doc(1)], {1: CONTRATO}), IndiceEnMemoria())
    with _app(indexador) as c:
        r = c.post("/asistente/procesos/2/indice")
        assert r.status_code == 200
        assert r.json() == {"idProceso": 2, "nuevos": 1, "actualizados": 0, "quitados": 0, "sinCambios": 0,
                            "sinTexto": [], "sinVector": 0}
        estado = c.get("/asistente/procesos/2/indice").json()
        assert estado["documentos"] == [{"idDocumento": 1, "nombre": "doc1.pdf", "estado": "INDEXADO",
                                         "fragmentos": 2, "detalle": ""}]
        assert c.post("/asistente/procesos/99/indice").status_code == 404


def test_api_sin_base_de_datos_avisa_503():
    with _app() as c:
        r = c.post("/asistente/procesos/2/indice")
        assert r.status_code == 503 and "no está configurado" in r.json()["error"]
