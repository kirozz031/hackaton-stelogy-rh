import hashlib
import io
import json
from pathlib import Path

from pypdf import PdfReader

from app import db

EXAMPLE = Path(__file__).resolve().parent.parent / "docs" / "rh1_exemple.json"

ANSWERS = {
    "date_demande": "2026-12-07",
    "intitule_poste": "Développeur",
    "service": "R&D",
    "manager": "Alice Martin",
    "localisation_poste": "Lyon",
    "creation_poste": True,
    "remplacement": False,
    "remplace_nom": "Masqué, ne doit pas être enregistré",
    "nature_contrat": "cdd",
    "duree_contrat": "6 mois",
    "date_integration": "2027-01-04",
    "statut": "cadre",
    "detail_missions": "Développer le site.",
    "niveau_etudes": "Bac+5",
    "annees_experience": 4,
    "salaire_fixe": 45000,
    "nom_demandeur": "Alice Martin",
}


def query(sql, params=()):
    with db.connect() as conn:
        return conn.execute(sql, params).fetchall()


def publish_example(client):
    res = client.post("/templates/import", content=EXAMPLE.read_bytes(), headers={"Content-Type": "application/json"})
    assert res.status_code == 201, res.text
    [template_id] = res.json()["template_ids"]
    res = client.post(f"/rh/templates/{template_id}/publish")
    assert res.status_code == 422 and "Directeur" in res.text
    res = client.post(f"/rh/templates/{template_id}/edit", data={"action": "remove_signer", "index": "0"})
    assert res.status_code == 200, res.text
    res = client.post(f"/rh/templates/{template_id}/publish")
    assert res.status_code == 422 and "2 point(s) à vérifier" in res.text
    for key in ("annees_experience", "salaire_variable"):
        res = client.post(f"/rh/templates/{template_id}/edit", data={"action": "confirm_field", "key": key})
        assert res.status_code == 200 and "Points déjà vérifiés" in res.text, res.text
    res = client.post(f"/rh/templates/{template_id}/publish")
    assert res.status_code == 422 and "Choisissez qui valide" in res.text
    res = client.post(f"/rh/templates/{template_id}/edit", data={"action": "set_validator", "role": "Inconnu"})
    assert res.status_code == 422
    res = client.post(f"/rh/templates/{template_id}/edit", data={"action": "set_validator", "role": "DRH"})
    assert res.status_code == 200, res.text
    res = client.post(f"/rh/templates/{template_id}/publish")
    assert res.status_code == 200 and "Publié" in res.text
    return template_id


def submit(client, template_id, answers=ANSWERS, requester="Alice Martin", email="alice@example.com"):
    return client.post(
        f"/forms/{template_id}/submit",
        data={"requester_name": requester, "requester_email": email, "answers": json.dumps(answers)},
    )


def decide(client, invitation, decision="approve", reason=""):
    return client.post(f"/sign/{invitation.token}", data={"decision": decision, "reason": reason},
                       follow_redirects=False)


def approve_all(client):
    done = 0
    while done < len(client.sent):
        assert decide(client, client.sent[done]).headers["location"].endswith("?ok=1")
        done += 1


def steps(submission_id):
    return [
        (s["kind"], s["role"], s["invited"])
        for s in query("SELECT kind, role, token_hash IS NOT NULL AS invited FROM signatures "
                       "WHERE submission_id = %s ORDER BY position", (submission_id,))
    ]


def status(submission_id):
    return query("SELECT status FROM submissions WHERE id = %s", (submission_id,))[0]["status"]


def submitted(res):
    assert res.status_code == 200, res.text
    return res.json()["redirect"].rsplit("/", 1)[1]


def pdf_text(content):
    return " ".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages).replace("\xa0", " ")


def test_import_refuse_un_json_invalide_sans_rien_inserer(client):
    contract = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    fields = contract["forms"][0]["fields"]
    fields[1]["key"] = "date_demande"
    fields[7]["visible_if"]["field"] = "champ_inconnu"
    fields[10]["visible_if"]["value"] = ["cdd", "freelance"]
    fields[12]["options"]["choices"] = []
    res = client.post("/templates/import", json=contract)
    assert res.status_code == 422
    errors = "\n".join(res.json()["errors"])
    for expected in ["« date_demande » en double", "champ_inconnu", "freelance", "« statut » : options.choices"]:
        assert expected in errors
    assert query("SELECT count(*) AS n FROM templates")[0]["n"] == 0


def test_parcours_complet(client):
    template_id = publish_example(client)
    assert "Formulaire interne de demande de recrutement" in client.get("/forms").text

    res = submit(client, template_id, {"remplacement": True, "nature_contrat": "cdi"}, requester=" ", email="x")
    assert res.status_code == 422
    errors = res.json()["errors"]
    assert {"remplace_nom", "remplace_salaire_annuel", "requester_name", "requester_email", "date_demande"} <= errors.keys()
    assert "duree_contrat" not in errors

    submission_id = submitted(submit(client, template_id))
    [sub] = query("SELECT status, answers, requester_email FROM submissions WHERE id = %s", (submission_id,))
    assert sub["status"] == "pending_validation" and sub["requester_email"] == "alice@example.com"
    assert "remplace_nom" not in sub["answers"]
    assert sub["answers"]["duree_contrat"] == "6 mois"

    assert steps(submission_id) == [("validation", "DRH", True), ("signature", "DRH", False), ("signature", "DAF", False)]
    [validation] = client.sent
    assert validation.kind == "validation" and validation.signer_email == "drh@example.com"
    [row] = query("SELECT token_hash, sent_at FROM signatures WHERE position = 1")
    assert bytes(row["token_hash"]) == hashlib.sha256(validation.token.encode()).digest() and row["sent_at"]
    assert "En attente de validation" in client.get(f"/submissions/{submission_id}").text

    res = client.get(f"/sign/{validation.token}")
    assert res.status_code == 200 and "Valider" in res.text and "Refuser" in res.text
    assert res.headers["cache-control"] == "no-store"
    assert not client.post(f"/sign/{validation.token}", follow_redirects=False).headers["location"].endswith("?ok=1")
    assert query("SELECT count(*) AS n FROM signatures WHERE signed_at IS NOT NULL")[0]["n"] == 0

    first, second = decide(client, validation), decide(client, validation)
    assert first.headers["location"].endswith("?ok=1") and not second.headers["location"].endswith("?ok=1")
    assert status(submission_id) == "pending_signature"
    assert steps(submission_id)[1:] == [("signature", "DRH", True), ("signature", "DAF", False)]
    assert [inv.kind for inv in client.sent] == ["validation", "signature"]
    assert "Vous avez validé ce formulaire" in client.get(f"/sign/{validation.token}").text

    drh = client.sent[1]
    assert drh.role == "DRH" and drh.token != validation.token
    first, second = decide(client, drh), decide(client, drh)
    assert first.headers["location"].endswith("?ok=1") and not second.headers["location"].endswith("?ok=1")
    assert len(client.sent) == 3 and client.sent[2].role == "DAF"
    assert status(submission_id) == "pending_signature"
    assert client.get(f"/submissions/{submission_id}/pdf").status_code == 409
    assert "Étape en cours : DAF" in client.get(f"/submissions/{submission_id}").text

    decide(client, client.sent[2])
    assert status(submission_id) == "signed"
    [notice] = client.notices
    assert (notice.event, notice.email) == ("signed", "alice@example.com")
    res = client.get(f"/submissions/{submission_id}/pdf")
    assert res.status_code == 200 and res.headers["content-type"] == "application/pdf"
    text = pdf_text(res.content)
    for expected in ["Formulaire interne de demande de recrutement", "07/12/2026", "Oui", "Non", "CDD", "Cadre",
                     "45 000,00 €", "Franck FANGUEIRO", "Christophe MAISONNEUVE", "DAF", "Validation"]:
        assert expected in text, expected
    assert "Masqué" not in text and "cdd" not in text


def test_refus_de_validation(client):
    template_id = publish_example(client)
    submission_id = submitted(submit(client, template_id))
    [validation] = client.sent

    res = decide(client, validation, "refuse", "Budget non prévu\ncette année")
    assert res.headers["location"].endswith("?ok=1")
    assert status(submission_id) == "validation_refused"
    assert len(client.sent) == 1 and [s[2] for s in steps(submission_id)] == [True, False, False]
    [notice] = client.notices
    assert (notice.event, notice.reason) == ("validation_refused", "Budget non prévu cette année")
    assert not decide(client, validation).headers["location"].endswith("?ok=1")
    assert status(submission_id) == "validation_refused"
    page = client.get(f"/submissions/{submission_id}").text
    assert "Formulaire refusé par DRH" in page and "Budget non prévu cette année" in page
    assert "Vous avez refusé ce dossier" in client.get(f"/sign/{validation.token}").text


def test_refus_de_signature(client):
    template_id = publish_example(client)
    submission_id = submitted(submit(client, template_id))
    decide(client, client.sent[0])
    drh = client.sent[1]

    assert decide(client, drh, "refuse").headers["location"].endswith("?ok=1")
    assert status(submission_id) == "signature_refused"
    assert len(client.sent) == 2 and steps(submission_id)[2] == ("signature", "DAF", False)
    [notice] = client.notices
    assert (notice.event, notice.role, notice.reason) == ("signature_refused", "DRH", "")
    assert not decide(client, drh).headers["location"].endswith("?ok=1")
    assert client.get(f"/submissions/{submission_id}/pdf").status_code == 409
    page = client.get(f"/submissions/{submission_id}").text
    assert "Signature refusée par DRH" in page and "Non sollicité" in page


def test_lien_expire_ou_invalide(client):
    template_id = publish_example(client)
    assert submit(client, template_id).status_code == 200
    validation = client.sent[0]
    with db.connect() as conn:
        conn.execute("UPDATE signatures SET expires_at = now() - interval '1 minute' WHERE token_hash IS NOT NULL")
    assert decide(client, validation).headers["location"] == f"/sign/{validation.token}"
    res = client.get(f"/sign/{validation.token}")
    assert res.status_code == 410 and "expiré" in res.text
    assert query("SELECT count(*) AS n FROM signatures WHERE signed_at IS NOT NULL")[0]["n"] == 0
    res = client.get("/sign/" + "A" * 43)
    assert res.status_code == 404 and "pas valide" in res.text


def test_tableau_et_piece_jointe(client):
    contract = {
        "source_filename": "test.docx",
        "forms": [{
            "title": "Demande de formation",
            "fields": [
                {"key": "intitule", "label": "Intitulé de la formation", "type": "short_text", "required": True},
                {"key": "programme", "label": "Programme", "type": "attachment", "required": True},
                {"key": "remuneration", "label": "Rémunération", "type": "table", "required": False, "options": {
                    "columns": [{"key": "actuelle", "label": "Actuelle", "type": "amount"},
                                {"key": "souhaitee", "label": "Souhaitée", "type": "amount"}],
                    "rows": [{"key": "fixe", "label": "Fixe"}, {"key": "variable", "label": "Variable"}],
                }},
            ],
            "signers": [{"role": "DRH"}],
            "validator": "DAF",
            "ignored": [],
        }],
    }
    [template_id] = client.post("/templates/import", json=contract).json()["template_ids"]
    assert client.post(f"/rh/templates/{template_id}/publish").status_code == 200
    answers = {"intitule": "Python avancé", "remuneration": [{"actuelle": 40000, "souhaitee": 45000},
                                                             {"actuelle": None, "souhaitee": None}]}
    data = {"requester_name": "Bob", "requester_email": "bob@example.com", "answers": json.dumps(answers)}

    res = client.post(f"/forms/{template_id}/submit", data=data)
    assert res.status_code == 422 and "programme" in res.json()["errors"]
    for name, content, expected in [("script.html", b"<script>", "Format non accepté"),
                                    ("faux.pdf", b"MZ\x90\x00exe", "ne correspond pas")]:
        res = client.post(f"/forms/{template_id}/submit", data=data, files={"file:programme": (name, content)})
        assert res.status_code == 422 and expected in res.json()["errors"]["programme"], name
    assert 'accept=".pdf,' in client.get(f"/forms/{template_id}").text

    res = client.post(
        f"/forms/{template_id}/submit", data=data,
        files={"file:programme": ("programme.pdf", b"%PDF-1.4 programme", "application/pdf")},
    )
    submission_id = submitted(res)
    res = client.get(f"/submissions/{submission_id}/files/programme")
    assert res.status_code == 200 and res.content == b"%PDF-1.4 programme"
    assert "programme.pdf" in res.headers["content-disposition"]

    approve_all(client)
    assert [(inv.kind, inv.role) for inv in client.sent] == [("validation", "DAF"), ("signature", "DRH")]
    text = pdf_text(client.get(f"/submissions/{submission_id}/pdf").content)
    for expected in ["Python avancé", "Fixe", "40 000,00 €", "45 000,00 €", "Variable"]:
        assert expected in text, expected


def test_grille_de_notes(client):
    notes = ["Très insatisfait", "Insatisfait", "Satisfait", "Très satisfait"]
    contract = {
        "source_filename": "rh10.docx",
        "forms": [{
            "title": "Évaluation de la formation",
            "fields": [{"key": "environnement", "label": "Environnement", "type": "table", "required": True, "options": {
                "columns": [{"key": "note", "label": "Note", "type": "single_choice",
                             "choices": [{"value": str(i), "label": label} for i, label in enumerate(notes, 1)]},
                            {"key": "remarques", "label": "Remarques", "type": "short_text"}],
                "rows": [{"key": "accueil", "label": "L'accueil"}, {"key": "salle", "label": "La salle"}],
            }}],
            "signers": [{"role": "DRH"}],
            "validator": "DRH",
        }],
    }
    bad = json.loads(json.dumps(contract))
    bad["forms"][0]["fields"][0]["options"]["columns"][0]["choices"][0]["value"] = 1
    res = client.post("/templates/import", json=bad)
    assert res.status_code == 422 and "colonne « note »" in "\n".join(res.json()["errors"])

    [template_id] = client.post("/templates/import", json=contract).json()["template_ids"]
    assert client.post(f"/rh/templates/{template_id}/publish").status_code == 200
    assert 'data-col-type="choice"' in client.get(f"/forms/{template_id}").text

    res = submit(client, template_id, {"environnement": [{"note": "9"}, {}]}, requester="Bob")
    assert res.status_code == 422 and "Choix invalide" in res.json()["errors"]["environnement"]

    res = submit(client, template_id, {"environnement": [{"note": "3", "remarques": "Bien"}, {"note": None}]},
                 requester="Bob")
    submission_id = submitted(res)
    approve_all(client)
    text = pdf_text(client.get(f"/submissions/{submission_id}/pdf").content)
    assert "Satisfait" in text and "Bien" in text and "La salle" in text
