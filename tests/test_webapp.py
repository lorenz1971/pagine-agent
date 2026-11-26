"""Test della web app con registro e stato finti (nessuna chiamata a Drive o GitHub)."""
import base64
import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from pagine_agent.registry import write_csv, read_csv  # noqa: E402
from webapp.app import create_app  # noqa: E402
from webapp.stores import ConflictError  # noqa: E402

DAY = 330
HEADER = ("GIORNO;NOME_GIORNO;ARGOMENTO;ROMANZO;TIPO;MEDIA;TESTO;HASHTAGS;ORA;"
          "PIATTAFORME;LINK NEL PRIMO COMMENTO;STATO;POST_ID;ERRORE;ULTIMO_TENTATIVO;APPROVATO")


def _csv(rows):
    return "\r\n".join([HEADER] + rows) + "\r\n"


def _row(tipo, ora, testo="", approvato="", giorno=DAY):
    names = HEADER.split(";")
    cells = {"GIORNO": str(giorno), "TIPO": tipo, "ORA": ora, "TESTO": testo,
             "PIATTAFORME": "facebook", "APPROVATO": approvato, "ARGOMENTO": "Prova"}
    return ";".join(cells.get(n, "") for n in names)


class FakeRegistry:
    def __init__(self, text):
        self.text = text
        self.conflict = False

    def load(self):
        return self.text, hashlib.md5(self.text.encode()).hexdigest()

    def save(self, text, expected_md5):
        if self.conflict or expected_md5 != hashlib.md5(self.text.encode()).hexdigest():
            raise ConflictError("modificato")
        self.text = text


class FakeState:
    def __init__(self):
        self.data = {}
        self.saved = []

    def load(self, tag):
        return dict(self.data), "sha"

    def save(self, tag, state, sha, message):
        self.data = state
        self.saved.append(message)


@pytest.fixture
def client():
    registry = FakeRegistry(_csv([
        _row("Post", "19:00", testo="Testo A", approvato="sì"),
        _row("Testo", "20:00", testo="Testo B"),
    ]))
    state = FakeState()
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x"}]
    app = create_app(pages, lambda page: registry, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta")
    tc = TestClient(app)
    tc.registry = registry
    tc.state = state
    tc.creds = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    return tc


def test_requires_auth(client):
    assert client.get("/p/SdS?giorno=330").status_code == 401
    bad = {"Authorization": "Basic " + base64.b64encode(b"x:y").decode()}
    assert client.get("/p/SdS?giorno=330", headers=bad).status_code == 401


def test_day_view_lists_rows(client):
    response = client.get("/p/SdS?giorno=330", headers=client.creds)
    assert response.status_code == 200
    assert "Testo A" in response.text and "Testo B" in response.text


def test_approve_toggles_flag(client):
    client.post("/p/SdS/approva", data={"index": "2", "valore": "sì", "giorno": "330"},
                headers=client.creds, follow_redirects=False)
    rows = read_csv(client.registry.text)[1]
    assert [r.approved for r in rows] == [True, True]
    client.post("/p/SdS/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                headers=client.creds, follow_redirects=False)
    rows = read_csv(client.registry.text)[1]
    assert rows[0].approved is False


def test_skip_then_retry_changes_state(client):
    key = f"{DAY}:Post:0"
    client.post("/p/SdS/stato", data={"key": key, "azione": "salta", "giorno": "330"},
                headers=client.creds, follow_redirects=False)
    assert client.state.data[key]["status"] == "skipped"
    client.post("/p/SdS/stato", data={"key": key, "azione": "riprova", "giorno": "330"},
                headers=client.creds, follow_redirects=False)
    assert key not in client.state.data


def test_mark_published_stores_post_id(client):
    key = f"{DAY}:Testo:0"
    client.post("/p/SdS/stato", data={"key": key, "azione": "pubblicato", "giorno": "330",
                                      "post_id": "123_456"},
                headers=client.creds, follow_redirects=False)
    assert client.state.data[key]["status"] == "published"
    assert client.state.data[key]["post_id"] == "123_456"


def test_edit_saves_text_and_time(client):
    client.post("/p/SdS/riga/2", data={"giorno": "330", "ORA": "21:15", "TESTO": "Nuovo testo",
                                       "HASHTAGS": "#libri", "LINK NEL PRIMO COMMENTO": ""},
                headers=client.creds, follow_redirects=False)
    row = read_csv(client.registry.text)[1][1]
    assert row.text == "Nuovo testo" and row.publish_time.hour == 21 and row.hashtags == "#libri"


def test_conflict_returns_409(client):
    client.registry.conflict = True
    response = client.post("/p/SdS/approva", data={"index": "1", "valore": "sì", "giorno": "330"},
                           headers=client.creds, follow_redirects=False)
    assert response.status_code == 409


def test_roundtrip_keeps_multiline_text():
    from pagine_agent.registry import Row
    header = HEADER.split(";")
    data = {name: "" for name in header}
    data.update({"GIORNO": str(DAY), "TIPO": "Testo", "ORA": "19:00", "APPROVATO": "sì",
                 "TESTO": 'Riga 1\nRiga "2"; fine'})
    text = write_csv(header, [Row(index=1, data=data)])
    again = read_csv(text)[1]
    assert again[0].text == 'Riga 1\nRiga "2"; fine'
