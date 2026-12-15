"""Archivos pequeños hechos a mano para las pruebas del índice (sin depender de archivos binarios en el repo)."""
import io


def pdf(*paginas: str) -> bytes:
    """Un PDF con una línea de texto por página (Helvetica, WinAnsi: admite tildes y eñes)."""
    objetos = ["<< /Type /Catalog /Pages 2 0 R >>", None,
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    hijos = []
    for texto in paginas:
        lineas = [texto[i:i + 90] for i in range(0, len(texto), 90)] or [""]
        ops = "BT /F1 10 Tf 40 780 Td 12 TL " + " ".join(
            "(" + l.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for l in lineas) + " ET"
        flujo = ops.encode("cp1252")
        objetos.append(f"<< /Length {len(flujo)} >>\nstream\n".encode("latin-1") + flujo + b"\nendstream")
        objetos.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] "
                       f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objetos)} 0 R >>")
        hijos.append(f"{len(objetos)} 0 R")
    objetos[1] = f"<< /Type /Pages /Kids [{' '.join(hijos)}] /Count {len(hijos)} >>"
    salida, posiciones = io.BytesIO(), []
    salida.write(b"%PDF-1.4\n")
    for n, obj in enumerate(objetos, start=1):
        posiciones.append(salida.tell())
        cuerpo = obj if isinstance(obj, bytes) else obj.encode("latin-1")
        salida.write(f"{n} 0 obj\n".encode() + cuerpo + b"\nendobj\n")
    inicio = salida.tell()
    salida.write(f"xref\n0 {len(objetos) + 1}\n0000000000 65535 f \n".encode())
    for p in posiciones:
        salida.write(f"{p:010d} 00000 n \n".encode())
    salida.write(f"trailer\n<< /Size {len(objetos) + 1} /Root 1 0 R >>\nstartxref\n{inicio}\n%%EOF\n".encode())
    return salida.getvalue()


def docx(*parrafos: str, tabla: list[list[str]] | None = None) -> bytes:
    from docx import Document

    doc = Document()
    for p in parrafos:
        doc.add_paragraph(p)
    if tabla:
        t = doc.add_table(rows=len(tabla), cols=len(tabla[0]))
        for i, fila in enumerate(tabla):
            for j, celda in enumerate(fila):
                t.cell(i, j).text = celda
    salida = io.BytesIO()
    doc.save(salida)
    return salida.getvalue()
