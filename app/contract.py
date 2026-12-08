import re

from psycopg.types.json import Jsonb

FIELD_TYPES = frozenset({
    "short_text", "long_text", "date", "number", "amount", "yes_no",
    "single_choice", "multiple_choice", "table", "attachment",
})
CHOICE_TYPES = frozenset({"single_choice", "multiple_choice"})
COLUMN_TYPES = frozenset({"short_text", "long_text", "date", "number", "amount", "yes_no", "single_choice"})
OPS = frozenset({"eq", "in", "contains"})
KEY_RE = re.compile(r"[a-z][a-z0-9_]*")
CHECK_ROLE_INCONNU = "Rôle absent du référentiel : à ajouter ou à retirer."


class ContractError(Exception):
    def __init__(self, errors):
        super().__init__("\n".join(errors))
        self.errors = errors


def _text(value):
    return isinstance(value, str) and value.strip() != ""


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_key(value):
    return isinstance(value, str) and KEY_RE.fullmatch(value) is not None


def validate_contract(contract):
    if not isinstance(contract, dict):
        return ["La racine du JSON doit être un objet."]
    errors = []
    if not _text(contract.get("source_filename")):
        errors.append("source_filename manquant ou vide.")
    forms = contract.get("forms")
    if not isinstance(forms, list) or not forms:
        errors.append("forms doit être une liste non vide.")
        return errors
    for i, form in enumerate(forms, 1):
        errors += validate_form(form, f"Formulaire {i}")
    return errors


def validate_form(form, where="Formulaire"):
    if not isinstance(form, dict):
        return [f"{where} : doit être un objet."]
    errors = []
    if not _text(form.get("title")):
        errors.append(f"{where} : title manquant ou vide.")

    fields = form.get("fields")
    if not isinstance(fields, list) or not fields:
        errors.append(f"{where} : fields doit être une liste non vide.")
        fields = []
    by_key = {}
    for i, field in enumerate(fields, 1):
        at = f"{where}, champ {i}"
        if not isinstance(field, dict):
            errors.append(f"{at} : doit être un objet.")
            continue
        key = field.get("key")
        if not _is_key(key):
            errors.append(f"{at} : key « {key} » invalide (snake_case attendu).")
        elif key in by_key:
            errors.append(f"{at} : key « {key} » en double.")
        else:
            by_key[key] = field
            at = f"{where}, champ « {key} »"
        errors += field_errors(field, at)

    condition_errors = []
    for key, field in by_key.items():
        if field.get("visible_if") is not None:
            condition_errors += check_condition(field, by_key, f"{where}, champ « {key} »")
    errors += condition_errors or check_cycles(by_key, where)

    signers = form.get("signers")
    if not isinstance(signers, list):
        errors.append(f"{where} : signers doit être une liste.")
    else:
        roles = set()
        for signer in signers:
            if not isinstance(signer, dict) or not _text(signer.get("role")):
                errors.append(f"{where} : chaque signataire doit avoir un role.")
                continue
            if signer["role"] in roles:
                errors.append(f"{where} : signataire « {signer['role']} » en double.")
            roles.add(signer["role"])
            if signer.get("check") is not None and not isinstance(signer["check"], str):
                errors.append(f"{where}, signataire « {signer['role']} » : check doit être un texte.")

    ignored = form.get("ignored", [])
    if not isinstance(ignored, list) or not all(
        isinstance(item, dict) and isinstance(item.get("text"), str) and isinstance(item.get("reason"), str)
        for item in ignored
    ):
        errors.append(f"{where} : ignored doit être une liste de {{text, reason}}.")
    notes = form.get("notes", [])
    if not isinstance(notes, list) or not all(_text(note) for note in notes):
        errors.append(f"{where} : notes doit être une liste de textes.")
    if form.get("validator") is not None and not _text(form["validator"]):
        errors.append(f"{where} : validator doit être un rôle (texte non vide).")
    return errors


def field_errors(field, at):
    errors = []
    if not _text(field.get("label")):
        errors.append(f"{at} : label manquant.")
    ftype = field.get("type")
    if ftype not in FIELD_TYPES:
        errors.append(f"{at} : type « {ftype} » inconnu.")
    if not isinstance(field.get("required"), bool):
        errors.append(f"{at} : required doit valoir true ou false.")
    if field.get("group") is not None and not _text(field["group"]):
        errors.append(f"{at} : group doit être un texte non vide.")
    if field.get("check") is not None and not isinstance(field["check"], str):
        errors.append(f"{at} : check doit être un texte.")
    return errors + _check_options(field, ftype, at)


def _check_choices(choices, at, name):
    if not isinstance(choices, list) or not choices:
        return [f"{at} : {name} doit être une liste non vide."]
    errors, seen, malformed = [], set(), False
    for choice in choices:
        if not isinstance(choice, dict) or not _text(choice.get("value")) or not _text(choice.get("label")):
            malformed = True
        elif choice["value"] in seen:
            errors.append(f"{at} : choix « {choice['value']} » en double.")
        else:
            seen.add(choice["value"])
    if malformed:
        errors.insert(0, f"{at} : chaque choix doit avoir une value et un label, en texte non vide.")
    return errors


def _check_options(field, ftype, at):
    options = field.get("options")
    if ftype in CHOICE_TYPES:
        return _check_choices(options.get("choices") if isinstance(options, dict) else None, at, "options.choices")
    if ftype == "table":
        columns = options.get("columns") if isinstance(options, dict) else None
        if not isinstance(columns, list) or not columns:
            return [f"{at} : options.columns doit être une liste non vide."]
        errors, seen = [], set()
        for column in columns:
            if not isinstance(column, dict) or not _is_key(column.get("key")) or not _text(column.get("label")):
                errors.append(f"{at} : chaque colonne doit avoir une key (snake_case) et un label.")
                continue
            if column["key"] in seen:
                errors.append(f"{at} : colonne « {column['key']} » en double.")
            seen.add(column["key"])
            if column.get("type") not in COLUMN_TYPES:
                errors.append(
                    f"{at} : type de colonne « {column.get('type')} » non pris en charge "
                    f"({', '.join(sorted(COLUMN_TYPES))})."
                )
            elif column["type"] == "single_choice":
                errors += _check_choices(column.get("choices"), f"{at}, colonne « {column['key']} »", "choices")
        rows = options.get("rows")
        if rows is not None:
            if not isinstance(rows, list) or not rows or not all(
                isinstance(row, dict) and _is_key(row.get("key")) and _text(row.get("label")) for row in rows
            ):
                errors.append(f"{at} : options.rows doit être une liste de {{key, label}}.")
            elif len({row["key"] for row in rows}) != len(rows):
                errors.append(f"{at} : options.rows contient des key en double.")
        return errors
    return []


def check_condition(field, by_key, at):
    cond = field["visible_if"]
    if not isinstance(cond, dict):
        return [f"{at} : visible_if doit être un objet {{field, op, value}}."]
    target, op, value = cond.get("field"), cond.get("op"), cond.get("value")
    if target == field["key"]:
        return [f"{at} : visible_if ne peut pas pointer sur le champ lui-même."]
    source = by_key.get(target) if isinstance(target, str) else None
    if source is None:
        return [f"{at} : visible_if pointe sur « {target} », qui n'existe pas."]
    if op not in OPS:
        return [f"{at} : op « {op} » inconnu (eq, in ou contains)."]
    if op == "in" and (not isinstance(value, list) or not value):
        return [f"{at} : avec op « in », value doit être une liste non vide."]
    values = value if op == "in" else [value]
    stype = source.get("type")
    if (op == "contains") != (stype == "multiple_choice"):
        return [f"{at} : op « contains » s'utilise sur un choix multiple, et seulement lui."]

    if stype in CHOICE_TYPES:
        options = source.get("options")
        choices = options.get("choices") if isinstance(options, dict) else None
        known = [c.get("value") for c in choices if isinstance(c, dict)] if isinstance(choices, list) else []
        unknown = [str(v) for v in values if v not in known]
        if unknown:
            return [f"{at} : valeur de condition absente des choix de « {target} » : {', '.join(unknown)}."]
    elif stype == "yes_no":
        if not all(isinstance(v, bool) for v in values):
            return [f"{at} : la condition sur « {target} » (oui/non) attend true ou false."]
    elif stype in ("number", "amount"):
        if not all(_number(v) for v in values):
            return [f"{at} : la condition sur « {target} » attend un nombre."]
    elif stype in ("short_text", "long_text", "date"):
        if not all(isinstance(v, str) for v in values):
            return [f"{at} : la condition sur « {target} » attend un texte."]
    else:
        return [f"{at} : un champ de type « {stype} » ne peut pas servir de condition."]
    return []


def check_cycles(by_key, where):
    errors, reported = [], set()
    for start in by_key:
        seen, key = set(), start
        while key in by_key and by_key[key].get("visible_if") is not None:
            if key in seen:
                if not seen & reported:
                    errors.append(f"{where} : conditions d'affichage circulaires autour de « {key} ».")
                reported |= seen
                break
            seen.add(key)
            key = by_key[key]["visible_if"]["field"]
    return errors


def import_contract(conn, contract, source=None):
    errors = validate_contract(contract)
    if errors:
        raise ContractError(errors)
    with conn.transaction():
        source_id = None
        if source is not None:
            source_id = conn.execute(
                "INSERT INTO source_documents (filename, content) VALUES (%s, %s) RETURNING id",
                (contract["source_filename"], source),
            ).fetchone()["id"]
        return [
            str(conn.execute(
                "INSERT INTO templates (source_filename, source_document_id, title, definition) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                (contract["source_filename"], source_id, form["title"].strip(),
                 Jsonb({**form, "ignored": form.get("ignored", []), "notes": form.get("notes", [])})),
            ).fetchone()["id"])
            for form in contract["forms"]
        ]
