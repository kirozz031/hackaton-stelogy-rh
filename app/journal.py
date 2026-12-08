import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

DECISIONS = frozenset({"validated", "signed", "refused"})
FINAL_EVENT = {"signed": "completed", "validation_refused": "refused", "signature_refused": "refused",
               "cancelled": "cancelled"}


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def content_hash(template_id, definition, requester_name, requester_email, answers):
    return hashlib.sha256(canonical({
        "template_id": str(template_id), "definition": definition, "requester_name": requester_name,
        "requester_email": requester_email, "answers": answers,
    })).digest()


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _event_hash(prev, submission_id, at, event, actor, detail):
    body = canonical({"submission": str(submission_id), "at": at.astimezone(timezone.utc).isoformat(),
                      "event": event, "actor": actor, "detail": detail})
    return hashlib.sha256((prev or b"") + body).digest()


def log(conn, submission_id, event, actor="", **detail):
    prev = conn.execute(
        "SELECT hash FROM events WHERE submission_id = %s ORDER BY id DESC LIMIT 1", (submission_id,)
    ).fetchone()
    at = datetime.now(timezone.utc)
    digest = _event_hash(prev and bytes(prev["hash"]), submission_id, at, event, actor, detail)
    conn.execute(
        "INSERT INTO events (submission_id, at, event, actor, detail, hash) VALUES (%s, %s, %s, %s, %s, %s)",
        (submission_id, at, event, actor, Jsonb(detail), digest),
    )


def entries(conn, submission_id):
    return conn.execute(
        "SELECT at, event, actor, detail, hash FROM events WHERE submission_id = %s ORDER BY id", (submission_id,)
    ).fetchall()


@dataclass
class Integrity:
    checked: bool
    problems: list = field(default_factory=list)
    fingerprint: str = ""

    @property
    def ok(self):
        return self.checked and not self.problems


def verify(sub, steps, events, folder):
    if sub["content_hash"] is None:
        return Integrity(False)
    stored, problems = bytes(sub["content_hash"]), []
    if content_hash(sub["template_id"], sub["definition"], sub["requester_name"], sub["requester_email"],
                    sub["answers"]) != stored:
        problems.append("Le contenu du dossier ne correspond plus à son empreinte.")
    for key, value in sub["answers"].items():
        if isinstance(value, dict) and "sha256" in value:
            path = folder / key
            if not path.is_file() or file_sha256(path) != value["sha256"]:
                problems.append(f"La pièce jointe « {value['filename']} » a été modifiée ou supprimée.")
    prev = None
    for e in events:
        prev = _event_hash(prev, sub["id"], e["at"], e["event"], e["actor"], e["detail"])
        if prev != bytes(e["hash"]):
            problems.append("Le journal a été modifié.")
            break
    if not events or events[0]["event"] != "submitted" or events[0]["detail"].get("content_hash") != stored.hex():
        problems.append("Le journal ne correspond pas à l'empreinte du dossier.")
    decided = {s["position"] for s in steps if s["signed_at"] or s["refused_at"]}
    if decided != {e["detail"].get("position") for e in events if e["event"] in DECISIONS}:
        problems.append("Les décisions du circuit ne correspondent pas au journal.")
    expected = FINAL_EVENT.get(sub["status"])
    if expected and not any(e["event"] == expected for e in events):
        problems.append("L'état du dossier ne correspond pas au journal.")
    return Integrity(True, problems, stored.hex())
