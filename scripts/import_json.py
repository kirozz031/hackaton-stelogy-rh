import argparse
import json
import sys
from pathlib import Path

from app import db
from app.contract import ContractError, import_contract


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Importe un JSON de formulaires RH en modèles brouillons.")
    parser.add_argument("fichier", help="JSON au format du contrat (source_filename, forms)")
    args = parser.parse_args(argv)
    try:
        contract = load_json(args.fichier)
    except (OSError, ValueError) as e:
        print(f"Lecture impossible de {args.fichier} : {e}", file=sys.stderr)
        return 1
    with db.connect() as conn:
        try:
            ids = import_contract(conn, contract)
        except ContractError as e:
            print(f"Import refusé, rien n'a été enregistré ({len(e.errors)} problème(s)) :", file=sys.stderr)
            for error in e.errors:
                print(f"  - {error}", file=sys.stderr)
            return 1
    for template_id in ids:
        print(f"Modèle brouillon créé : {template_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
