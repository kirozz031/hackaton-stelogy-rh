import math
import re
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.datastructures import UploadFile

MAX_UPLOAD = 5 * 1024 * 1024
_ZIP, _JPEG = b"PK\x03\x04", b"\xff\xd8\xff"
UPLOAD_FORMATS = {
    ".pdf": b"%PDF-", ".jpg": _JPEG, ".jpeg": _JPEG, ".png": b"\x89PNG\r\n\x1a\n", ".docx": _ZIP, ".xlsx": _ZIP,
}
UPLOAD_ACCEPT = ",".join(UPLOAD_FORMATS)
UPLOAD_HINT = "PDF, JPG, PNG, Word (.docx) ou Excel (.xlsx), 5 Mo maximum."
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_TABLE_ROWS = 50
PARIS = ZoneInfo("Europe/Paris")
NBSP = " "


class Invalid(ValueError):
    pass


def blocks(fields):
    out = []
    for field in fields:
        group = field.get("group")
        if out and out[-1][0] == group:
            out[-1][1].append(field)
        else:
            out.append((group, [field]))
    return out


def condition_met(cond, answer):
    if answer is None:
        return False
    op, value = cond["op"], cond["value"]
    if op == "eq":
        return answer == value
    if op == "in":
        return answer in value
    return isinstance(answer, list) and value in answer


def visible_keys(fields, answers):
    by_key = {f["key"]: f for f in fields}
    memo = {}

    def visible(key):
        if key not in memo:
            cond = by_key[key].get("visible_if")
            memo[key] = cond is None or (visible(cond["field"]) and condition_met(cond, answers.get(cond["field"])))
        return memo[key]

    return {key for key in by_key if visible(key)}


def choice_values(field):
    return [c["value"] for c in field["options"]["choices"]]


def _number(raw):
    if isinstance(raw, bool):
        raise Invalid("Nombre attendu.")
    if isinstance(raw, str):
        try:
            raw = float(raw.replace(",", "."))
        except ValueError:
            raise Invalid("Nombre attendu.") from None
    if not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise Invalid("Nombre attendu.")
    return raw


def clean_scalar(ftype, raw, field=None):
    if raw is None or raw == "":
        return None
    if ftype in ("short_text", "long_text"):
        if not isinstance(raw, str):
            raise Invalid("Texte attendu.")
        return raw.strip() or None
    if ftype == "date":
        if not isinstance(raw, str) or len(raw) != 10:
            raise Invalid("Date invalide.")
        try:
            date.fromisoformat(raw)
        except ValueError:
            raise Invalid("Date invalide.") from None
        return raw
    if ftype == "number":
        x = _number(raw)
        return int(x) if float(x).is_integer() else x
    if ftype == "amount":
        return round(_number(raw), 2)
    if ftype == "yes_no":
        if not isinstance(raw, bool):
            raise Invalid("Répondez Oui ou Non.")
        return raw
    if ftype == "single_choice":
        if raw not in choice_values(field):
            raise Invalid("Choix invalide.")
        return raw
    if ftype == "multiple_choice":
        allowed = choice_values(field)
        if not isinstance(raw, list) or any(v not in allowed for v in raw):
            raise Invalid("Choix invalide.")
        return [v for v in allowed if v in raw] or None
    raise Invalid("Type de champ non géré.")


def _as_fields(columns):
    return [{**c, "options": {"choices": c["choices"]}} if c["type"] == "single_choice" else c for c in columns]


def clean_table(field, raw):
    if raw is None:
        return None
    columns, rows = _as_fields(field["options"]["columns"]), field["options"].get("rows")
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise Invalid("Tableau invalide.")
    if rows is not None and len(raw) != len(rows):
        raise Invalid("Tableau invalide.")
    if rows is None and len(raw) > MAX_TABLE_ROWS:
        raise Invalid(f"{MAX_TABLE_ROWS} lignes au maximum.")
    table = []
    for row in raw:
        cells = {}
        for col in columns:
            try:
                cells[col["key"]] = clean_scalar(col["type"], row.get(col["key"]), col)
            except Invalid as e:
                raise Invalid(f"Colonne « {col['label']} » : {e}") from None
        table.append(cells)
    if rows is None:
        table = [r for r in table if any(v is not None for v in r.values())]
    return table if any(v is not None for r in table for v in r.values()) else None


def clean_attachment(upload):
    if upload is None:
        return None
    if not isinstance(upload, UploadFile) or not upload.filename:
        raise Invalid("Fichier invalide.")
    if not upload.size:
        return None
    if upload.size > MAX_UPLOAD:
        raise Invalid("Fichier trop volumineux (5 Mo maximum).")
    magic = UPLOAD_FORMATS.get(Path(upload.filename).suffix.lower())
    if magic is None:
        raise Invalid(f"Format non accepté : {UPLOAD_HINT}")
    head = upload.file.read(len(magic))
    upload.file.seek(0)
    if head != magic:
        raise Invalid("Le contenu du fichier ne correspond pas à son extension.")
    return upload


def clean_answers(fields, raw, files, partial=False):
    values, errors = {}, {}
    for field in fields:
        key, ftype = field["key"], field["type"]
        try:
            if ftype == "attachment":
                values[key] = clean_attachment(files.get(key))
            elif ftype == "table":
                values[key] = clean_table(field, raw.get(key))
            else:
                values[key] = clean_scalar(ftype, raw.get(key), field)
        except Invalid as e:
            values[key], errors[key] = None, str(e)

    shown = visible_keys(fields, values)
    answers, problems = {}, {}
    for field in fields:
        key = field["key"]
        if key not in shown:
            continue
        if key in errors:
            problems[key] = errors[key]
        elif values[key] is not None:
            answers[key] = values[key]
        elif field["required"] and not partial:
            problems[key] = "Ce champ est obligatoire."
    return answers, problems


def fmt_number(x, decimals=None):
    if decimals is not None:
        text = f"{x:,.{decimals}f}"
    elif float(x).is_integer():
        text = f"{int(x):,}"
    else:
        text = f"{x:,}"
    return text.replace(",", NBSP).replace(".", ",")


def choice_label(field, value):
    for choice in field["options"]["choices"]:
        if choice["value"] == value:
            return choice["label"]
    return str(value)


def format_answer(value, field):
    if value is None:
        return ""
    ftype = field["type"]
    if ftype == "yes_no":
        return "Oui" if value else "Non"
    if ftype == "single_choice":
        return choice_label(field, value)
    if ftype == "multiple_choice":
        return ", ".join(choice_label(field, v) for v in value)
    if ftype == "amount":
        return f"{fmt_number(value, 2)}{NBSP}€"
    if ftype == "number":
        return fmt_number(value)
    if ftype == "date":
        return f"{value[8:10]}/{value[5:7]}/{value[:4]}"
    if ftype == "attachment":
        return value["filename"]
    return str(value)


def table_view(field, value):
    columns, rows = _as_fields(field["options"]["columns"]), field["options"].get("rows")
    header = ([""] if rows else []) + [c["label"] for c in columns]
    body = [
        ([rows[i]["label"]] if rows else []) + [format_answer(row.get(c["key"]), c) for c in columns]
        for i, row in enumerate(value or [])
    ]
    return header, body


def describe_condition(fields, cond):
    source = next(f for f in fields if f["key"] == cond["field"])
    if cond["op"] == "in":
        return f"{source['label']} est {' ou '.join(format_answer(v, source) for v in cond['value'])}"
    if cond["op"] == "contains":
        return f"{source['label']} contient {choice_label(source, cond['value'])}"
    return f"{source['label']} = {format_answer(cond['value'], source)}"


def fr_datetime(value):
    return value.astimezone(PARIS).strftime("%d/%m/%Y à %H:%M") if value else ""
