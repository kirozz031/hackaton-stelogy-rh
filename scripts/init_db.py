import argparse
import sys

import psycopg

from app import db


def main(argv=None):
    parser = argparse.ArgumentParser(description="Initialise la base PostgreSQL de l'application.")
    parser.add_argument("--reset", action="store_true", help="supprime toutes les données avant de recharger le schéma")
    args = parser.parse_args(argv)
    url = db.database_url()
    try:
        if db.ensure_database(url):
            print("Base créée.")
        with db.connect(url) as conn:
            loaded = db.init_schema(conn, reset=args.reset)
    except psycopg.OperationalError as e:
        print(f"Connexion à PostgreSQL impossible : {e}", file=sys.stderr)
        return 1
    print("Schéma chargé." if loaded else "Tables déjà présentes : rien à faire (--reset pour repartir de zéro).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
