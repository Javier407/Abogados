"""Texto de los documentos del expediente y fragmentos para Lawy (RAG, paso 1)."""
from app.expediente import (MIME_DOCX, MIME_PDF, SOLAPE, TAMANO_FRAGMENTO, Estado, Pagina, extraer_texto,
                            fragmentar)
from tests.documentos_prueba import docx, pdf

CLAUSULA = ("CLÁUSULA QUINTA. El contratista entregará la obra el 30 de junio de 2025; por cada día de retraso "
            "pagará una multa del uno por mil del valor del contrato.")


def test_lee_cada_pagina_del_pdf_con_tildes():
    e = extraer_texto(pdf("Contrato de obra entre Constructora Altamira y la señora Méndez.", CLAUSULA),
                      MIME_PDF)

    assert e.estado == Estado.INDEXADO
    assert [p.numero for p in e.paginas] == [1, 2]
    assert "señora Méndez" in e.paginas[0].texto
    assert "CLÁUSULA QUINTA" in e.paginas[1].texto and "uno por mil" in e.paginas[1].texto


def test_un_pdf_sin_texto_queda_como_escaneado():
    e = extraer_texto(pdf("", "12"), MIME_PDF)

    assert e.estado == Estado.SIN_TEXTO
    assert "OCR" in e.detalle


def test_un_pdf_danado_no_lanza():
    e = extraer_texto(b"%PDF-1.7\nesto no es un pdf", MIME_PDF)

    assert e.estado in (Estado.ERROR, Estado.SIN_TEXTO)


def test_lee_parrafos_y_tablas_del_word():
    e = extraer_texto(docx("Poder especial, amplio y suficiente para contestar la demanda.",
                           tabla=[["Pretensión", "Valor"], ["Perjuicios", "$410.000.000"]]), MIME_DOCX)

    assert e.estado == Estado.INDEXADO
    assert "contestar la demanda" in e.paginas[0].texto
    assert "Perjuicios | $410.000.000" in e.paginas[0].texto


def test_texto_plano_en_utf8_y_en_windows():
    assert "Términos" in extraer_texto("Términos del proceso verbal de mayor cuantía".encode(), "text/plain")\
        .paginas[0].texto
    assert "Términos" in extraer_texto("Términos del proceso verbal de mayor cuantía".encode("cp1252"),
                                       "text/plain; charset=windows-1252").paginas[0].texto


def test_imagenes_y_excel_no_se_leen_todavia():
    assert extraer_texto(b"\x89PNG", "image/png").estado == Estado.NO_SOPORTADO
    excel = extraer_texto(b"PK", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert excel.estado == Estado.NO_SOPORTADO


def test_los_fragmentos_no_pasan_del_tamano_ni_mezclan_paginas():
    larga = " ".join(f"Hecho {i}. El demandante pagó la cuota número {i} del contrato el día {i} de marzo."
                     for i in range(1, 60))
    fragmentos = fragmentar([Pagina(1, larga), Pagina(2, CLAUSULA)])

    assert len(fragmentos) > 3
    assert all(len(f.texto) <= TAMANO_FRAGMENTO + SOLAPE + 1 for f in fragmentos)
    assert [f.orden for f in fragmentos] == list(range(len(fragmentos)))
    assert fragmentos[-1].pagina == 2 and fragmentos[-1].texto == CLAUSULA
    assert all(f.pagina == 1 for f in fragmentos[:-1])


def test_el_siguiente_fragmento_repite_el_final_del_anterior():
    texto = " ".join(f"Frase número {i} del expediente con algo de contenido." for i in range(40))
    a, b = fragmentar([Pagina(1, texto)])[:2]

    final_de_a = a.texto[-60:].split(" ", 1)[1]
    assert final_de_a in b.texto


def test_no_se_guardan_fragmentos_sin_letras():
    assert fragmentar([Pagina(1, "Página 3 de 10"), Pagina(2, "")]) == []


def test_una_frase_enorme_sin_puntos_tambien_se_parte():
    fragmentos = fragmentar([Pagina(1, "palabra " * 600)])

    assert len(fragmentos) >= 5
    assert all(len(f.texto) <= TAMANO_FRAGMENTO + SOLAPE + 1 for f in fragmentos)
