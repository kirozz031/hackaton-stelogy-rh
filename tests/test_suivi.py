import json
import logging

import psycopg
import pytest
from conftest import RH_PASSWORD
from test_parcours import ANSWERS, approve_all, decide, pdf_text, publish_example, query, status, submit, submitted

from app import db, mailer, main


def edit(client, template_id, **data):
    return client.post(f"/rh/templates/{template_id}/edit", data=data)


def test_acces_rh(client, monkeypatch):
    client.post("/rh/logout")
    res = client.get("/rh/dossiers", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == "/rh/login?next=/rh/dossiers"
    assert client.post("/templates/import", json={}).status_code == 401
    assert client.post("/rh/referentiel", data={"action": "add"}, follow_redirects=False).status_code == 303
    assert client.get("/forms").status_code == 200

    res = client.post("/rh/login", data={"password": "faux", "next": "/rh/dossiers"})
    assert res.status_code == 401 and "Mot de passe incorrect" in res.text
    res = client.post("/rh/login", data={"password": RH_PASSWORD, "next": "//exemple.com"}, follow_redirects=False)
    assert res.headers["location"] == "/rh" and "httponly" in res.headers["set-cookie"].lower()
    assert client.get("/rh/dossiers").status_code == 200
    client.post("/rh/logout")

    for _ in range(4):
        client.post("/rh/login", data={"password": "faux"})
    res = client.post("/rh/login", data={"password": RH_PASSWORD})
    assert res.status_code == 429 and "Trop de tentatives" in res.text

    monkeypatch.delenv("RH_PASSWORD")
    assert "RH_PASSWORD" in client.get("/rh/login").text


def test_nouvelle_version_sans_toucher_aux_dossiers(client):
    v1 = publish_example(client)
    old_id = submitted(submit(client, v1))
    res = edit(client, v1, action="label", key="intitule_poste", label="Autre")
    assert res.status_code == 422 and "nouvelle version" in res.text

    res = client.post(f"/rh/templates/{v1}/new-version", follow_redirects=False)
    v2 = res.headers["location"].rsplit("/", 1)[1]
    assert client.post(f"/rh/templates/{v1}/new-version", follow_redirects=False).headers["location"].endswith(v2)

    assert edit(client, v2, action="label", key="intitule_poste", label="Poste à pourvoir").status_code == 200
    assert edit(client, v2, action="add_field", label="Télétravail possible", type="yes_no",
                after="localisation_poste", required="on").status_code == 200
    cond = json.dumps({"field": "statut", "op": "eq", "value": "cadre"})
    assert edit(client, v2, action="set_condition", key="teletravail_possible", condition=cond).status_code == 200
    assert edit(client, v2, action="set_type", key="niveau_etudes", type="single_choice",
                choices="Bac\nBac+3\nBac+5\n").status_code == 200
    assert edit(client, v2, action="move_signer", index="1", direction="up").status_code == 200
    res = edit(client, v2, action="set_type", key="statut", type="single_choice", choices="Non cadre")
    assert res.status_code == 422 and "absente des choix" in res.text
    [row] = query("SELECT definition FROM templates WHERE id = %s", (v2,))
    d = row["definition"]
    keys = [f["key"] for f in d["fields"]]
    assert keys[keys.index("localisation_poste") + 1] == "teletravail_possible"
    assert [c["value"] for c in d["fields"][keys.index("niveau_etudes")]["options"]["choices"]] == ["bac", "bac_3", "bac_5"]
    assert [s["role"] for s in d["signers"]] == ["DAF", "DRH"]

    assert f"/forms/{v1}" in client.get("/forms").text and f"/forms/{v2}" not in client.get("/forms").text
    res = client.post(f"/rh/templates/{v2}/publish")
    assert res.status_code == 200 and "Version en service" in res.text
    assert query("SELECT status FROM templates WHERE id = %s", (v1,))[0]["status"] == "archived"
    forms = client.get("/forms").text
    assert f"/forms/{v2}" in forms and f"/forms/{v1}" not in forms
    assert client.get(f"/forms/{v1}", follow_redirects=False).headers["location"] == f"/forms/{v2}"
    res = submit(client, v1)
    assert res.status_code == 409 and "mis à jour" in res.json()["errors"]["_"]
    assert "Archivé" in client.get("/rh").text

    old_page = client.get(f"/submissions/{old_id}").text
    assert "Intitulé du poste" in old_page and "Poste à pourvoir" not in old_page and "Intégrité vérifiée" in old_page
    new_id = submitted(submit(client, v2, {**ANSWERS, "niveau_etudes": "bac_5", "teletravail_possible": True}))
    new_page = client.get(f"/submissions/{new_id}").text
    assert "Poste à pourvoir" in new_page and "version 2 du formulaire" in new_page
    assert [r["role"] for r in query("SELECT role FROM signatures WHERE submission_id = %s ORDER BY position",
                                     (new_id,))] == ["DRH", "DAF", "DRH"]


def test_referentiel(client):
    template_id = publish_example(client)
    old_id = submitted(submit(client, template_id))
    assert "Franck FANGUEIRO" in client.get("/rh/referentiel").text

    res = client.post("/rh/referentiel", data={"action": "update", "role": "DRH", "name": "Nadia Benali",
                                               "email": "pas-une-adresse"})
    assert res.status_code == 422 and "adresse e-mail valide" in res.text
    res = client.post("/rh/referentiel", data={"action": "update", "role": "DRH", "name": "Nadia Benali",
                                               "email": "nadia@example.com"})
    assert res.status_code == 200 and "Nadia Benali" in res.text
    res = client.post("/rh/referentiel", data={"action": "add", "role": "Directeur", "name": "Jean Dupont",
                                               "email": "jean@example.com"})
    assert res.status_code == 200 and "Jean Dupont" in res.text
    assert client.post("/rh/referentiel", data={"action": "add", "role": "Directeur", "name": "X",
                                                "email": "x@example.com"}).status_code == 422

    submitted(submit(client, template_id))
    assert client.sent[-1].signer_email == "nadia@example.com"
    client.post(f"/rh/dossiers/{old_id}/resend")
    assert (client.sent[-1].signer_name, client.sent[-1].signer_email) == ("Franck FANGUEIRO", "drh@example.com")


def test_formulaire_sans_signataire(client):
    contract = {"source_filename": "rh10.docx", "forms": [{
        "title": "Évaluation de la formation",
        "fields": [{"key": "avis", "label": "Votre avis", "type": "long_text", "required": True}],
        "signers": [], "validator": "DRH",
    }]}
    [template_id] = client.post("/templates/import", json=contract).json()["template_ids"]
    assert client.post(f"/rh/templates/{template_id}/publish").status_code == 200
    submission_id = submitted(submit(client, template_id, {"avis": "Très utile."}, requester="Bob"))
    approve_all(client)
    assert status(submission_id) == "signed" and [n.event for n in client.notices] == ["signed"]
    assert "Dossier validé" in client.get(f"/submissions/{submission_id}").text
    text = pdf_text(client.get(f"/submissions/{submission_id}/pdf").content)
    assert "Très utile." in text and "Le formulaire a été validé" in text


def test_integrite_et_journal(client):
    contract = {"source_filename": "test.docx", "forms": [{
        "title": "Demande de formation",
        "fields": [{"key": "intitule", "label": "Intitulé", "type": "short_text", "required": True},
                   {"key": "programme", "label": "Programme", "type": "attachment", "required": True}],
        "signers": [{"role": "DAF"}], "validator": "DRH",
    }]}
    [template_id] = client.post("/templates/import", json=contract).json()["template_ids"]
    client.post(f"/rh/templates/{template_id}/publish")
    res = client.post(f"/forms/{template_id}/submit", data={
        "requester_name": "Bob", "requester_email": "bob@example.com",
        "answers": json.dumps({"intitule": "Python avancé"}),
    }, files={"file:programme": ("programme.pdf", b"%PDF-1.4 programme", "application/pdf")})
    submission_id = submitted(res)
    approve_all(client)
    [row] = query("SELECT content_hash FROM submissions WHERE id = %s", (submission_id,))
    fingerprint = bytes(row["content_hash"]).hex()
    assert client.notices[-1].fingerprint == fingerprint
    page = client.get(f"/submissions/{submission_id}").text
    assert "Intégrité vérifiée" in page and fingerprint in page
    events = [e["event"] for e in query("SELECT event FROM events WHERE submission_id = %s ORDER BY id",
                                        (submission_id,))]
    assert events == ["submitted", "invited", "email_sent", "validated", "invited", "email_sent", "signed",
                      "completed"]
    text = pdf_text(client.get(f"/submissions/{submission_id}/pdf").content)
    assert fingerprint in "".join(text.split()) and "Historique du dossier" in text

    with db.connect() as conn:
        for sql in ("UPDATE events SET actor = 'Autre'", "DELETE FROM events", "TRUNCATE events"):
            with pytest.raises(psycopg.errors.RaiseException):
                conn.execute(sql)

    def problems():
        return client.get(f"/submissions/{submission_id}").text

    with db.connect() as conn:
        conn.execute("UPDATE submissions SET answers = jsonb_set(answers, '{intitule}', '\"Excel\"') WHERE id = %s",
                     (submission_id,))
    assert "Altération détectée" in problems() and "ne correspond plus à son empreinte" in problems()
    with db.connect() as conn:
        conn.execute("UPDATE submissions SET answers = jsonb_set(answers, '{intitule}', '\"Python avancé\"') "
                     "WHERE id = %s", (submission_id,))
    assert "Intégrité vérifiée" in problems()

    (main.UPLOAD_DIR / submission_id / "programme").write_bytes(b"autre contenu")
    assert "La pièce jointe « programme.pdf » a été modifiée" in problems()
    (main.UPLOAD_DIR / submission_id / "programme").write_bytes(b"%PDF-1.4 programme")

    other = submitted(submit(client, publish_example_light(client)))
    with db.connect() as conn:
        conn.execute("UPDATE signatures SET signed_at = now() WHERE submission_id = %s AND position = 1", (other,))
    assert "Les décisions du circuit ne correspondent pas au journal" in client.get(f"/submissions/{other}").text


def publish_example_light(client):
    contract = {"source_filename": "x.docx", "forms": [{
        "title": "Simple", "fields": [{"key": "objet", "label": "Objet", "type": "short_text", "required": False}],
        "signers": [{"role": "DAF"}], "validator": "DRH",
    }]}
    [template_id] = client.post("/templates/import", json=contract).json()["template_ids"]
    client.post(f"/rh/templates/{template_id}/publish")
    return template_id


def test_renvoi_et_annulation(client, monkeypatch):
    template_id = publish_example_light(client)
    captured = client.sent
    monkeypatch.setattr(mailer, "send_invitations", lambda invitations: captured.extend(invitations) or [])
    submission_id = submitted(submit(client, template_id, {}))
    page = client.get(f"/rh/dossiers/{submission_id}").text
    assert "E-mail non envoyé" in page and "Échec de l&#39;envoi" in page
    monkeypatch.setattr(mailer, "send_invitations", lambda invitations: captured.extend(invitations) or list(invitations))

    with db.connect() as conn:
        conn.execute("UPDATE signatures SET expires_at = now() - interval '1 minute' WHERE token_hash IS NOT NULL")
    assert "Lien expiré" in client.get(f"/rh/dossiers/{submission_id}").text
    old = client.sent[0]
    assert client.post(f"/rh/dossiers/{submission_id}/resend").status_code == 200
    new = client.sent[1]
    assert new.token != old.token and new.role == "DRH" and status(submission_id) == "pending_validation"
    assert client.get(f"/sign/{old.token}").status_code == 404
    assert decide(client, new).headers["location"].endswith("?ok=1")
    daf = client.sent[2]
    assert daf.role == "DAF"

    assert client.post(f"/rh/dossiers/{submission_id}/cancel", data={"reason": "Doublon"}).status_code == 200
    assert status(submission_id) == "cancelled"
    assert (client.notices[-1].event, client.notices[-1].reason) == ("cancelled", "Doublon")
    assert not decide(client, daf).headers["location"].endswith("?ok=1")
    assert "annulé par les RH" in client.get(f"/sign/{daf.token}").text
    page = client.get(f"/submissions/{submission_id}").text
    assert "Dossier annulé par les RH" in page and "Doublon" in page and "Intégrité vérifiée" in page
    assert client.post(f"/rh/dossiers/{submission_id}/resend").status_code == 409
    assert client.post(f"/rh/dossiers/{submission_id}/cancel").status_code == 409
    assert submission_id in client.get("/rh/dossiers?statut=cancelled").text
    assert submission_id not in client.get("/rh/dossiers?statut=signed").text


def test_trop_de_liens_invalides(client):
    for _ in range(30):
        assert client.get("/sign/" + "B" * 43).status_code == 404
    assert client.get("/sign/" + "B" * 43).status_code == 429


def test_jeton_absent_du_journal_d_acces():
    for path in ("sign", "brouillons"):
        record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, '%s - "%s %s HTTP/%s" %d',
                                   ("127.0.0.1:5000", "GET", f"/{path}/{'a' * 43}?ok=1", "1.1", 200), None)
        assert all(f.filter(record) for f in logging.getLogger("uvicorn.access").filters)
        assert record.getMessage() == f'127.0.0.1:5000 - "GET /{path}/***?ok=1 HTTP/1.1" 200'


def save_draft(client, url, answers, requester="", email="alice@example.com"):
    return client.post(url, data={"requester_name": requester, "requester_email": email,
                                  "answers": json.dumps(answers)})


def test_brouillon_du_demandeur(client):
    template_id = publish_example(client)
    new = f"/forms/{template_id}/draft"
    res = save_draft(client, new, {}, email="pas-un-mail")
    assert res.status_code == 422 and "requester_email" in res.json()["errors"]
    res = save_draft(client, new, {"annees_experience": "beaucoup"})
    assert res.status_code == 422 and "annees_experience" in res.json()["errors"]
    assert client.drafts == []

    res = save_draft(client, new, {"intitule_poste": "Développeur", "nature_contrat": "cdd", "duree_contrat": "6 mois"})
    assert res.status_code == 200, res.text
    [(token, email)] = client.drafts
    assert email == "alice@example.com" and res.json()["redirect"] == f"/brouillons/{token}?saved=sent"
    [draft] = query("SELECT id, status, submitted_at, answers FROM submissions")
    assert draft["status"] == "draft" and draft["submitted_at"] is None
    assert draft["answers"] == {"intitule_poste": "Développeur", "nature_contrat": "cdd", "duree_contrat": "6 mois"}
    assert str(draft["id"]) not in client.get("/rh/dossiers").text
    assert client.get(f"/submissions/{draft['id']}").status_code == 404

    page = client.get(f"/brouillons/{token}?saved=sent")
    assert page.status_code == 200 and "Brouillon enregistré" in page.text and "6 mois" in page.text
    assert page.headers["cache-control"] == "no-store" and f'action="/brouillons/{token}/submit"' in page.text

    res = save_draft(client, f"/brouillons/{token}", {"intitule_poste": "Data engineer"}, requester="Alice Martin")
    assert res.json()["redirect"] == f"/brouillons/{token}?saved=ok" and len(client.drafts) == 1
    assert query("SELECT answers FROM submissions")[0]["answers"] == {"intitule_poste": "Data engineer"}

    v2 = client.post(f"/rh/templates/{template_id}/new-version", follow_redirects=False).headers["location"]
    v2 = v2.rsplit("/", 1)[1]
    assert client.post(f"/rh/templates/{v2}/publish").status_code == 200
    page = client.get(f"/brouillons/{token}").text
    assert "mis à jour ce formulaire" in page and f'data-draft-action="/brouillons/{token}"' in page

    res = client.post(f"/brouillons/{token}/submit", data={"requester_name": "", "requester_email": email,
                                                           "answers": json.dumps(ANSWERS)})
    assert res.status_code == 422 and "requester_name" in res.json()["errors"]
    res = client.post(f"/brouillons/{token}/submit", data={"requester_name": "Alice Martin", "requester_email": email,
                                                           "answers": json.dumps(ANSWERS)})
    assert submitted(res) == str(draft["id"])
    [sub] = query("SELECT status, template_id FROM submissions")
    assert sub["status"] == "pending_validation" and str(sub["template_id"]) == v2
    assert [inv.kind for inv in client.sent] == ["validation"]
    assert "Intégrité vérifiée" in client.get(f"/submissions/{draft['id']}").text

    res = client.post(f"/brouillons/{token}/submit", data={"requester_name": "Alice Martin", "requester_email": email,
                                                           "answers": json.dumps(ANSWERS)})
    assert res.status_code == 409 and len(client.sent) == 1
    res = client.get(f"/brouillons/{token}", follow_redirects=False)
    assert res.status_code == 303 and res.headers["location"] == f"/submissions/{draft['id']}"
    assert client.get(f"/brouillons/{'x' * 43}").status_code == 404
