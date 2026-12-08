import argparse
import json
import sys
from pathlib import Path

from app import db
from app.analyse import AnalyseError, analyser
from app.contract import ContractError, import_contract


def main(argv=None):
    parser = argparse.ArgumentParser(description="Importe un formulaire Word (.docx) analysé par le LLM.")
    parser.add_argument("fichier", help="formulaire Word vierge (.docx)")
    parser.add_argument("--json", action="store_true", help="écrit le JSON produit au lieu de l'importer")
    args = parser.parse_args(argv)
    chemin = Path(args.fichier)
    try:
        data = chemin.read_bytes()
    except OSError as e:
        print(f"Lecture impossible de {chemin} : {e}", file=sys.stderr)
        return 1
    with db.connect() as conn:
        roles = {r["role"] for r in conn.execute("SELECT role FROM role_holders")}
        try:
            contract = analyser(data, chemin.name, roles)
            if args.json:
                sortie = chemin.with_suffix(".json")
                sortie.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"JSON écrit : {sortie}")
                return 0
            ids = import_contract(conn, contract, source=data)
        except (AnalyseError, ContractError) as e:
            print("Import refusé, rien n'a été enregistré :", *e.errors, sep="\n  - ", file=sys.stderr)
            return 1
    for template_id, form in zip(ids, contract["forms"]):
        print(f"Modèle brouillon créé : {form['title']} ({template_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
