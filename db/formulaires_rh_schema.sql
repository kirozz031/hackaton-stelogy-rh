BEGIN;

CREATE TABLE role_holders (
    role  text PRIMARY KEY,
    name  text NOT NULL,
    email text NOT NULL
);

CREATE TABLE source_documents (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    filename   text NOT NULL,
    content    bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE templates (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    family_id          uuid NOT NULL DEFAULT gen_random_uuid(),
    version            int  NOT NULL DEFAULT 1 CHECK (version > 0),
    source_filename    text NOT NULL,
    source_document_id uuid REFERENCES source_documents (id),
    title              text NOT NULL,
    definition      jsonb NOT NULL,
    status          text NOT NULL DEFAULT 'draft',
    created_at      timestamptz NOT NULL DEFAULT now(),
    published_at    timestamptz,
    CONSTRAINT templates_status_check CHECK (status IN ('draft', 'published', 'archived')),
    CONSTRAINT templates_published_check CHECK ((status = 'draft') = (published_at IS NULL)),
    CONSTRAINT templates_version_unique UNIQUE (family_id, version)
);
CREATE UNIQUE INDEX templates_one_draft ON templates (family_id) WHERE status = 'draft';
CREATE UNIQUE INDEX templates_one_published ON templates (family_id) WHERE status = 'published';

CREATE TABLE submissions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    template_id     uuid NOT NULL REFERENCES templates (id),
    requester_name  text NOT NULL,
    requester_email text NOT NULL DEFAULT '',
    answers         jsonb NOT NULL DEFAULT '{}',
    definition      jsonb,
    content_hash    bytea,
    status          text NOT NULL DEFAULT 'draft',
    draft_token_hash bytea UNIQUE,
    created_at      timestamptz NOT NULL DEFAULT now(),
    submitted_at    timestamptz,
    signed_at       timestamptz,
    CONSTRAINT submissions_status_check CHECK (status IN (
        'draft', 'pending_validation', 'validation_refused', 'pending_signature', 'signed', 'signature_refused',
        'cancelled'
    )),
    CHECK ((status = 'draft') = (submitted_at IS NULL)),
    CHECK ((status = 'signed') = (signed_at IS NOT NULL))
);

CREATE TABLE signatures (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    submission_id  uuid NOT NULL REFERENCES submissions (id) ON DELETE CASCADE,
    position       int  NOT NULL CHECK (position > 0),
    kind           text NOT NULL DEFAULT 'signature' CHECK (kind IN ('validation', 'signature')),
    role           text NOT NULL REFERENCES role_holders (role),
    signer_name    text NOT NULL,
    signer_email   text NOT NULL,
    token_hash     bytea UNIQUE,
    expires_at     timestamptz,
    sent_at        timestamptz,
    signed_at      timestamptz,
    refused_at     timestamptz,
    refusal_reason text,
    UNIQUE (submission_id, position),
    CONSTRAINT signatures_token_check CHECK ((token_hash IS NULL) = (expires_at IS NULL)),
    CONSTRAINT signatures_decision_check CHECK (
        (signed_at IS NULL OR refused_at IS NULL) AND (token_hash IS NOT NULL OR (signed_at IS NULL AND refused_at IS NULL))
    )
);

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
CREATE TRIGGER events_no_update BEFORE UPDATE OR DELETE ON events FOR EACH ROW EXECUTE FUNCTION events_read_only();
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON events FOR EACH STATEMENT EXECUTE FUNCTION events_read_only();

INSERT INTO role_holders (role, name, email) VALUES
    ('DRH', 'Franck FANGUEIRO', 'drh@example.com'),
    ('DAF', 'Christophe MAISONNEUVE', 'daf@example.com');

COMMIT;
