import os
import sys
from pathlib import Path

from app import db, mailer
from app.contract import ContractError, import_contract
from app.rh import EditError, confirm_all_checks, edit_template, publish_template, replace_signers
from scripts.import_json import load_json

EXAMPLE = Path(__file__).resolve().parent.parent / "docs" / "rh1_exemple.json"


def main():
    email = os.environ.get("DEMO_SIGNER_EMAIL", "").strip()
    if not email:
        print("DEMO_SIGNER_EMAIL n'est pas défini (voir .env.example).", file=sys.stderr)
        return 1
    with db.connect() as conn:
        if conn.execute("UPDATE role_holders SET email = %s WHERE role = 'DRH'", (email,)).rowcount == 0:
            print("Rôle DRH absent de role_holders : lance d'abord python -m scripts.init_db.", file=sys.stderr)
            return 1
        try:
            ids = import_contract(conn, load_json(EXAMPLE))
            for template_id in ids:
                replace_signers(conn, template_id, ["DRH"])
                edit_template(conn, template_id, "set_validator", role="DRH")
                confirm_all_checks(conn, template_id)
                publish_template(conn, template_id)
        except (ContractError, EditError) as e:
            print("Démo impossible :", *e.errors, sep="\n  - ", file=sys.stderr)
            return 1
    print(f"E-mail du DRH remplacé par {email}.")
    for template_id in ids:
        print(f"Modèle publié. Formulaire salarié : {mailer.base_url()}/forms/{template_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
