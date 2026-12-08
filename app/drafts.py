import secrets

from psycopg.types.json import Jsonb

from app.signing import TOKEN_RE, token_hash


def create(conn, template_id, name, email, answers):
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO submissions (template_id, requester_name, requester_email, answers, draft_token_hash) "
        "VALUES (%s, %s, %s, %s, %s)",
        (template_id, name, email, Jsonb(answers), token_hash(token)),
    )
    return token


def find(conn, token):
    if not TOKEN_RE.fullmatch(token):
        return None
    return conn.execute(
        "SELECT id, template_id, requester_name, requester_email, answers, status FROM submissions "
        "WHERE draft_token_hash = %s",
        (token_hash(token),),
    ).fetchone()


def update(conn, token, template_id, name, email, answers):
    return conn.execute(
        "UPDATE submissions SET template_id = %s, requester_name = %s, requester_email = %s, answers = %s "
        "WHERE draft_token_hash = %s AND status = 'draft'",
        (template_id, name, email, Jsonb(answers), token_hash(token)),
    ).rowcount == 1
