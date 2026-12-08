import os

import pytest
from fastapi.testclient import TestClient

from app import auth, db, mailer, main

RH_PASSWORD = "mot-de-passe-rh-de-test"


@pytest.fixture
def client(monkeypatch, tmp_path):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Définis TEST_DATABASE_URL : une base dédiée aux tests, vidée à chaque lancement.")
    if url == os.environ.get("DATABASE_URL"):
        pytest.fail("TEST_DATABASE_URL doit désigner une autre base que DATABASE_URL : le test la vide.")
    db.ensure_database(url)
    with db.connect(url) as conn:
        db.init_schema(conn, reset=True)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("RH_PASSWORD", RH_PASSWORD)
    auth.LOGIN.reset()
    auth.LINKS.reset()
    monkeypatch.setattr(main, "UPLOAD_DIR", tmp_path)
    sent, notices = [], []
    monkeypatch.setattr(mailer, "send_invitations", lambda invitations: sent.extend(invitations) or list(invitations))
    monkeypatch.setattr(mailer, "send_notices", lambda items: notices.extend(items) or list(items))
    drafts = []
    monkeypatch.setattr(mailer, "send_draft_link", lambda token, email, *_: drafts.append((token, email)) or True)
    with TestClient(main.app) as c:
        c.sent, c.notices, c.drafts = sent, notices, drafts
        assert c.post("/rh/login", data={"password": RH_PASSWORD}, follow_redirects=False).status_code == 303
        yield c
