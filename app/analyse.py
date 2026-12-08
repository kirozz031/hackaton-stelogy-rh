import io
import json
import logging
import os
import re
import threading
import unicodedata
from functools import cache
from pathlib import Path

import mammoth
from openai import OpenAI, OpenAIError

from app.contract import (
    CHECK_ROLE_INCONNU, CHOICE_TYPES, COLUMN_TYPES, KEY_RE,
    check_condition, check_cycles, field_errors, validate_contract,
)

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
API_URL = "https://api.scaleway.ai/v1"
MODELE = "mistral-small-3.2-24b-instruct-2506"
MAX_TOKENS = 8000
TAILLE_MAX_FICHIER = 5 * 1024 * 1024
TAILLE_MAX_DOCUMENT = 20000
BUDGET_TOKENS = 1_000_000
FICHIER_COMPTEUR = ROOT / "compteur_tokens.json"
FICHIER_EXEMPLE = ROOT / "docs" / "rh10_exemple.json"

NOTE_SIGNATAIRES = "Signataires et ordre proposés d'après la mise en page du Word : à confirmer."
TYPES_SYNONYMES = {
    "text": "short_text", "string": "short_text", "textarea": "long_text", "boolean": "yes_no",
    "checkbox": "multiple_choice", "radio": "single_choice", "select": "single_choice",
    "integer": "number", "float": "number", "currency": "amount", "money": "amount", "file": "attachment",
}
OUI_NON = {"true": True, "oui": True, "yes": True, "false": False, "non": False, "no": False}

CONSIGNE = """Tu analyses un document Word (converti en HTML) qui contient un ou plusieurs
formulaires. Tu produis UNIQUEMENT un objet JSON valide, sans texte autour, sans ```.

STRUCTURE
{
  "forms": [
    {
      "title": "titre du formulaire",
      "fields": [ ... ],
      "signers": [ ... ],
      "ignored": [ ... ]
    }
  ]
}
- Si le document contient PLUSIEURS formulaires distincts (titres, blocs ou pages
  differents), cree UNE entree dans "forms" par formulaire. Ne les fusionne jamais.
- N'ajoute pas "source_filename" : il est ajoute automatiquement.
- Les cases a cocher du Word apparaissent sous la forme ☐ (☒ si deja cochee).

CHAMPS (fields)
Chaque champ a : "key", "label", "type", "required", et si utile "group", "options", "visible_if", "check".
- key : identifiant unique dans le formulaire, en snake_case, sans accent ni espace.
- label : texte exact du document, dans sa langue d'origine, accents compris.
- required : true si le document indique que c'est obligatoire ou si c'est
  manifestement indispensable (nom, date...), sinon false.
- group : (optionnel) titre de section, pour regrouper des champs qui vont ensemble.
- type : uniquement l'un de ceux-ci :
  - short_text : texte court (nom, intitule...)
  - long_text : texte long (commentaires, explications)
  - date : une date
  - number : un nombre (hors montant en euros)
  - amount : un montant en euros
  - yes_no : une question fermee Oui / Non
  - single_choice : une seule reponse possible parmi plusieurs
  - multiple_choice : plusieurs reponses possibles (cases a cocher)
  - table : une grille (lignes a renseigner ou a noter)
  - attachment : une piece jointe a fournir (mentions "joindre ...", "PJ : ...")
- single_choice et multiple_choice : "options": { "choices": [ { "value": "...", "label": "..." } ] }
  Si le Word ne permet pas de savoir si une ou plusieurs cases peuvent etre cochees,
  choisis le type le plus plausible et ajoute "check".
- REGLE SUR "value" : la value d'un choix est TOUJOURS une chaine de caracteres non vide
  (jamais un nombre JSON). Pour du texte : snake_case (ex. "inter_entreprise").
  Pour une note : "1", "2", "3", "4" (entre guillemets).
- table : "options": { "columns": [...], "rows": [ { "key": "...", "label": "..." } ] }
  Une ligne par critere. Chaque colonne : { "key", "label", "type" } avec un type parmi
  short_text, long_text, date, number, amount, yes_no, single_choice (une colonne
  single_choice porte ses "choices" directement, sans "options").
  Sans "rows", le salarie ajoute lui-meme ses lignes.
  Si le Word decoupe une meme grille en plusieurs blocs, cree une table par bloc,
  avec le meme "group".
- check : (optionnel) phrase courte en francais qui signale un doute pour un humain.
  Ne l'ajoute que s'il y a vraiment une ambiguite. N'invente rien : en cas de doute,
  ajoute "check".

CHAMPS CONDITIONNELS (visible_if)
Quand un champ ne concerne qu'une partie des reponses ("Si oui, indiquer...",
"CDD – Durée :"...), ajoute "visible_if": { "field": "<key du champ dont il depend>", "op": "...", "value": ... }
- op "eq" : value = true ou false pour un yes_no, ou une value de choix pour un single_choice.
- op "in" : value = liste de values de choix d'un single_choice.
- op "contains" : seulement pour un multiple_choice, value = une value de choix.
"required" indique alors si le champ est obligatoire QUAND il est affiche.
Exemple : { "key": "duree_contrat", "label": "Durée", "type": "short_text", "required": true,
  "visible_if": { "field": "nature_contrat", "op": "in", "value": ["cdd", "interim"] } }

CAS PARTICULIER : NOTATION PAR ETOILES
Dans le document, les etoiles sont des images, remplacees ici par le marqueur [IMG].
Les marqueurs [IMG] qui accompagnent un libelle (ex. "Satisfait") indiquent la note :
1 marqueur = 1 etoile, 2 = deux etoiles, etc. Cree alors une colonne "note" de type
single_choice dont les "value" sont le nombre d'etoiles ECRIT EN TEXTE ("1", "2", "3",
"4"...) et les "label" sont les libelles du document (ex. "Très insatisfait").
Si le nombre de [IMG] n'est pas lisible, numerote les libelles de gauche a droite
a partir de 1. N'ecris jamais le marqueur [IMG] dans les labels.

SIGNATAIRES (signers)
Liste, dans l'ordre du Word, des blocs de signature. Chaque element est un objet
{ "role": "..." } avec, optionnellement, "check". Rien d'autre : pas de nom, jamais d'adresse e-mail.
- Les roles connus sont : {roles}, ecrits exactement comme ca.
- Tout autre role est accepte tel qu'ecrit dans le Word, avec obligatoirement
  "check": "{check_role}"
- La signature du SALARIE n'est PAS un signataire : ne la mets pas dans "signers",
  mets-la dans "ignored".
- Liste vide [] s'il n'y a aucun bloc de signature.

IGNORE (ignored)
Liste d'objets { "text": "...", "reason": "..." } decrivant ce que tu n'as pas
transforme en champ (signature du salarie, texte d'instructions, mentions legales,
logo...). Jamais de simples chaines de caracteres. Liste vide [] s'il n'y a rien.
Illustration du format (ne reprends pas ce contenu, base-toi sur le document) :
"signers": [
  {"role": "Responsable hiérarchique", "check": "{check_role}"},
  {"role": "DRH"},
  {"role": "DAF"}
],
"ignored": [
  {"text": "SIGNATURE DU SALARIE", "reason": "Remplacée par la soumission du formulaire."},
  {"text": "Texte d'instructions et mentions légales", "reason": "Texte informatif, rien à remplir."}
]

L'exemple JSON ci-dessous illustre le format des champs. Ne reprends pas son contenu :
base-toi exclusivement sur le document fourni.
EXEMPLE DE FORMAT :
"""


class AnalyseError(Exception):
    def __init__(self, *errors):
        super().__init__("\n".join(errors))
        self.errors = list(errors)


_SANS_IMAGE = mammoth.images.img_element(lambda image: {"src": "x"})
_IMG = re.compile(r"<img[^>]*>")
_CASE = re.compile(r"<input[^>]*>")
_ANCRE = re.compile(r'<a id="[^"]*"></a>')
_P_VIDE = re.compile(r"<p>\s*</p>")
_ESPACES = re.compile(r"[ \t ]{2,}")
_BALISES = re.compile(r"<[^>]+>")
_MARQUEUR = re.compile(r"\s*\[IMG\]\s*")


def docx_vers_html(data):
    if not data:
        raise AnalyseError("Le fichier est vide.")
    if not data.startswith(b"PK"):
        raise AnalyseError(
            "Ce fichier n'est pas un Word .docx. Un ancien .doc doit d'abord être enregistré en .docx depuis Word."
        )
    try:
        html = mammoth.convert_to_html(io.BytesIO(data), convert_image=_SANS_IMAGE).value
    except Exception as e:
        raise AnalyseError(f"Fichier Word illisible ou endommagé ({type(e).__name__}).") from e
    html = _IMG.sub("[IMG]", html)
    html = _CASE.sub(lambda m: "☒" if "checked" in m.group() else "☐", html)
    html = _P_VIDE.sub("", _ANCRE.sub("", _ESPACES.sub(" ", html)))
    if not _BALISES.sub("", html).replace("[IMG]", "").strip():
        raise AnalyseError("Le document ne contient aucun texte à analyser.")
    if len(html) > TAILLE_MAX_DOCUMENT:
        raise AnalyseError(
            f"Document trop long ({len(html)} caractères après conversion, maximum {TAILLE_MAX_DOCUMENT}). "
            "Découpez-le en plusieurs fichiers."
        )
    return html


_verrou_compteur = threading.Lock()
_client = None


@cache
def _exemple():
    exemple = json.loads(FICHIER_EXEMPLE.read_text(encoding="utf-8"))
    exemple.pop("source_filename", None)
    return json.dumps(exemple, ensure_ascii=False, separators=(",", ":"))


def consigne(roles_connus):
    roles = ", ".join(f'"{r}"' for r in sorted(roles_connus)) or "(aucun)"
    return CONSIGNE.replace("{roles}", roles).replace("{check_role}", CHECK_ROLE_INCONNU) + _exemple()


def _llm():
    global _client
    if _client is None:
        cle = os.environ.get("SCW_SECRET_KEY")
        if not cle:
            raise AnalyseError("Clé SCW_SECRET_KEY absente : ajoutez-la dans .env puis relancez le serveur.")
        _client = OpenAI(base_url=API_URL, api_key=cle, timeout=120, max_retries=1)
    return _client


def _lire_compteur():
    try:
        return json.loads(FICHIER_COMPTEUR.read_text())["total"]
    except FileNotFoundError:
        return 0


def appeler_llm(html, roles_connus):
    client = _llm()
    with _verrou_compteur:
        if _lire_compteur() >= BUDGET_TOKENS:
            raise AnalyseError(f"Budget de {BUDGET_TOKENS} tokens atteint : analyse bloquée par sécurité.")
    try:
        reponse = client.chat.completions.create(
            model=MODELE,
            max_tokens=MAX_TOKENS,
            temperature=0,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": consigne(roles_connus)},
                {"role": "user", "content": html},
            ],
        )
    except OpenAIError as e:
        log.warning("Appel au LLM en échec : %s", e)
        raise AnalyseError("Le service d'analyse n'a pas répondu. Réessayez dans un instant.") from e
    usage = reponse.usage
    if usage is not None:
        with _verrou_compteur:
            total = _lire_compteur() + usage.prompt_tokens + usage.completion_tokens
            FICHIER_COMPTEUR.write_text(json.dumps({"total": total}))
        log.info("Analyse : %s tokens envoyés, %s reçus, %s/%s au total.",
                 usage.prompt_tokens, usage.completion_tokens, total, BUDGET_TOKENS)
    choix = reponse.choices[0]
    return choix.message.content or "", choix.finish_reason


def nettoyer_reponse(texte):
    texte = texte.strip()
    if texte.startswith("```"):
        texte = texte.split("\n", 1)[1] if "\n" in texte else ""
    if texte.endswith("```"):
        texte = texte.rsplit("```", 1)[0]
    return texte.strip()


def analyser(data, filename, roles_connus):
    html = docx_vers_html(data)
    texte, fin = appeler_llm(html, roles_connus)
    try:
        brut = json.loads(nettoyer_reponse(texte))
    except ValueError:
        if fin == "length":
            raise AnalyseError("Réponse du LLM coupée (document trop riche) : augmentez MAX_TOKENS.") from None
        raise AnalyseError("Le LLM n'a pas renvoyé un JSON lisible. Relancez l'import.") from None
    contract = normaliser(brut, filename, roles_connus)
    if fin == "length":
        for form in contract["forms"]:
            form["notes"].append("Réponse du LLM coupée : des champs peuvent manquer à la fin du formulaire.")
    errors = validate_contract(contract)
    if errors:
        raise AnalyseError(*errors)
    return contract


def _texte(value):
    return isinstance(value, str) and value.strip() != ""


def _ajouter_check(obj, texte):
    obj["check"] = f"{obj['check']} {texte}" if _texte(obj.get("check")) else texte


def _cle(texte, prises):
    base = unicodedata.normalize("NFKD", str(texte)).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "_", base).strip("_")
    if not base or not base[0].isalpha():
        base = f"champ_{base}".rstrip("_")
    cle, n = base, 2
    while cle in prises:
        cle, n = f"{base}_{n}", n + 1
    prises.add(cle)
    return cle


def _nombre_en_texte(x):
    return str(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else x


def _textes_propres(obj):
    if isinstance(obj, str):
        return _MARQUEUR.sub(" ", obj).strip() if "[IMG]" in obj else obj
    if isinstance(obj, list):
        return [_textes_propres(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    obj = {k: _textes_propres(v) for k, v in obj.items()}
    if isinstance(obj.get("choices"), list):
        for c in obj["choices"]:
            if isinstance(c, dict):
                for k in ("value", "label"):
                    if k in c:
                        c[k] = _nombre_en_texte(c[k])
    return obj


def _reparer_lignes(liste, champ):
    prises, sortie = set(), []
    for x in liste:
        if isinstance(x, str) and x.strip():
            x = {"label": x.strip()}
        if not isinstance(x, dict):
            continue
        if not (isinstance(x.get("key"), str) and KEY_RE.fullmatch(x["key"]) and x["key"] not in prises):
            x["key"] = _cle(x.get("key") or x.get("label") or champ, prises)
        prises.add(x["key"])
        sortie.append(x)
    return sortie


def _reparer_champ(champ):
    ftype = champ.get("type")
    if isinstance(ftype, str):
        ftype = champ["type"] = TYPES_SYNONYMES.get(ftype.strip().lower(), ftype.strip().lower())
    req = champ.get("required")
    if isinstance(req, str) and req.strip().lower() in OUI_NON:
        champ["required"] = OUI_NON[req.strip().lower()]
    elif not isinstance(req, bool):
        champ["required"] = False
        _ajouter_check(champ, "Caractère obligatoire non indiqué par l'analyse : à confirmer.")
    if "group" in champ and not _texte(champ["group"]):
        del champ["group"]
    if "check" in champ and not _texte(champ["check"]):
        del champ["check"]
    if isinstance(champ.get("label"), str):
        champ["label"] = champ["label"].strip().rstrip(":").strip()

    options = champ.get("options") if isinstance(champ.get("options"), dict) else {}
    if ftype in CHOICE_TYPES and "choices" not in options and isinstance(champ.get("choices"), list):
        options["choices"] = champ["choices"]
    if ftype == "table":
        colonnes = options.get("columns")
        colonnes = _reparer_lignes(colonnes if isinstance(colonnes, list) else [], "colonne")
        for col in colonnes:
            if isinstance(col.get("options"), dict) and "choices" not in col:
                col["choices"] = col.pop("options").get("choices")
            col_type = col.get("type")
            col_type = TYPES_SYNONYMES.get(col_type, col_type) if isinstance(col_type, str) else col_type
            if col_type not in COLUMN_TYPES:
                _ajouter_check(champ, f"Colonne « {col.get('label') or col['key']} » ramenée à un texte court "
                                      f"(type « {col_type} » non pris en charge dans un tableau).")
                col_type = "short_text"
                col.pop("choices", None)
            col["type"] = col_type
        options["columns"] = colonnes
        lignes = options.pop("rows", None)
        lignes = _reparer_lignes(lignes, "ligne") if isinstance(lignes, list) else None
        if lignes:
            options["rows"] = lignes
    if options:
        champ["options"] = options


def _normaliser_form(form, filename, roles_connus):
    notes = []
    titre = form.get("title")
    if not _texte(titre):
        titre = Path(filename).stem
        notes.append("Titre absent de l'analyse : repris du nom du fichier.")

    ignored = []
    for x in form.get("ignored") if isinstance(form.get("ignored"), list) else []:
        if _texte(x):
            ignored.append({"text": x.strip(), "reason": "Non transformé en champ."})
        elif isinstance(x, dict) and _texte(x.get("text")):
            raison = x.get("reason")
            ignored.append({"text": x["text"].strip(), "reason": raison.strip() if _texte(raison) else "Non précisé."})

    champs, prises, renommees = [], set(), {}
    for champ in form.get("fields") if isinstance(form.get("fields"), list) else []:
        if not isinstance(champ, dict):
            continue
        _reparer_champ(champ)
        ancienne = champ.get("key")
        if not (isinstance(ancienne, str) and KEY_RE.fullmatch(ancienne) and ancienne not in prises):
            champ["key"] = _cle(ancienne or champ.get("label") or "champ", prises)
            if isinstance(ancienne, str):
                renommees.setdefault(ancienne, champ["key"])
        prises.add(champ["key"])
        nom = champ.get("label") if _texte(champ.get("label")) else champ["key"]
        erreurs = field_errors(champ, f"« {nom} »")
        if erreurs:
            ignored.append({"text": nom, "reason": "Champ mal formé par l'analyse : " + " ; ".join(erreurs)})
            notes.append(f"Champ « {nom} » mis de côté car mal formé : vérifiez s'il manque au formulaire.")
            continue
        champs.append({k: champ[k] for k in
                       ("key", "label", "type", "required", "group", "options", "visible_if", "check") if k in champ})

    par_cle = {c["key"]: c for c in champs}
    for champ in champs:
        cond = champ.get("visible_if")
        if cond is None:
            continue
        if isinstance(cond, dict):
            cond["field"] = renommees.get(cond.get("field"), cond.get("field"))
            source = par_cle.get(cond["field"]) if isinstance(cond["field"], str) else None
            v = cond.get("value")
            if source is not None and source["type"] in CHOICE_TYPES:
                cond["value"] = [_nombre_en_texte(x) for x in v] if isinstance(v, list) else _nombre_en_texte(v)
            elif source is not None and source["type"] == "yes_no" and isinstance(v, str):
                cond["value"] = OUI_NON.get(v.strip().lower(), v)
        if check_condition(champ, par_cle, ""):
            del champ["visible_if"]
            _ajouter_check(champ, "Condition d'affichage proposée illisible, retirée : le champ est toujours affiché.")
    if check_cycles(par_cle, ""):
        for champ in champs:
            if champ.pop("visible_if", None) is not None:
                _ajouter_check(champ, "Conditions d'affichage circulaires retirées : le champ est toujours affiché.")

    par_role = {r.casefold(): r for r in roles_connus}
    signataires, vus = [], set()
    for s in form.get("signers") if isinstance(form.get("signers"), list) else []:
        if _texte(s):
            s = {"role": s}
        if not isinstance(s, dict) or not _texte(s.get("role")):
            continue
        role = " ".join(s["role"].split())
        if "salari" in role.casefold():
            ignored.append({"text": f"Signature : {role}", "reason": "Remplacée par la soumission du formulaire."})
            continue
        role = par_role.get(role.casefold(), role)
        if role.casefold() in vus:
            continue
        vus.add(role.casefold())
        signataire = {"role": role}
        check = s.get("check").strip() if _texte(s.get("check")) else None
        if role not in roles_connus and check is None:
            check = CHECK_ROLE_INCONNU
        elif role in roles_connus and check == CHECK_ROLE_INCONNU:
            check = None
        if check:
            signataire["check"] = check
        signataires.append(signataire)
    if signataires:
        notes.append(NOTE_SIGNATAIRES)

    return {"title": titre.strip(), "fields": champs, "signers": signataires, "ignored": ignored, "notes": notes}


def normaliser(brut, filename, roles_connus):
    if isinstance(brut, dict) and not isinstance(brut.get("forms"), list) and isinstance(brut.get("fields"), list):
        brut = {"forms": [brut]}
    forms = brut.get("forms") if isinstance(brut, dict) else None
    if not isinstance(forms, list):
        raise AnalyseError("Le LLM n'a renvoyé aucun formulaire. Relancez l'import.")
    resultat = [_normaliser_form(f, filename, roles_connus) for f in _textes_propres(forms) if isinstance(f, dict)]
    vides = [f["title"] for f in resultat if not f["fields"]]
    if vides:
        log.info("Formulaire(s) sans champ exploitable écarté(s) : %s", ", ".join(vides))
    resultat = [f for f in resultat if f["fields"]]
    if not resultat:
        raise AnalyseError("L'analyse n'a trouvé aucun champ exploitable dans ce document.")
    return {"source_filename": filename, "forms": resultat}
