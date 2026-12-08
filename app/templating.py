from pathlib import Path

from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app import auth, forms

templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.globals.update(
    blocks=forms.blocks,
    visible_keys=forms.visible_keys,
    table_view=forms.table_view,
    describe_condition=forms.describe_condition,
    UPLOAD_ACCEPT=forms.UPLOAD_ACCEPT,
    UPLOAD_HINT=forms.UPLOAD_HINT,
    STATUS_LABELS={
        "draft": "Brouillon",
        "published": "Publié",
        "archived": "Archivé",
        "pending_validation": "En attente de validation",
        "validation_refused": "Validation refusée",
        "pending_signature": "En attente de signature",
        "signed": "Signé",
        "signature_refused": "Signature refusée",
        "cancelled": "Annulé",
    },
    EVENT_LABELS={
        "submitted": "Formulaire soumis",
        "invited": "Lien créé",
        "email_sent": "Lien envoyé par e-mail",
        "email_failed": "Échec de l'envoi de l'e-mail",
        "validated": "Formulaire validé",
        "signed": "Signature",
        "refused": "Refus",
        "completed": "Circuit terminé",
        "resent": "Nouveau lien demandé par les RH",
        "cancelled": "Dossier annulé par les RH",
    },
    is_rh=lambda request: auth.valid_session(request.cookies.get(auth.COOKIE)),
    TYPE_LABELS={
        "short_text": "Texte court",
        "long_text": "Texte long",
        "date": "Date",
        "number": "Nombre",
        "amount": "Montant",
        "yes_no": "Oui / Non",
        "single_choice": "Choix unique",
        "multiple_choice": "Choix multiple",
        "table": "Tableau",
        "attachment": "Pièce jointe",
    },
)
templates.env.filters.update(
    answer=forms.format_answer,
    fr_datetime=forms.fr_datetime,
    nl2br=lambda text: Markup("<br>").join(str(text).splitlines()),
)
