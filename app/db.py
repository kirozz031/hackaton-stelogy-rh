import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "formulaires_rh_schema.sql"
UPGRADES = [
    (
        "SELECT to_regclass('source_documents') IS NULL AS needed",
        """
        CREATE TABLE source_documents (
            id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            filename   text NOT NULL,
            content    bytea NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE templates ADD COLUMN source_document_id uuid REFERENCES source_documents (id);
        """,
    ),
    (
        "SELECT NOT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'signatures' AND column_name = 'kind') AS needed",
        """
        ALTER TABLE submissions ADD COLUMN requester_email text NOT NULL DEFAULT '';
        ALTER TABLE submissions DROP CONSTRAINT IF EXISTS submissions_status_check;
        ALTER TABLE submissions ADD CONSTRAINT submissions_status_check CHECK (status IN (
            'draft', 'pending_validation', 'validation_refused', 'pending_signature', 'signed', 'signature_refused'
        ));
        ALTER TABLE signatures
            ADD COLUMN kind text NOT NULL DEFAULT 'signature' CHECK (kind IN ('validation', 'signature')),
            ADD COLUMN refused_at timestamptz,
            ADD COLUMN refusal_reason text,
            ALTER COLUMN token_hash DROP NOT NULL,
            ALTER COLUMN expires_at DROP NOT NULL,
            ADD CONSTRAINT signatures_token_check CHECK ((token_hash IS NULL) = (expires_at IS NULL)),
            ADD CONSTRAINT signatures_decision_check CHECK (
                (signed_at IS NULL OR refused_at IS NULL)
                AND (token_hash IS NOT NULL OR (signed_at IS NULL AND refused_at IS NULL))
            );
        """,
    ),
    (
        "SELECT NOT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'templates' AND column_name = 'family_id') AS needed",
        """
        ALTER TABLE templates ADD COLUMN family_id uuid, ADD COLUMN version int NOT NULL DEFAULT 1 CHECK (version > 0);
        UPDATE templates SET family_id = id;
        ALTER TABLE templates
            ALTER COLUMN family_id SET NOT NULL,
            ALTER COLUMN family_id SET DEFAULT gen_random_uuid(),
            DROP CONSTRAINT IF EXISTS templates_status_check,
            DROP CONSTRAINT IF EXISTS templates_check,
            ADD CONSTRAINT templates_status_check CHECK (status IN ('draft', 'published', 'archived')),
            ADD CONSTRAINT templates_published_check CHECK ((status = 'draft') = (published_at IS NULL)),
            ADD CONSTRAINT templates_version_unique UNIQUE (family_id, version);
        CREATE UNIQUE INDEX templates_one_draft ON templates (family_id) WHERE status = 'draft';
        CREATE UNIQUE INDEX templates_one_published ON templates (family_id) WHERE status = 'published';
        ALTER TABLE submissions
            ADD COLUMN definition jsonb,
            ADD COLUMN content_hash bytea,
            DROP CONSTRAINT submissions_status_check,
            ADD CONSTRAINT submissions_status_check CHECK (status IN (
                'draft', 'pending_validation', 'validation_refused', 'pending_signature', 'signed',
                'signature_refused', 'cancelled'
            ));
        CREATE TABLE events (
            id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            submission_id uuid NOT NULL REFERENCES submissions (id),
            at            timestamptz NOT NULL,
            event         text NOT NULL,
            actor         text NOT NULL,
            detail        jsonb NOT NULL DEFAULT '{}',
            hash          bytea NOT NULL
        );
        CREATE INDEX events_submission ON events (submission_id, id);
        CREATE OR REPLACE FUNCTION events_read_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Le journal des dossiers ne se modifie pas.';
        END $$;
        CREATE TRIGGER events_no_update BEFORE UPDATE OR DELETE ON events
            FOR EACH ROW EXECUTE FUNCTION events_read_only();
        CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON events
            FOR EACH STATEMENT EXECUTE FUNCTION events_read_only();
        """,
    ),
    (
        "SELECT NOT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'submissions' AND column_name = 'draft_token_hash') AS needed",
        "ALTER TABLE submissions ADD COLUMN draft_token_hash bytea UNIQUE;",
    ),
]

pool: ConnectionPool | None = None


def database_url(var="DATABASE_URL"):
    url = os.environ.get(var)
    if not url:
        raise RuntimeError(f"{var} n'est pas défini : copie .env.example en .env et renseigne-le.")
    return url


def connect(url=None):
    return psycopg.connect(url or database_url(), autocommit=True, row_factory=dict_row)


def open_pool():
    global pool
    pool = ConnectionPool(
        database_url(),
        kwargs={"autocommit": True, "row_factory": dict_row},
        min_size=1,
        max_size=8,
        open=False,
    )
    pool.open(wait=True, timeout=10)
    with pool.connection() as conn:
        upgrade_schema(conn)


def close_pool():
    if pool is not None:
        pool.close()


def get_conn():
    with pool.connection() as conn:
        yield conn


def connection():
    return pool.connection()


def ensure_database(url):
    name = conninfo_to_dict(url)["dbname"]
    with psycopg.connect(make_conninfo(url, dbname="postgres"), autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            return False
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        return True


def init_schema(conn, reset=False):
    if reset:
        conn.execute(
            "DROP TABLE IF EXISTS events, signatures, submissions, templates, source_documents, role_holders CASCADE"
        )
    elif conn.execute("SELECT to_regclass('templates') IS NOT NULL AS present").fetchone()["present"]:
        upgrade_schema(conn)
        return False
    conn.execute(SCHEMA.read_text(encoding="utf-8"))
    return True


def upgrade_schema(conn):
    if not conn.execute("SELECT to_regclass('templates') IS NOT NULL AS present").fetchone()["present"]:
        return
    for needed, upgrade in UPGRADES:
        if conn.execute(needed).fetchone()["needed"]:
            with conn.transaction():
                conn.execute(upgrade)
