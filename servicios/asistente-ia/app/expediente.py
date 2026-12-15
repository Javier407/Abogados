"""Texto de los documentos del expediente, partido en fragmentos para que Lawy busque y cite (RAG, paso 1).

- Se lee texto de PDF (con capa de texto), Word (.docx) y texto plano. Los escaneos sin texto, las imágenes y las
  hojas de cálculo quedan registrados como «sin texto» o «no soportado»: no se inventa nada de ellos.
- Cada fragmento pertenece a una sola página, para poder citar «documento, página».
- El texto del documento es un dato: nunca se trata como instrucción (docs/08-ia-riesgos.md, inyección indirecta).
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from enum import Enum

TAMANO_FRAGMENTO = 800      # caracteres: caben 5 fragmentos y la pregunta en el contexto de 4096 tokens del modelo
SOLAPE = 150                # lo último de un fragmento se repite al empezar el siguiente: no se corta una idea
MAXIMO_PAGINAS = 500
MAXIMO_CARACTERES = 400_000  # por documento (unas 200 páginas de texto corrido)
MINIMO_LETRAS = 20           # fragmentos más cortos (números de página, firmas sueltas) no aportan

MIME_PDF = "application/pdf"
MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TEXTO = ("text/plain", "text/csv")


class Estado(str, Enum):
    INDEXADO = "INDEXADO"
    SIN_TEXTO = "SIN_TEXTO"          # p. ej. un PDF escaneado: necesitaría reconocimiento de texto (OCR)
    NO_SOPORTADO = "NO_SOPORTADO"    # imágenes, Excel, Word antiguo (.doc)
    ERROR = "ERROR"                  # archivo dañado o protegido: se reintenta en la próxima sincronización


@dataclass(frozen=True)
class Pagina:
    numero: int
    texto: str


@dataclass(frozen=True)
class Fragmento:
    pagina: int
    orden: int       # posición dentro del documento, empezando en 0
    texto: str


@dataclass(frozen=True)
class Extraccion:
    estado: Estado
    paginas: list[Pagina] = field(default_factory=list)
    detalle: str = ""


def _limpiar(texto: str) -> str:
    texto = texto.replace("\x00", "").replace("\r", "\n")
    texto = re.sub(r"-\n(?=[a-záéíóúñ])", "", texto)   # palabra cortada al final de la línea
    texto = re.sub(r"[ \t\f\v]+", " ", texto)
    texto = re.sub(r" *\n *", "\n", texto)
    return re.sub(r"\n{3,}", "\n\n", texto).strip()


def _pdf(contenido: bytes) -> Extraccion:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        lector = PdfReader(io.BytesIO(contenido))
        if lector.is_encrypted and not lector.decrypt(""):
            return Extraccion(Estado.ERROR, detalle="El PDF está protegido con contraseña")
        paginas, total, recortado = [], 0, False
        for i, pagina in enumerate(lector.pages, start=1):
            if i > MAXIMO_PAGINAS or total >= MAXIMO_CARACTERES:
                recortado = True
                break
            texto = _limpiar(pagina.extract_text() or "")[: MAXIMO_CARACTERES - total]
            total += len(texto)
            paginas.append(Pagina(i, texto))
    except (PdfReadError, ValueError, KeyError, TypeError) as e:
        return Extraccion(Estado.ERROR, detalle=f"No se pudo leer el PDF ({type(e).__name__})")
    return _resultado(paginas, "un PDF escaneado: necesita reconocimiento de texto (OCR)", recortado)


def _docx(contenido: bytes) -> Extraccion:
    import zipfile

    from docx import Document

    try:
        doc = Document(io.BytesIO(contenido))
    except (zipfile.BadZipFile, KeyError, ValueError) as e:
        return Extraccion(Estado.ERROR, detalle=f"No se pudo leer el Word ({type(e).__name__})")
    partes = [p.text for p in doc.paragraphs]
    for tabla in doc.tables:
        for fila in tabla.rows:
            partes.append(" | ".join(c.text.strip() for c in fila.cells))
    texto = _limpiar("\n".join(partes))
    # Word no guarda páginas: todo el documento cuenta como página 1.
    return _resultado([Pagina(1, texto[:MAXIMO_CARACTERES])], "un Word sin texto", len(texto) > MAXIMO_CARACTERES)


def _texto_plano(contenido: bytes) -> Extraccion:
    for codificacion in ("utf-8-sig", "cp1252"):
        try:
            texto = contenido.decode(codificacion)
            break
        except UnicodeDecodeError:
            continue
    texto = _limpiar(texto)
    return _resultado([Pagina(1, texto[:MAXIMO_CARACTERES])], "un archivo de texto vacío",
                      len(texto) > MAXIMO_CARACTERES)


def _resultado(paginas: list[Pagina], sin_texto: str, recortado: bool) -> Extraccion:
    if not any(len(re.findall(r"[^\W\d_]", p.texto)) >= MINIMO_LETRAS for p in paginas):
        return Extraccion(Estado.SIN_TEXTO, detalle=f"No tiene texto que leer: parece {sin_texto}")
    return Extraccion(Estado.INDEXADO, [p for p in paginas if p.texto],
                      "Solo se leyó la primera parte (documento muy largo)" if recortado else "")


def extraer_texto(contenido: bytes, tipo_mime: str) -> Extraccion:
    """Texto por página. Nunca lanza por un archivo dañado: lo devuelve como ERROR con el motivo."""
    tipo = (tipo_mime or "").split(";")[0].strip().lower()
    if tipo == MIME_PDF:
        return _pdf(contenido)
    if tipo == MIME_DOCX:
        return _docx(contenido)
    if tipo in MIME_TEXTO:
        return _texto_plano(contenido)
    if tipo.startswith("image/"):
        return Extraccion(Estado.NO_SOPORTADO, detalle="Es una imagen: necesita reconocimiento de texto (OCR)")
    return Extraccion(Estado.NO_SOPORTADO, detalle=f"Lawy todavía no lee archivos de tipo {tipo or 'desconocido'}")


def _trozos(texto: str, tamano: int) -> list[str]:
    """Parte en trozos de hasta `tamano` caracteres, cortando en párrafos, frases o espacios (en ese orden)."""
    trozos, actual = [], ""
    for unidad in re.split(r"(?<=\n\n)|(?<=[.;:!?])\s+", texto):
        unidad = unidad.strip()
        while len(unidad) > tamano:   # una frase larguísima: se corta en el último espacio que quepa
            corte = unidad.rfind(" ", 0, tamano)
            corte = corte if corte > tamano // 2 else tamano
            if actual:
                trozos.append(actual)
                actual = ""
            trozos.append(unidad[:corte].strip())
            unidad = unidad[corte:].strip()
        if not unidad:
            continue
        if actual and len(actual) + 1 + len(unidad) > tamano:
            trozos.append(actual)
            actual = unidad
        else:
            actual = f"{actual} {unidad}".strip() if actual else unidad
    if actual:
        trozos.append(actual)
    return trozos


def _cola(texto: str, solape: int) -> str:
    """Lo último del fragmento anterior, empezando en una palabra completa."""
    if len(texto) <= solape:
        return texto
    cola = texto[-solape:]
    espacio = cola.find(" ")
    return cola[espacio + 1:] if 0 <= espacio < solape // 2 else cola


def fragmentar(paginas: list[Pagina], tamano: int = TAMANO_FRAGMENTO, solape: int = SOLAPE) -> list[Fragmento]:
    """Fragmentos de hasta `tamano` + `solape` caracteres; ninguno mezcla dos páginas."""
    fragmentos: list[Fragmento] = []
    for pagina in paginas:
        anterior = ""
        for trozo in _trozos(pagina.texto, tamano):
            texto = f"{_cola(anterior, solape)} {trozo}".strip() if anterior else trozo
            anterior = trozo
            if len(re.findall(r"[^\W\d_]", trozo)) < MINIMO_LETRAS:
                continue
            fragmentos.append(Fragmento(pagina.numero, len(fragmentos), texto))
    return fragmentos
