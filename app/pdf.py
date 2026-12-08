import io

from xhtml2pdf import pisa

from app.templating import templates


def render_pdf(sub, signatures, events, integrity):
    html = templates.get_template("pdf.html").render(sub=sub, signatures=signatures, events=events,
                                                     integrity=integrity)
    out = io.BytesIO()
    status = pisa.CreatePDF(html, dest=out, encoding="utf-8")
    if status.err:
        raise RuntimeError(f"Génération du PDF impossible : xhtml2pdf signale {status.err} erreur(s).")
    return out.getvalue()
