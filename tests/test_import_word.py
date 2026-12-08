import io
import json
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from app import analyse, db
from app.contract import CHECK_ROLE_INCONNU, validate_contract

RH10 = Path(__file__).resolve().parent.parent / "docs" / "rh10_exemple.json"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" Target="word/document.xml" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/></Relationships>'
)


def docx(*paragraphs):
    body = "".join(f'<w:p><w:r><w:t xml:space="preserve">{escape(p)}</w:t></w:r></w:p>' for p in paragraphs)
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("[Content_Types].xml", _TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/document.xml", document)
    return out.getvalue()


def fake_llm(monkeypatch, texte, fin="stop"):
    calls = []

    def appeler(html, roles):
        calls.append((html, roles))
        return texte, fin

    monkeypatch.setattr(analyse, "appeler_llm", appeler)
    return calls


def count(table):
    with db.connect() as conn:
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]


def test_conversion_du_word():
    html = analyse.docx_vers_html(docx("Rh9 – Demande de formation", "Dispositif : ☐ CPF      ☐ Autre"))
    assert "Rh9 – Demande de formation" in html and "☐ CPF ☐ Autre" in html
    for data, attendu in [
        (b"", "vide"),
        (b"%PDF-1.4", "pas un Word .docx"),
        (b"PK\x03\x04pas une archive", "illisible"),
        (docx("   "), "aucun texte"),
        (docx("x" * (analyse.TAILLE_MAX_DOCUMENT + 1)), "trop long"),
    ]:
        with pytest.raises(analyse.AnalyseError) as e:
            analyse.docx_vers_html(data)
        assert attendu in e.value.errors[0]


def test_normalisation_de_la_reponse_du_llm():
    brut = {"title": "Demande [IMG] [IMG]", "fields": [
        {"key": "Date demande", "label": "Date de la demande :", "type": "date", "required": "oui"},
        {"key": "remplacement", "label": "Remplacement", "type": "boolean", "required": True},
        {"key": "remplace_nom", "label": "Nom", "type": "text", "required": True,
         "visible_if": {"field": "remplacement", "op": "eq", "value": "oui"}},
        {"key": "note", "label": "Note", "type": "radio", "required": True,
         "choices": [{"value": 1, "label": "Un"}, {"value": 2, "label": "Deux"}]},
        {"key": "detail", "label": "Détail", "type": "long_text", "required": False,
         "visible_if": {"field": "note", "op": "eq", "value": 2}},
        {"key": "inconnu", "label": "Cond", "type": "short_text", "required": False,
         "visible_if": {"field": "absent", "op": "eq", "value": True}},
        {"key": "grille", "label": "Grille", "type": "table", "options": {
            "columns": [{"label": "Actuelle", "type": "amount"}, {"key": "c", "label": "Multi", "type": "multiple_choice"}],
            "rows": ["Fixe", "Variable"]}},
        {"label": "Sans type", "required": True},
        "pas un objet",
    ], "signers": [{"role": "drh"}, {"role": "Directeur"}, {"role": "DRH"}, {"role": "Salarié"}, "DAF"],
        "ignored": ["Logo"]}

    contract = analyse.normaliser(brut, "rh.docx", {"DRH", "DAF"})
    assert validate_contract(contract) == []
    [form] = contract["forms"]
    fields = {f["key"]: f for f in form["fields"]}
    assert form["title"] == "Demande"
    assert fields["date_demande"]["label"] == "Date de la demande" and fields["date_demande"]["required"] is True
    assert fields["remplacement"]["type"] == "yes_no"
    assert fields["remplace_nom"]["visible_if"]["value"] is True
    assert fields["note"]["options"]["choices"][0]["value"] == "1" and fields["detail"]["visible_if"]["value"] == "2"
    assert "visible_if" not in fields["inconnu"] and "Condition" in fields["inconnu"]["check"]
    grille = fields["grille"]
    assert grille["required"] is False and "obligatoire" in grille["check"] and "Multi" in grille["check"]
    assert [r["key"] for r in grille["options"]["rows"]] == ["fixe", "variable"]
    assert grille["options"]["columns"][1]["type"] == "short_text"
    assert form["signers"] == [{"role": "DRH"}, {"role": "Directeur", "check": CHECK_ROLE_INCONNU}, {"role": "DAF"}]
    ignored = [i["text"] for i in form["ignored"]]
    assert ignored == ["Logo", "Sans type", "Signature : Salarié"]
    assert any("Sans type" in n for n in form["notes"]) and analyse.NOTE_SIGNATAIRES in form["notes"]

    with pytest.raises(analyse.AnalyseError):
        analyse.normaliser({"forms": [{"title": "Vide", "fields": []}]}, "rh.docx", {"DRH"})


def test_import_word_puis_revue_rh(client, monkeypatch):
    calls = fake_llm(monkeypatch, "```json\n" + RH10.read_text(encoding="utf-8") + "\n```")
    word = docx("Rh9 – Demande de Formation", "NOM/Prénom :")
    res = client.post("/templates/import-docx", files={"file": ("Rh10 - Demande de formation.docx", word, DOCX_MIME)})
    assert res.status_code == 201, res.text
    rh9, rh10 = res.json()["template_ids"]
    [(html, roles)] = calls
    assert "NOM/Prénom" in html and roles == {"DRH", "DAF"}

    assert count("source_documents") == 1
    res = client.get(f"/rh/templates/{rh10}/source")
    assert res.status_code == 200 and res.content == word
    assert "utf-8''Rh10%20-%20Demande%20de%20formation.docx" in res.headers["content-disposition"]
    assert f"/rh/templates/{rh9}/source" in client.get("/rh").text

    page = client.get(f"/rh/templates/{rh9}").text
    assert "Ajouter au référentiel" in page and "Vérifié" in page
    res = client.post(f"/rh/templates/{rh9}/publish")
    assert res.status_code == 422 and "point(s) à vérifier" in res.text

    url = f"/rh/templates/{rh9}/role-holders"
    res = client.post(url, data={"role": "Directeur", "name": "Jean Dupont", "email": "pas-un-email"})
    assert res.status_code == 422 and "adresse e-mail valide" in res.text
    res = client.post(url, data={"role": "Directeur", "name": "Jean Dupont", "email": "directeur@example.com"})
    assert res.status_code == 200 and "Jean Dupont" in res.text
    res = client.post(url, data={"role": "Directeur", "name": "Autre", "email": "autre@example.com"})
    assert res.status_code == 422 and "déjà dans le référentiel" in res.text

    edit = f"/rh/templates/{rh9}/edit"
    assert client.post(edit, data={"action": "remove_signer", "index": "0"}).status_code == 200
    res = client.post(edit, data={"action": "confirm_note", "index": "0"})
    assert res.status_code == 200 and "Points déjà vérifiés (2)" in res.text
    assert client.post(edit, data={"action": "confirm_note", "index": "0"}).status_code == 422
    assert client.post(edit, data={"action": "set_validator", "role": "DRH"}).status_code == 200
    res = client.post(f"/rh/templates/{rh9}/publish")
    assert res.status_code == 200 and "Publié" in res.text
    with db.connect() as conn:
        [d] = conn.execute("SELECT definition FROM templates WHERE id = %s", (rh9,)).fetchall()
    assert [s["role"] for s in d["definition"]["signers"]] == ["Directeur", "DRH", "DAF"]
    assert {r["label"] for r in d["definition"]["reviewed"]} == {"Signataire Directeur", "Formulaire"}


def test_import_word_refuse_sans_rien_enregistrer(client, monkeypatch):
    word = docx("Formulaire")
    post = lambda name, data=word: client.post("/templates/import-docx", files={"file": (name, data, DOCX_MIME)})

    res = post("ancien.doc")
    assert res.status_code == 422 and "seuls les fichiers Word .docx" in res.json()["errors"][0]
    res = post("abime.docx", b"PK\x03\x04abime")
    assert res.status_code == 422 and "illisible" in res.json()["errors"][0]

    monkeypatch.delenv("SCW_SECRET_KEY", raising=False)
    monkeypatch.setattr(analyse, "_client", None)
    res = post("rh.docx")
    assert res.status_code == 422 and "SCW_SECRET_KEY" in res.json()["errors"][0]

    fake_llm(monkeypatch, "Voici le formulaire : {")
    assert "JSON lisible" in post("rh.docx").json()["errors"][0]
    fake_llm(monkeypatch, '{"forms": [{"title": "Coupé", "fields": [', "length")
    assert "coupée" in post("rh.docx").json()["errors"][0]
    fake_llm(monkeypatch, json.dumps({"forms": []}))
    assert post("rh.docx").status_code == 422

    assert count("templates") == count("source_documents") == 0
