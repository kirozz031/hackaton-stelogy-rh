import hashlib
import json
import logging
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import quote
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import FormData, UploadFile

from app import analyse, auth, db, drafts, journal, mailer, rh, signing
from app.contract import KEY_RE, ContractError, import_contract
from app.forms import EMAIL_RE, clean_answers
from app.pdf import render_pdf
from app.templating import templates

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s : %(message)s")

_LINK_PATH = re.compile(r"/(sign|brouillons)/[^/?#\s\"]+")


class _HideTokens(logging.Filter):
    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                _LINK_PATH.sub(r"/\1/***", a) if isinstance(a, str) and ("/sign/" in a or "/brouillons/" in a) else a
                for a in record.args
            )
        return True


logging.getLogger("uvicorn.access").addFilter(_HideTokens())

UPLOAD_DIR = Path(__file__).resolve().parent.parent / "uploads"
SIGN_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
EDIT_PARAMS = frozenset({"key", "label", "index", "role", "type", "choices", "condition", "after", "required",
                         "direction", "title"})
SUBMISSION_STATUSES = ("pending_validation", "pending_signature", "signed", "validation_refused",
                       "signature_refused", "cancelled")


@asynccontextmanager
async def lifespan(_app):
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="Formulaires RH", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).resolve().parent / "static"), name="static")

Conn = Annotated[psycopg.Connection, Depends(db.get_conn)]


def _rh_path(path):
    return path == "/rh" or path.startswith(("/rh/", "/templates/"))


@app.middleware("http")
async def rh_only(request: Request, call_next):
    path = request.url.path
    if _rh_path(path) and path not in ("/rh/login", "/rh/logout") \
            and not auth.valid_session(request.cookies.get(auth.COOKIE)):
        if path.startswith("/templates/"):
            return JSONResponse({"errors": ["Session RH expirée : reconnectez-vous à l'espace RH."]}, 401)
        return RedirectResponse(f"/rh/login?next={quote(path)}" if request.method == "GET" else "/rh/login", 303)
    return await call_next(request)


async def _raw_body(request: Request):
    return await request.body()


async def _form_data(request: Request):
    return await request.form()


def page(request, name, status_code=200, headers=None, **context):
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=headers)


def message(request, title, text, status_code, headers=None):
    return page(request, "message.html", status_code, headers, title=title, text=text)


def _client(request):
    return request.client.host if request.client else "?"


@app.get("/")
def home(request: Request):
    return page(request, "index.html")


def _safe_next(target):
    return target if _rh_path(target) and not target.startswith("//") else "/rh"


@app.get("/rh/login")
def login_page(request: Request, next: str = "/rh"):
    return page(request, "rh_login.html", next=_safe_next(next), configured=bool(auth.password()), error="")


@app.post("/rh/login")
def login(request: Request, password: Annotated[str, Form()] = "", next: Annotated[str, Form()] = "/rh"):
    target, ip = _safe_next(next), _client(request)
    if auth.LOGIN.blocked(ip):
        return page(request, "rh_login.html", 429, next=target, configured=True,
                    error="Trop de tentatives : réessayez dans un quart d'heure.")
    if not auth.check_password(password):
        auth.LOGIN.fail(ip)
        return page(request, "rh_login.html", 401, next=target, configured=bool(auth.password()),
                    error="Mot de passe incorrect.")
    res = RedirectResponse(target, status_code=303)
    res.set_cookie(auth.COOKIE, auth.new_session(), max_age=auth.SESSION_HOURS * 3600, httponly=True,
                   samesite="lax", secure=mailer.base_url().startswith("https://"))
    return res


@app.post("/rh/logout")
def logout():
    res = RedirectResponse("/", status_code=303)
    res.delete_cookie(auth.COOKIE)
    return res


@app.post("/templates/import", status_code=201)
def import_templates(body: Annotated[bytes, Depends(_raw_body)], conn: Conn):
    try:
        contract = json.loads(body)
    except ValueError as e:
        return JSONResponse({"errors": [f"JSON invalide : {e}"]}, status_code=422)
    try:
        ids = import_contract(conn, contract)
    except ContractError as e:
        return JSONResponse({"errors": e.errors}, status_code=422)
    return {"template_ids": ids}


@app.post("/templates/import-docx", status_code=201)
def import_docx(form: Annotated[FormData, Depends(_form_data)]):
    upload = form.get("file")
    if not isinstance(upload, UploadFile) or not upload.filename:
        return JSONResponse({"errors": ["Aucun fichier reçu."]}, status_code=422)
    filename = Path(upload.filename).name[:200]
    if not filename.lower().endswith(".docx"):
        return JSONResponse({"errors": [
            "Format non pris en charge : seuls les fichiers Word .docx sont acceptés "
            "(un ancien .doc doit d'abord être enregistré en .docx depuis Word)."
        ]}, status_code=422)
    data = upload.file.read(analyse.TAILLE_MAX_FICHIER + 1)
    if len(data) > analyse.TAILLE_MAX_FICHIER:
        return JSONResponse({"errors": [
            f"Fichier trop lourd (maximum {analyse.TAILLE_MAX_FICHIER // (1024 * 1024)} Mo)."
        ]}, status_code=422)
    with db.connection() as conn:
        roles = {r["role"] for r in conn.execute("SELECT role FROM role_holders")}
    try:
        contract = analyse.analyser(data, filename, roles)
    except analyse.AnalyseError as e:
        return JSONResponse({"errors": e.errors}, status_code=422)
    with db.connection() as conn:
        try:
            ids = import_contract(conn, contract, source=data)
        except ContractError as e:
            return JSONResponse({"errors": e.errors}, status_code=422)
    return {"template_ids": ids}


@app.get("/rh")
def rh_list(request: Request, conn: Conn):
    models = conn.execute(
        "SELECT id, title, version, source_filename, source_document_id, status, created_at, published_at "
        "FROM templates ORDER BY max(created_at) OVER (PARTITION BY family_id) DESC, family_id, version DESC"
    ).fetchall()
    return page(request, "rh_list.html", models=models)


def _holders(conn):
    return {r["role"]: r for r in conn.execute("SELECT role, name, email FROM role_holders ORDER BY role")}


def _rh_page(request, conn, template_id, errors=(), status_code=200):
    tpl = conn.execute(
        "SELECT id, family_id, version, title, source_filename, source_document_id, status, definition, "
        "created_at, published_at FROM templates WHERE id = %s",
        (template_id,),
    ).fetchone()
    if tpl is None:
        return message(request, "Modèle introuvable", "Ce modèle n'existe pas.", 404)
    d = tpl["definition"]
    holders = {role: h["name"] for role, h in _holders(conn).items()}
    signer_roles = {s["role"] for s in d["signers"]}
    reviewed = [{**r, "at": datetime.fromisoformat(r["at"])} for r in d.get("reviewed", [])]
    versions = conn.execute(
        "SELECT id, version, status, published_at FROM templates WHERE family_id = %s ORDER BY version",
        (tpl["family_id"],),
    ).fetchall()
    used = conn.execute("SELECT count(*) AS n FROM submissions WHERE template_id = %s", (template_id,)).fetchone()["n"]
    return page(
        request, "rh_template.html", status_code,
        tpl=tpl, d=d, holders=holders, errors=errors, checks=rh.pending_checks(d), reviewed=reviewed,
        default_validator=signing.DEFAULT_VALIDATOR, versions=versions, used=used,
        available_roles=[r for r in holders if r not in signer_roles],
        conditions=rh.condition_options(d["fields"]), condition_json=rh.condition_json,
    )


@app.get("/rh/templates/{template_id}")
def rh_template(request: Request, template_id: UUID, conn: Conn):
    return _rh_page(request, conn, template_id)


@app.post("/rh/templates/{template_id}/edit")
def rh_edit(request: Request, template_id: UUID, conn: Conn, form: Annotated[FormData, Depends(_form_data)]):
    params = {k: v for k, v in form.items() if k in EDIT_PARAMS and isinstance(v, str)}
    try:
        rh.edit_template(conn, template_id, form.get("action", ""), **params)
    except rh.EditError as e:
        return _rh_page(request, conn, template_id, e.errors, 422)
    anchor = f"#champ-{params['key']}" if params.get("key") and KEY_RE.fullmatch(params["key"]) else ""
    return RedirectResponse(f"/rh/templates/{template_id}{anchor}", status_code=303)


@app.post("/rh/templates/{template_id}/role-holders")
def rh_add_role_holder(
    request: Request,
    template_id: UUID,
    conn: Conn,
    role: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
):
    try:
        rh.add_role(conn, role, name, email)
    except rh.EditError as e:
        return _rh_page(request, conn, template_id, e.errors, 422)
    return RedirectResponse(f"/rh/templates/{template_id}", status_code=303)


@app.post("/rh/templates/{template_id}/new-version")
def rh_new_version(request: Request, template_id: UUID, conn: Conn):
    try:
        draft_id = rh.new_version(conn, template_id)
    except rh.EditError as e:
        return _rh_page(request, conn, template_id, e.errors, 422)
    return RedirectResponse(f"/rh/templates/{draft_id}", status_code=303)


@app.get("/rh/templates/{template_id}/source")
def rh_source(request: Request, template_id: UUID, conn: Conn):
    row = conn.execute(
        "SELECT d.filename, d.content FROM templates t JOIN source_documents d ON d.id = t.source_document_id "
        "WHERE t.id = %s",
        (template_id,),
    ).fetchone()
    if row is None:
        return message(request, "Word introuvable", "Ce modèle n'a pas de Word d'origine conservé.", 404)
    return Response(
        row["content"],
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=utf-8''{quote(row['filename'])}"},
    )


@app.post("/rh/templates/{template_id}/publish")
def rh_publish(request: Request, template_id: UUID, conn: Conn):
    try:
        rh.publish_template(conn, template_id)
    except rh.EditError as e:
        return _rh_page(request, conn, template_id, e.errors, 422)
    return RedirectResponse(f"/rh/templates/{template_id}", status_code=303)


@app.get("/rh/referentiel")
def rh_roles(request: Request, conn: Conn):
    return page(request, "rh_roles.html", holders=_holders(conn).values(), errors=())


@app.post("/rh/referentiel")
def rh_save_role(
    request: Request,
    conn: Conn,
    action: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
):
    try:
        (rh.add_role if action == "add" else rh.update_role)(conn, role, name, email)
    except rh.EditError as e:
        return page(request, "rh_roles.html", 422, holders=_holders(conn).values(), errors=e.errors)
    return RedirectResponse("/rh/referentiel", status_code=303)


@app.get("/rh/dossiers")
def rh_submissions(request: Request, conn: Conn, statut: str = ""):
    statut = statut if statut in SUBMISSION_STATUSES else ""
    rows = conn.execute(
        "SELECT s.id, s.requester_name, s.status, s.submitted_at, t.version, "
        "COALESCE(s.definition ->> 'title', t.title) AS title, "
        "(SELECT g.role FROM signatures g WHERE g.submission_id = s.id AND g.signed_at IS NULL "
        " ORDER BY g.position LIMIT 1) AS current_role "
        "FROM submissions s JOIN templates t ON t.id = s.template_id "
        "WHERE s.submitted_at IS NOT NULL AND (%(st)s = '' OR s.status = %(st)s) "
        "ORDER BY s.submitted_at DESC LIMIT 500",
        {"st": statut},
    ).fetchall()
    return page(request, "rh_submissions.html", rows=rows, statut=statut, statuses=SUBMISSION_STATUSES)


@app.get("/rh/dossiers/{submission_id}")
def rh_submission(request: Request, submission_id: UUID, conn: Conn):
    return _dossier(request, conn, submission_id, rh_view=True)


@app.post("/rh/dossiers/{submission_id}/resend")
def rh_resend(request: Request, submission_id: UUID, conn: Conn):
    try:
        invitation = signing.resend(conn, submission_id)
    except signing.SubmissionError as e:
        return _dossier(request, conn, submission_id, rh_view=True, errors=[str(e)], status_code=409)
    signing.record_sending(conn, [invitation], mailer.send_invitations([invitation]))
    return RedirectResponse(f"/rh/dossiers/{submission_id}", status_code=303)


@app.post("/rh/dossiers/{submission_id}/cancel")
def rh_cancel(request: Request, submission_id: UUID, conn: Conn, reason: Annotated[str, Form()] = ""):
    try:
        notice = signing.cancel(conn, submission_id, reason)
    except signing.SubmissionError as e:
        return _dossier(request, conn, submission_id, rh_view=True, errors=[str(e)], status_code=409)
    mailer.send_notices([notice])
    return RedirectResponse(f"/rh/dossiers/{submission_id}", status_code=303)


def _published(conn, template_id):
    return conn.execute(
        "SELECT id, title, version, definition FROM templates WHERE id = %s AND status = 'published'", (template_id,)
    ).fetchone()


def _current(conn, template_id):
    return conn.execute(
        "SELECT c.id, c.title, c.version, c.definition FROM templates t "
        "JOIN templates c ON c.family_id = t.family_id AND c.status = 'published' WHERE t.id = %s",
        (template_id,),
    ).fetchone()


def _not_published(conn, template_id):
    if _current(conn, template_id):
        return _error("Ce formulaire vient d'être mis à jour par les RH : rechargez la page pour remplir la "
                      "nouvelle version.", 409)
    return _error("Ce formulaire n'existe pas ou n'est pas publié.", 404)


def _error(text, status_code):
    return JSONResponse({"errors": {"_": text}}, status_code=status_code)


@app.get("/forms")
def forms_list(request: Request, conn: Conn):
    models = conn.execute(
        "SELECT id, title, published_at FROM templates WHERE status = 'published' ORDER BY title, published_at"
    ).fetchall()
    return page(request, "forms_list.html", models=models)


@app.get("/forms/{template_id}")
def form_page(request: Request, template_id: UUID, conn: Conn):
    tpl = _published(conn, template_id)
    if tpl is None:
        current = _current(conn, template_id)
        if current:
            return RedirectResponse(f"/forms/{current['id']}", status_code=303)
        return message(request, "Formulaire introuvable", "Ce formulaire n'existe pas ou n'est pas publié.", 404)
    return page(request, "form.html", tpl=tpl, d=tpl["definition"], draft=None)


def _save_upload(folder, key, upload):
    digest = hashlib.sha256()
    with open(folder / key, "wb") as out:
        while chunk := upload.file.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    return {"filename": Path(upload.filename).name[:200], "size": upload.size, "sha256": digest.hexdigest()}


def _read_answers(form, fields, partial=False):
    answers_text = form.get("answers") or "{}"
    try:
        raw = json.loads(answers_text) if isinstance(answers_text, str) else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        return _error("Réponses illisibles.", 422)
    files = {} if partial else {
        name.removeprefix("file:"): value
        for name, value in form.multi_items()
        if name.startswith("file:") and isinstance(value, UploadFile)
    }
    answers, errors = clean_answers(fields, raw, files, partial)
    requester = form.get("requester_name")
    requester = " ".join(requester.split())[:200] if isinstance(requester, str) else ""
    if not requester and not partial:
        errors["requester_name"] = "Indiquez votre nom."
    email = form.get("requester_email")
    email = email.strip() if isinstance(email, str) else ""
    if not EMAIL_RE.fullmatch(email) or len(email) > 254:
        errors["requester_email"] = (
            "Indiquez une adresse e-mail valide : vous y recevrez le lien pour reprendre ce brouillon." if partial
            else "Indiquez une adresse e-mail valide : vous y serez prévenu de la suite."
        )
    if errors:
        return JSONResponse({"errors": errors}, status_code=422)
    return answers, requester, email


def _submit(conn, tpl, form, draft_id=None):
    read = _read_answers(form, tpl["definition"]["fields"])
    if isinstance(read, Response):
        return read
    answers, requester, email = read
    submission_id = draft_id or uuid4()
    staging = None
    for key, value in answers.items():
        if isinstance(value, UploadFile):
            if staging is None:
                staging = UPLOAD_DIR / f".envoi-{uuid4().hex}"
                staging.mkdir(parents=True)
            answers[key] = _save_upload(staging, key, value)
    try:
        invitations = signing.create_submission(conn, submission_id, tpl, requester, email, answers,
                                                from_draft=draft_id is not None)
    except signing.SubmissionError as e:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        return _error(str(e), 409)
    if staging is not None:
        staging.rename(UPLOAD_DIR / str(submission_id))
    signing.record_sending(conn, invitations, mailer.send_invitations(invitations))
    return {"redirect": f"/submissions/{submission_id}"}


@app.post("/forms/{template_id}/submit")
def submit_form(template_id: UUID, form: Annotated[FormData, Depends(_form_data)], conn: Conn):
    tpl = _published(conn, template_id)
    return _not_published(conn, template_id) if tpl is None else _submit(conn, tpl, form)


@app.post("/forms/{template_id}/draft")
def save_new_draft(template_id: UUID, form: Annotated[FormData, Depends(_form_data)], conn: Conn):
    tpl = _published(conn, template_id)
    if tpl is None:
        return _not_published(conn, template_id)
    read = _read_answers(form, tpl["definition"]["fields"], partial=True)
    if isinstance(read, Response):
        return read
    answers, requester, email = read
    token = drafts.create(conn, tpl["id"], requester, email, answers)
    sent = mailer.send_draft_link(token, email, requester, tpl["title"])
    return {"redirect": f"/brouillons/{token}?saved={'sent' if sent else 'nomail'}"}


def _open_draft(request, conn, token):
    ip = _client(request)
    if auth.LINKS.blocked(ip):
        return _error("Trop de liens invalides ont été essayés : réessayez dans un quart d'heure.", 429)
    draft = drafts.find(conn, token)
    if draft is None:
        auth.LINKS.fail(ip)
        return _error("Ce lien de brouillon n'est pas valide : vérifiez qu'il est complet.", 404)
    if draft["status"] != "draft":
        return _error("Ce brouillon a déjà été envoyé.", 409)
    tpl = _current(conn, draft["template_id"])
    if tpl is None:
        return _error("Ce formulaire n'est plus proposé.", 404)
    return draft, tpl


@app.get("/brouillons/{token}")
def draft_page(request: Request, token: str, conn: Conn):
    opened = _open_draft(request, conn, token)
    if isinstance(opened, Response):
        if opened.status_code == 409:
            return RedirectResponse(f"/submissions/{drafts.find(conn, token)['id']}", 303, SIGN_HEADERS)
        text = json.loads(opened.body)["errors"]["_"]
        return message(request, "Brouillon introuvable", text, opened.status_code, SIGN_HEADERS)
    draft, tpl = opened
    return page(request, "form.html", headers=SIGN_HEADERS, tpl=tpl, d=tpl["definition"], draft=draft,
                token=token, updated=tpl["id"] != draft["template_id"], saved=request.query_params.get("saved", ""))


@app.post("/brouillons/{token}")
def save_draft(request: Request, token: str, form: Annotated[FormData, Depends(_form_data)], conn: Conn):
    opened = _open_draft(request, conn, token)
    if isinstance(opened, Response):
        return opened
    _draft, tpl = opened
    read = _read_answers(form, tpl["definition"]["fields"], partial=True)
    if isinstance(read, Response):
        return read
    answers, requester, email = read
    if not drafts.update(conn, token, tpl["id"], requester, email, answers):
        return _error("Ce brouillon a déjà été envoyé.", 409)
    return {"redirect": f"/brouillons/{token}?saved=ok"}


@app.post("/brouillons/{token}/submit")
def submit_draft(request: Request, token: str, form: Annotated[FormData, Depends(_form_data)], conn: Conn):
    opened = _open_draft(request, conn, token)
    if isinstance(opened, Response):
        return opened
    draft, tpl = opened
    return _submit(conn, tpl, form, draft_id=draft["id"])


def _submission(conn, submission_id):
    return conn.execute(
        "SELECT s.id, s.template_id, s.requester_name, s.requester_email, s.answers, s.status, s.submitted_at, "
        "s.signed_at, s.content_hash, t.version, COALESCE(s.definition, t.definition) AS definition, "
        "COALESCE(s.definition ->> 'title', t.title) AS title "
        "FROM submissions s JOIN templates t ON t.id = s.template_id WHERE s.id = %s",
        (submission_id,),
    ).fetchone()


def _signatures(conn, submission_id):
    return conn.execute(
        "SELECT position, kind, role, signer_name, signer_email, token_hash IS NOT NULL AS invited, sent_at, "
        "signed_at, refused_at, refusal_reason, expires_at, expires_at <= now() AS expired FROM signatures "
        "WHERE submission_id = %s ORDER BY position",
        (submission_id,),
    ).fetchall()


def _evidence(conn, sub):
    signatures, events = _signatures(conn, sub["id"]), journal.entries(conn, sub["id"])
    return signatures, events, journal.verify(sub, signatures, events, UPLOAD_DIR / str(sub["id"]))


def _dossier(request, conn, submission_id, rh_view=False, errors=(), status_code=200):
    sub = _submission(conn, submission_id)
    if sub is None or sub["status"] == "draft":
        return message(request, "Dossier introuvable", "Ce dossier n'existe pas.", 404)
    signatures, events, integrity = _evidence(conn, sub)
    return page(request, "submission.html", status_code, sub=sub, signatures=signatures, events=events,
                integrity=integrity, rh_view=rh_view, errors=errors)


@app.get("/submissions/{submission_id}")
def submission_page(request: Request, submission_id: UUID, conn: Conn):
    return _dossier(request, conn, submission_id)


@app.get("/submissions/{submission_id}/pdf")
def submission_pdf(request: Request, submission_id: UUID, conn: Conn):
    sub = _submission(conn, submission_id)
    if sub is None:
        return message(request, "Dossier introuvable", "Ce dossier n'existe pas.", 404)
    if sub["status"] != "signed":
        return message(request, "PDF pas encore disponible",
                       "Le PDF est disponible une fois le circuit terminé.", 409)
    signatures, events, integrity = _evidence(conn, sub)
    pdf = render_pdf(sub, signatures, events, integrity)
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="dossier-{submission_id}.pdf"'})


@app.get("/submissions/{submission_id}/files/{key}")
def submission_file(request: Request, submission_id: UUID, key: str, conn: Conn):
    row = conn.execute("SELECT answers -> %s AS file FROM submissions WHERE id = %s", (key, submission_id)).fetchone()
    path = UPLOAD_DIR / str(submission_id) / key
    if not KEY_RE.fullmatch(key) or row is None or not isinstance(row["file"], dict) or not path.is_file():
        return message(request, "Fichier introuvable", "Cette pièce jointe n'existe pas.", 404)
    return FileResponse(path, filename=row["file"]["filename"], media_type="application/octet-stream")


@app.get("/sign/{token}")
def sign_page(request: Request, token: str, conn: Conn):
    ip = _client(request)
    if auth.LINKS.blocked(ip):
        return message(request, "Trop de tentatives",
                       "Trop de liens invalides ont été essayés : réessayez dans un quart d'heure.", 429, SIGN_HEADERS)
    me = signing.find(conn, token)
    if me is None:
        auth.LINKS.fail(ip)
        return message(request, "Lien invalide",
                       "Ce lien n'est pas valide : vérifiez qu'il est complet. S'il a été remplacé par un nouvel "
                       "envoi, utilisez le dernier e-mail reçu.", 404, SIGN_HEADERS)
    undecided = me["signed_at"] is None and me["refused_at"] is None
    if undecided and me["expired"] and me["status"] in signing.PENDING:
        return message(request, "Lien expiré",
                       "Ce lien a expiré. Contactez les RH pour recevoir un nouveau lien.", 410, SIGN_HEADERS)
    sub = _submission(conn, me["submission_id"])
    return page(request, "sign.html", headers=SIGN_HEADERS, token=token, me=me, sub=sub,
                signatures=_signatures(conn, me["submission_id"]),
                just_decided=request.query_params.get("ok") == "1")


@app.post("/sign/{token}")
def sign_action(
    request: Request,
    token: str,
    conn: Conn,
    decision: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    if decision not in ("approve", "refuse") or auth.LINKS.blocked(_client(request)):
        return RedirectResponse(f"/sign/{token}", status_code=303)
    outcome = signing.decide(conn, token, decision == "approve", reason)
    if outcome is None:
        return RedirectResponse(f"/sign/{token}", status_code=303)
    signing.record_sending(conn, outcome.invitations, mailer.send_invitations(outcome.invitations))
    mailer.send_notices(outcome.notices)
    return RedirectResponse(f"/sign/{token}?ok=1", status_code=303)
