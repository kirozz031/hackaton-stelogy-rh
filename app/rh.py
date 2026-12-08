import json
import re
import unicodedata
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from app.contract import CHECK_ROLE_INCONNU, CHOICE_TYPES, FIELD_TYPES, validate_form
from app.forms import EMAIL_RE

STALE = "Point à vérifier introuvable : la page n'était peut-être plus à jour."
FIELD_ACTIONS = frozenset({"label", "required", "delete_field", "confirm_field", "set_type", "set_condition"})


class EditError(Exception):
    def __init__(self, *errors):
        super().__init__("\n".join(errors))
        self.errors = list(errors)


def pending_checks(definition):
    checks = [(f["label"], f["check"], "confirm_field", f["key"], -1) for f in definition["fields"] if f.get("check")]
    checks += [(f"Signataire {s['role']}", s["check"], "confirm_signer", "", i)
               for i, s in enumerate(definition["signers"]) if s.get("check")]
    checks += [("Formulaire", note, "confirm_note", "", i) for i, note in enumerate(definition.get("notes", []))]
    return checks


def condition_json(cond):
    return json.dumps(cond, ensure_ascii=False, sort_keys=True) if cond else ""


def condition_options(fields):
    options = []
    for f in fields:
        if f["type"] == "yes_no":
            pairs = [("eq", True, "Oui"), ("eq", False, "Non")]
        elif f["type"] in CHOICE_TYPES:
            op = "contains" if f["type"] == "multiple_choice" else "eq"
            pairs = [(op, c["value"], c["label"]) for c in f["options"]["choices"]]
        else:
            continue
        for op, value, label in pairs:
            options.append({
                "value": condition_json({"field": f["key"], "op": op, "value": value}),
                "label": f"{f['label']} {'contient' if op == 'contains' else '='} {label}",
                "field": f["key"],
            })
    return options


def _slug(text, prefix="champ"):
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    key = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")[:40].rstrip("_")
    return key if key[:1].isalpha() else f"{prefix}_{key}".rstrip("_")


def _unique(base, taken):
    key, n = base, 2
    while key in taken:
        key, n = f"{base}_{n}", n + 1
    return key


def _parse_choices(text, previous=()):
    labels = [label for label in (" ".join(line.split()) for line in text.splitlines()) if label]
    if len(set(labels)) != len(labels):
        raise EditError("Deux choix ont le même libellé.")
    known = {c["label"]: c["value"] for c in previous}
    taken = {known[label] for label in labels if label in known}
    choices = []
    for label in labels:
        value = known.get(label)
        if value is None:
            value = _unique(_slug(label, "choix"), taken)
            taken.add(value)
        choices.append({"value": value, "label": label})
    return choices


def _confirm(definition, label, text):
    definition.setdefault("reviewed", []).append(
        {"label": label, "check": text, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    )


def _edit_field(fields, field, action, p):
    if action == "label":
        label = " ".join(p.get("label", "").split())
        if not label:
            raise EditError("Le libellé ne peut pas être vide.")
        field["label"] = label
    elif action == "required":
        field["required"] = not field["required"]
    elif action == "set_type":
        new = p.get("type", "")
        if field["type"] == "table" or new == "table":
            raise EditError("Un tableau garde sa structure : supprimez-le ou gardez son type.")
        if new not in FIELD_TYPES:
            raise EditError("Type de champ inconnu.")
        if new in CHOICE_TYPES:
            old = field["options"]["choices"] if field["type"] in CHOICE_TYPES else []
            text = p.get("choices", "")
            choices = _parse_choices(text, old) if text.strip() else old
            if not choices:
                raise EditError("Indiquez les choix possibles, un par ligne.")
            field["options"] = {"choices": choices}
        else:
            field.pop("options", None)
        field["type"] = new
    elif action == "set_condition":
        raw = p.get("condition", "")
        if raw == "keep":
            return
        if not raw:
            field.pop("visible_if", None)
            return
        try:
            cond = json.loads(raw)
        except ValueError:
            cond = None
        if not isinstance(cond, dict):
            raise EditError("Condition illisible.")
        field["visible_if"] = cond
    else:
        dependents = [f["label"] for f in fields if (f.get("visible_if") or {}).get("field") == field["key"]]
        if dependents:
            raise EditError(
                f"Impossible de supprimer « {field['label']} » : l'affichage de "
                f"{', '.join(f'« {d} »' for d in dependents)} en dépend."
            )
        if len(fields) == 1:
            raise EditError("Le formulaire doit garder au moins un champ.")
        fields.remove(field)


def _add_field(fields, p):
    label, ftype = " ".join(p.get("label", "").split()), p.get("type", "")
    if not label:
        raise EditError("Indiquez le libellé du nouveau champ.")
    if ftype not in FIELD_TYPES or ftype == "table":
        raise EditError("Choisissez le type du nouveau champ (un tableau ne se crée pas ici).")
    field = {"key": _unique(_slug(label), {f["key"] for f in fields}), "label": label, "type": ftype,
             "required": p.get("required") == "on"}
    if ftype in CHOICE_TYPES:
        field["options"] = {"choices": _parse_choices(p.get("choices", ""))}
        if not field["options"]["choices"]:
            raise EditError("Indiquez les choix possibles, un par ligne.")
    after = p.get("after", "")
    pos = len(fields) if not after else next((i + 1 for i, f in enumerate(fields) if f["key"] == after), None)
    if pos is None:
        raise EditError("Champ de référence introuvable : la page n'était peut-être plus à jour.")
    if pos and fields[pos - 1].get("group"):
        field["group"] = fields[pos - 1]["group"]
    fields.insert(pos, field)


def _apply(definition, action, p, index, known_roles):
    fields, signers = definition["fields"], definition["signers"]
    if action == "confirm_signer":
        if not 0 <= index < len(signers) or not signers[index].get("check"):
            raise EditError(STALE)
        _confirm(definition, f"Signataire {signers[index]['role']}", signers[index].pop("check"))
    elif action == "confirm_note":
        notes = definition.get("notes", [])
        if not 0 <= index < len(notes):
            raise EditError(STALE)
        _confirm(definition, "Formulaire", notes.pop(index))
    elif action == "title":
        title = " ".join(p.get("title", "").split())
        if not title:
            raise EditError("Le titre ne peut pas être vide.")
        definition["title"] = title
    elif action == "set_validator":
        role = p.get("role", "")
        if role not in known_roles:
            raise EditError(f"Le rôle « {role} » n'existe pas dans le référentiel.")
        definition["validator"] = role
    elif action in FIELD_ACTIONS:
        key = p.get("key", "")
        field = next((f for f in fields if f["key"] == key), None)
        if field is None:
            raise EditError(f"Champ « {key} » introuvable.")
        if action == "confirm_field":
            if not field.get("check"):
                raise EditError(STALE)
            _confirm(definition, field["label"], field.pop("check"))
        else:
            _edit_field(fields, field, action, p)
    elif action == "add_field":
        _add_field(fields, p)
    elif action == "remove_signer":
        if not 0 <= index < len(signers):
            raise EditError("Signataire introuvable.")
        del signers[index]
    elif action == "move_signer":
        other = index + (-1 if p.get("direction") == "up" else 1)
        if not (0 <= index < len(signers) and 0 <= other < len(signers)):
            raise EditError("Signataire introuvable.")
        signers[index], signers[other] = signers[other], signers[index]
    elif action == "add_signer":
        role = p.get("role", "")
        if role not in known_roles:
            raise EditError(f"Le rôle « {role} » n'existe pas dans le référentiel.")
        if any(s["role"] == role for s in signers):
            raise EditError(f"« {role} » est déjà signataire.")
        signers.append({"role": role})
    else:
        raise EditError(f"Action inconnue : {action}.")


def _lock_draft(conn, template_id):
    row = conn.execute(
        "SELECT status, definition FROM templates WHERE id = %s FOR UPDATE", (template_id,)
    ).fetchone()
    if row is None:
        raise EditError("Modèle introuvable.")
    if row["status"] != "draft":
        raise EditError("Cette version est publiée : créez une nouvelle version pour la modifier.")
    return row["definition"]


def _roles(conn):
    return {r["role"] for r in conn.execute("SELECT role FROM role_holders")}


def _save(conn, template_id, definition):
    conn.execute("UPDATE templates SET definition = %s, title = %s WHERE id = %s",
                 (Jsonb(definition), definition["title"].strip(), template_id))


def edit_template(conn, template_id, action, **params):
    try:
        index = int(params.get("index", -1))
    except (TypeError, ValueError):
        index = -1
    with conn.transaction():
        definition = _lock_draft(conn, template_id)
        known = _roles(conn) if action in ("add_signer", "set_validator") else set()
        _apply(definition, action, params, index, known)
        problems = validate_form(definition)
        if problems:
            raise EditError(*problems)
        _save(conn, template_id, definition)


def new_version(conn, template_id):
    with conn.transaction():
        tpl = conn.execute(
            "SELECT family_id, status FROM templates WHERE id = %s FOR UPDATE", (template_id,)
        ).fetchone()
        if tpl is None:
            raise EditError("Modèle introuvable.")
        draft = conn.execute(
            "SELECT id FROM templates WHERE family_id = %s AND status = 'draft'", (tpl["family_id"],)
        ).fetchone()
        if draft is not None:
            return draft["id"]
        if tpl["status"] != "published":
            raise EditError("Une nouvelle version se crée à partir de la version publiée.")
        return conn.execute(
            "INSERT INTO templates (family_id, version, source_filename, source_document_id, title, definition) "
            "SELECT family_id, (SELECT max(version) + 1 FROM templates WHERE family_id = %(f)s), "
            "source_filename, source_document_id, title, definition FROM templates WHERE id = %(id)s RETURNING id",
            {"f": tpl["family_id"], "id": template_id},
        ).fetchone()["id"]


def _holder(role, name, email):
    role, name, email = " ".join(role.split()), " ".join(name.split()), email.strip()
    errors = []
    if not role or len(role) > 100:
        errors.append("Rôle invalide.")
    if not name or len(name) > 200:
        errors.append("Indiquez le nom de la personne.")
    if not EMAIL_RE.fullmatch(email) or len(email) > 254:
        errors.append("Indiquez une adresse e-mail valide.")
    if errors:
        raise EditError(*errors)
    return role, name, email


def add_role(conn, role, name, email):
    role, name, email = _holder(role, name, email)
    with conn.transaction():
        if conn.execute(
            "INSERT INTO role_holders (role, name, email) VALUES (%s, %s, %s) ON CONFLICT (role) DO NOTHING",
            (role, name, email),
        ).rowcount == 0:
            raise EditError(f"« {role} » est déjà dans le référentiel.")
        drafts = conn.execute(
            "SELECT id, definition FROM templates WHERE status = 'draft' AND definition -> 'signers' @> %s "
            "FOR UPDATE",
            (Jsonb([{"role": role, "check": CHECK_ROLE_INCONNU}]),),
        ).fetchall()
        for draft in drafts:
            definition = draft["definition"]
            for signer in definition["signers"]:
                if signer["role"] == role and signer.get("check") == CHECK_ROLE_INCONNU:
                    _confirm(definition, f"Signataire {role}", signer.pop("check"))
            _save(conn, draft["id"], definition)


def update_role(conn, role, name, email):
    role, name, email = _holder(role, name, email)
    if conn.execute("UPDATE role_holders SET name = %s, email = %s WHERE role = %s", (name, email, role)).rowcount == 0:
        raise EditError(f"Le rôle « {role} » n'existe pas dans le référentiel.")


def replace_signers(conn, template_id, roles):
    with conn.transaction():
        definition = _lock_draft(conn, template_id)
        definition["signers"] = [{"role": r} for r in roles]
        _save(conn, template_id, definition)


def confirm_all_checks(conn, template_id):
    with conn.transaction():
        definition = _lock_draft(conn, template_id)
        for label, text, *_ in pending_checks(definition):
            _confirm(definition, label, text)
        for item in definition["fields"] + definition["signers"]:
            item.pop("check", None)
        definition["notes"] = []
        _save(conn, template_id, definition)


def publish_template(conn, template_id):
    with conn.transaction():
        definition = _lock_draft(conn, template_id)
        problems = validate_form(definition)
        pending = len(pending_checks(definition))
        if pending:
            problems.append(f"{pending} point(s) à vérifier : marquez-les comme vérifiés avant de publier.")
        known = _roles(conn)
        problems += [
            f"Le signataire « {s['role']} » n'existe pas dans le référentiel : ajoutez-le ou retirez-le pour publier."
            for s in definition["signers"] if s["role"] not in known
        ]
        if not definition.get("validator"):
            problems.append("Choisissez qui valide les formulaires soumis avant de publier.")
        elif definition["validator"] not in known:
            problems.append(f"Le validateur « {definition['validator']} » n'existe pas dans le référentiel.")
        if problems:
            raise EditError(*problems)
        conn.execute(
            "UPDATE templates SET status = 'archived' WHERE status = 'published' "
            "AND family_id = (SELECT family_id FROM templates WHERE id = %s)",
            (template_id,),
        )
        conn.execute(
            "UPDATE templates SET status = 'published', published_at = now() WHERE id = %s", (template_id,)
        )
