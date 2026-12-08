import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

from app.signing import LINK_DAYS

log = logging.getLogger("formulaires_rh.mail")


def base_url():
    return os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")


def sign_link(token):
    return f"{base_url()}/sign/{token}"


def submission_link(submission_id):
    return f"{base_url()}/submissions/{submission_id}"


def _one_line(text):
    return " ".join(str(text).split())


def _smtp(host):
    raw_port = os.environ.get("SMTP_PORT") or "587"
    if not raw_port.isdigit():
        raise RuntimeError(f"SMTP_PORT invalide : {raw_port!r}")
    port = int(raw_port)
    context = ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=15, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=15)
    try:
        if port != 465:
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                smtp.starttls(context=context)
                smtp.ehlo()
        if os.environ.get("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
    except BaseException:
        smtp.close()
        raise
    return smtp


def _deliver(items):
    if not items:
        return []
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip()
    if not host or not sender:
        for *_, summary in items:
            print(f"[e-mail] SMTP non configuré, aucun e-mail envoyé - {summary}", flush=True)
        return [obj for obj, *_ in items]
    sent = []
    try:
        with _smtp(host) as smtp:
            for obj, to, subject, body, _ in items:
                msg = EmailMessage()
                msg["Subject"] = _one_line(subject)
                msg["From"] = sender
                msg["To"] = to
                msg.set_content(body)
                smtp.send_message(msg)
                sent.append(obj)
    except (OSError, smtplib.SMTPException):
        log.exception("Échec de l'envoi SMTP via %s : %d e-mail(s) non envoyé(s)", host, len(items) - len(sent))
        for *_, summary in items[len(sent):]:
            print(f"[e-mail] E-MAIL NON ENVOYÉ - {summary}", flush=True)
    return sent


def _invitation(inv):
    name, title, role = _one_line(inv.signer_name), _one_line(inv.title), _one_line(inv.role)
    if inv.kind == "validation":
        subject = f"Validation demandée : {title}"
        ask = f"Votre validation est demandée en tant que {role}, avant tout envoi pour signature."
        action = "Consulter le formulaire, puis le valider ou le refuser"
    else:
        subject = f"Signature demandée : {title}"
        ask = f"Votre signature est demandée en tant que {role}."
        action = "Consulter le dossier, puis signer ou refuser"
    body = (
        f"Bonjour {name},\n\n"
        f"{_one_line(inv.requester_name)} a soumis le formulaire « {title} ».\n{ask}\n\n"
        f"{action} :\n{sign_link(inv.token)}\n\n"
        f"Ce lien est personnel et valable {LINK_DAYS} jours.\n"
    )
    summary = f"lien pour {name} <{inv.signer_email}> ({role}, {inv.kind}) : {sign_link(inv.token)}"
    return inv, inv.signer_email, subject, body, summary


def send_invitations(invitations):
    return _deliver([_invitation(inv) for inv in invitations])


def draft_link(token):
    return f"{base_url()}/brouillons/{token}"


def send_draft_link(token, email, requester_name, title):
    title, link = _one_line(title), draft_link(token)
    hello = f"Bonjour {_one_line(requester_name)}," if requester_name.strip() else "Bonjour,"
    body = (
        f"{hello}\n\nVotre brouillon du formulaire « {title} » est enregistré.\n\n"
        f"Le reprendre, le compléter puis l'envoyer pour validation :\n{link}\n\n"
        "Ce lien est personnel : il donne accès à vos réponses. Les pièces jointes se joignent au moment de l'envoi.\n"
    )
    return bool(_deliver([(token, email, f"Brouillon enregistré : {title}", body,
                           f"brouillon de <{email}> : {link}")]))


def _notice(n):
    title, role, link = _one_line(n.title), _one_line(n.role), submission_link(n.submission_id)
    reason = f"Motif : {n.reason}\n" if n.reason else ""
    follow = f"\n\nSuivre le dossier :\n{link}"
    if n.event == "validation_refused":
        subject = f"Formulaire refusé : {title}"
        text = f"Votre formulaire « {title} » n'a pas été validé ({role}).\n{reason}Aucune signature n'a été demandée."
    elif n.event == "signature_refused":
        subject = f"Signature refusée : {title}"
        text = (f"Signature refusée ({role}) pour votre dossier « {title} ».\n{reason}"
                "Le circuit est arrêté : les étapes suivantes ne seront pas sollicitées.")
    elif n.event == "cancelled":
        subject = f"Dossier annulé : {title}"
        text = (f"Votre dossier « {title} » a été annulé par les RH.\n{reason}"
                "Plus aucune validation ni signature ne sera demandée.")
    else:
        subject = f"Dossier terminé : {title}"
        text = f"Le circuit de votre dossier « {title} » est terminé : validation et signatures réunies."
        follow = f"\n\nTélécharger le PDF :\n{link}/pdf"
    if n.fingerprint:
        follow += f"\n\nEmpreinte du dossier (SHA-256) : {n.fingerprint}"
    body = f"Bonjour {_one_line(n.requester_name)},\n\n{text}{follow}\n"
    return n, n.email, subject, body, f"avis au demandeur <{n.email}> ({n.event}) : {link}"


def send_notices(notices):
    return _deliver([_notice(n) for n in notices if n.email])
