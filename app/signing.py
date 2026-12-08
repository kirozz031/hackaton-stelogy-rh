import hashlib
import re
import secrets
from dataclasses import dataclass, field

from psycopg.types.json import Jsonb

from app import journal

LINK_DAYS = 7
DEFAULT_VALIDATOR = "DRH"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
MAX_REASON = 1000
PENDING = ("pending_validation", "pending_signature")
REFUSED_STATUS = {"validation": "validation_refused", "signature": "signature_refused"}
SYSTEM, RH = "Système", "RH"

_MY_TURN = (
    "s.status = CASE g.kind WHEN 'validation' THEN 'pending_validation' ELSE 'pending_signature' END "
    "AND NOT EXISTS (SELECT 1 FROM signatures p "
    "WHERE p.submission_id = g.submission_id AND p.position < g.position AND p.signed_at IS NULL)"
)


class SubmissionError(Exception):
    pass


@dataclass(frozen=True)
class Invitation:
    token: str
    signer_name: str
    signer_email: str
    role: str
    kind: str
    title: str
    requester_name: str
    submission_id: str = ""


@dataclass(frozen=True)
class Notice:
    email: str
    requester_name: str
    title: str
    submission_id: str
    event: str
    role: str = ""
    reason: str = ""
    fingerprint: str = ""


@dataclass
class Outcome:
    invitations: list = field(default_factory=list)
    notices: list = field(default_factory=list)


def token_hash(token):
    return hashlib.sha256(token.encode()).digest()


def _new_link(conn, step_id, sid, title, requester_name, only_if_new=True):
    token = secrets.token_urlsafe(32)
    row = conn.execute(
        "UPDATE signatures SET token_hash = %s, expires_at = now() + make_interval(days => %s), sent_at = NULL "
        f"WHERE id = %s {'AND token_hash IS NULL ' if only_if_new else ''}"
        "RETURNING position, role, kind, signer_name, signer_email, expires_at",
        (token_hash(token), LINK_DAYS, step_id),
    ).fetchone()
    if row is None:
        return None
    journal.log(conn, sid, "invited", SYSTEM, position=row["position"], role=row["role"], kind=row["kind"],
                name=row["signer_name"], email=row["signer_email"], expires_at=row["expires_at"].isoformat())
    return Invitation(token, row["signer_name"], row["signer_email"], row["role"], row["kind"], title,
                      requester_name, str(sid))


def _lock(conn, sid):
    return conn.execute(
        "SELECT s.id, s.status, s.requester_name, s.requester_email, s.content_hash, "
        "COALESCE(s.definition ->> 'title', t.title) AS title "
        "FROM submissions s JOIN templates t ON t.id = s.template_id WHERE s.id = %s FOR UPDATE OF s",
        (sid,),
    ).fetchone()


def create_submission(conn, submission_id, template, requester_name, requester_email, answers, from_draft=False):
    definition = template["definition"]
    steps = [("validation", definition.get("validator") or DEFAULT_VALIDATOR)]
    steps += [("signature", s["role"]) for s in definition["signers"]]
    roles = sorted({role for _, role in steps})
    digest = journal.content_hash(template["id"], definition, requester_name, requester_email, answers)
    with conn.transaction():
        holders = {
            r["role"]: r
            for r in conn.execute("SELECT role, name, email FROM role_holders WHERE role = ANY(%s)", (roles,))
        }
        missing = [r for r in roles if r not in holders]
        if missing:
            raise SubmissionError(f"Rôle(s) absent(s) de role_holders : {', '.join(missing)}.")
        values = (template["id"], requester_name, requester_email, Jsonb(answers), Jsonb(definition), digest,
                  submission_id)
        if from_draft:
            if conn.execute(
                "UPDATE submissions SET template_id = %s, requester_name = %s, requester_email = %s, answers = %s, "
                "definition = %s, content_hash = %s, status = 'pending_validation', submitted_at = now() "
                "WHERE id = %s AND status = 'draft'",
                values,
            ).rowcount != 1:
                raise SubmissionError("Ce brouillon a déjà été envoyé.")
        else:
            conn.execute(
                "INSERT INTO submissions (template_id, requester_name, requester_email, answers, definition, "
                "content_hash, id, status, submitted_at) VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending_validation', now())",
                values,
            )
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO signatures (submission_id, position, kind, role, signer_name, signer_email) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                [
                    (submission_id, position, kind, role, holders[role]["name"], holders[role]["email"])
                    for position, (kind, role) in enumerate(steps, 1)
                ],
            )
        journal.log(conn, submission_id, "submitted", requester_name, content_hash=digest.hex(),
                    version=template.get("version", 1))
        first = conn.execute(
            "SELECT id FROM signatures WHERE submission_id = %s AND position = 1", (submission_id,)
        ).fetchone()
        return [_new_link(conn, first["id"], submission_id, template["title"], requester_name)]


def record_sending(conn, invitations, sent):
    if not invitations:
        return
    ok = {inv.token for inv in sent}
    with conn.transaction():
        for sid in sorted({inv.submission_id for inv in invitations}):
            _lock(conn, sid)
        if ok:
            conn.execute("UPDATE signatures SET sent_at = now() WHERE token_hash = ANY(%s)",
                         ([token_hash(t) for t in ok],))
        for inv in invitations:
            journal.log(conn, inv.submission_id, "email_sent" if inv.token in ok else "email_failed", SYSTEM,
                        role=inv.role, kind=inv.kind, name=inv.signer_name, email=inv.signer_email)


def find(conn, token):
    if not TOKEN_RE.fullmatch(token):
        return None
    return conn.execute(
        "SELECT g.submission_id, g.kind, g.role, g.signer_name, g.signed_at, g.refused_at, g.refusal_reason, "
        f"s.status, g.expires_at <= now() AS expired, {_MY_TURN} AS my_turn "
        "FROM signatures g JOIN submissions s ON s.id = g.submission_id WHERE g.token_hash = %s",
        (token_hash(token),),
    ).fetchone()


def decide(conn, token, approve, reason=""):
    if not TOKEN_RE.fullmatch(token):
        return None
    th = token_hash(token)
    reason = " ".join(reason.split())[:MAX_REASON] if not approve else ""
    with conn.transaction():
        step = conn.execute("SELECT submission_id FROM signatures WHERE token_hash = %s", (th,)).fetchone()
        if step is None:
            return None
        sub = _lock(conn, step["submission_id"])
        decided = conn.execute(
            "UPDATE signatures g SET signed_at = CASE WHEN %(ok)s THEN now() END, "
            "refused_at = CASE WHEN %(ok)s THEN NULL ELSE now() END, refusal_reason = NULLIF(%(reason)s, '') "
            "FROM submissions s WHERE s.id = g.submission_id AND g.token_hash = %(th)s "
            "AND g.signed_at IS NULL AND g.refused_at IS NULL AND g.expires_at > now() "
            f"AND {_MY_TURN} RETURNING g.position, g.kind, g.role, g.signer_name",
            {"ok": approve, "reason": reason, "th": th},
        ).fetchone()
        if decided is None:
            return None
        outcome, sid = Outcome(), sub["id"]
        fingerprint = bytes(sub["content_hash"]).hex() if sub["content_hash"] else ""
        event = "refused" if not approve else "validated" if decided["kind"] == "validation" else "signed"
        journal.log(conn, sid, event, f"{decided['signer_name']} ({decided['role']})", position=decided["position"],
                    role=decided["role"], kind=decided["kind"], reason=reason, content_hash=fingerprint)

        def notice(status):
            return Notice(sub["requester_email"], sub["requester_name"], sub["title"], str(sid), status,
                          decided["role"], reason, fingerprint)

        if not approve:
            status = REFUSED_STATUS[decided["kind"]]
            conn.execute("UPDATE submissions SET status = %s WHERE id = %s", (status, sid))
            outcome.notices.append(notice(status))
            return outcome
        if decided["kind"] == "validation":
            conn.execute("UPDATE submissions SET status = 'pending_signature' WHERE id = %s", (sid,))
        following = conn.execute(
            "SELECT id FROM signatures WHERE submission_id = %s AND position > %s ORDER BY position LIMIT 1",
            (sid, decided["position"]),
        ).fetchone()
        if following is not None:
            invitation = _new_link(conn, following["id"], sid, sub["title"], sub["requester_name"])
            outcome.invitations += [invitation] if invitation else []
        else:
            conn.execute("UPDATE submissions SET status = 'signed', signed_at = now() WHERE id = %s", (sid,))
            journal.log(conn, sid, "completed", SYSTEM, content_hash=fingerprint)
            outcome.notices.append(notice("signed"))
    return outcome


def _active_step(conn, sid):
    return conn.execute(
        "SELECT id, role, signer_name FROM signatures WHERE submission_id = %s AND signed_at IS NULL "
        "ORDER BY position LIMIT 1",
        (sid,),
    ).fetchone()


def resend(conn, submission_id):
    with conn.transaction():
        sub = _lock(conn, submission_id)
        if sub is None or sub["status"] not in PENDING:
            raise SubmissionError("Ce dossier n'attend plus de décision : aucun lien à renvoyer.")
        step = _active_step(conn, submission_id)
        journal.log(conn, submission_id, "resent", RH, role=step["role"], name=step["signer_name"])
        return _new_link(conn, step["id"], submission_id, sub["title"], sub["requester_name"], only_if_new=False)


def cancel(conn, submission_id, reason=""):
    reason = " ".join(reason.split())[:MAX_REASON]
    with conn.transaction():
        sub = _lock(conn, submission_id)
        if sub is None or sub["status"] not in PENDING:
            raise SubmissionError("Seul un dossier en attente de validation ou de signature peut être annulé.")
        conn.execute("UPDATE submissions SET status = 'cancelled' WHERE id = %s", (submission_id,))
        journal.log(conn, submission_id, "cancelled", RH, reason=reason)
        return Notice(sub["requester_email"], sub["requester_name"], sub["title"], str(submission_id), "cancelled",
                      reason=reason)
