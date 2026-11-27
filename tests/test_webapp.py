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
    response = client.get("/p/SdS?giorno=330", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/login?next=")
    bad = {"Authorization": "Basic " + base64.b64encode(b"x:y").decode()}
    assert client.get("/p/SdS?giorno=330", headers=bad, follow_redirects=False).status_code == 303
    assert "www-authenticate" not in client.get("/", follow_redirects=False).headers


def _login(client, remember="1", password="segreta"):
    return client.post("/login", data={"username": "lorenzo", "password": password,
                                       "remember": remember, "next": "/p/SdS?giorno=330"},
                       follow_redirects=False)


def test_login_sets_secure_cookie_and_grants_access(client):
    response = _login(client)
    assert response.status_code == 303 and response.headers["location"] == "/p/SdS?giorno=330"
    cookie = response.headers["set-cookie"]
    assert "pa_session=" in cookie and "HttpOnly" in cookie and "Secure" in cookie
    assert "Max-Age=" in cookie
    value = cookie.split("pa_session=")[1].split(";")[0]
    response = client.get("/p/SdS?giorno=330", headers={"Cookie": f"pa_session={value}"},
                          follow_redirects=False)
    assert response.status_code == 200


def test_login_without_remember_has_no_max_age(client):
    cookie = _login(client, remember="").headers["set-cookie"]
    assert "Max-Age" not in cookie


def test_login_wrong_password_is_rejected(client):
    response = _login(client, password="sbagliata")
    assert response.status_code == 401 and "errati" in response.text
    assert "set-cookie" not in response.headers


def test_forged_cookie_is_rejected(client):
    response = client.get("/p/SdS?giorno=330", headers={"Cookie": "pa_session=9999999999.deadbeef"},
                          follow_redirects=False)
    assert response.status_code == 303


def test_next_url_must_be_internal(client):
    response = client.post("/login", data={"username": "lorenzo", "password": "segreta",
                                           "next": "https://evil.example"}, follow_redirects=False)
    assert response.headers["location"] == "/"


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


def test_add_row_appends_at_end_and_keeps_existing_states(client):
    client.state.data = {f"{DAY}:Testo:0": {"status": "published", "post_id": "1"}}
    response = client.post("/p/SdS/aggiungi", data={
        "giorno": "330", "TIPO": "Post", "ORA": "21:00", "ARGOMENTO": "Nuova",
        "TESTO": "Testo nuovo", "HASHTAGS": "#x", "LINK NEL PRIMO COMMENTO": ""},
        headers=client.creds, follow_redirects=False)
    assert response.status_code == 303
    rows = read_csv(client.registry.text)[1]
    assert len(rows) == 3 and rows[2].text == "Testo nuovo" and rows[2].kind == "Post"
    assert client.state.data[f"{DAY}:Testo:0"]["post_id"] == "1"


def test_add_row_rejects_bad_time(client):
    response = client.post("/p/SdS/aggiungi", data={
        "giorno": "330", "TIPO": "Post", "ORA": "25:99", "TESTO": "x"},
        headers=client.creds, follow_redirects=False)
    assert response.status_code == 400
    assert len(read_csv(client.registry.text)[1]) == 2


def test_delete_unpublished_row(client):
    response = client.post("/p/SdS/riga/2/elimina", data={"giorno": "330"},
                           headers=client.creds, follow_redirects=False)
    assert response.status_code == 303
    rows = read_csv(client.registry.text)[1]
    assert [r.text for r in rows] == ["Testo A"]


def test_delete_blocked_when_row_has_state(client):
    client.state.data = {f"{DAY}:Testo:0": {"status": "published", "post_id": "1"}}
    response = client.post("/p/SdS/riga/2/elimina", data={"giorno": "330"},
                           headers=client.creds, follow_redirects=False)
    assert response.status_code == 409
    assert len(read_csv(client.registry.text)[1]) == 2


def test_delete_blocked_when_later_row_of_same_kind_has_state(client):
    # aggiunge una seconda riga Post dopo quella esistente, con stato sulla seconda
    registry = FakeRegistry(_csv([
        _row("Post", "19:00", testo="P1"),
        _row("Post", "20:00", testo="P2"),
    ]))
    client.registry.text = registry.text
    client.state.data = {f"{DAY}:Post:1": {"status": "published", "post_id": "9"}}
    response = client.post("/p/SdS/riga/1/elimina", data={"giorno": "330"},
                           headers=client.creds, follow_redirects=False)
    assert response.status_code == 409
    assert len(read_csv(client.registry.text)[1]) == 2


def test_calendar_marks_failed_day(client):
    client.state.data = {f"{DAY}:Post:0": {"status": "failed", "error": "x"}}
    response = client.get("/calendario?tag=SdS", headers=client.creds)
    assert response.status_code == 200
    assert "Calendario SdS" in response.text
    assert 'class="cal-fail' in response.text


def test_calendar_marks_approved_day_yellow(client):
    client.state.data = {}
    response = client.get("/calendario?tag=SdS", headers=client.creds)
    assert 'class="cal-appr' in response.text


class FakeMedia:
    def __init__(self, listing, content=b"BYTES"):
        self.listing = listing
        self.content = content

    def list(self, folder):
        return self.listing.get(folder, {})

    def download(self, file_id):
        return self.content


def _media_client(listing):
    registry = FakeRegistry(_csv([_row("Post", "19:00", testo="Testo A", approvato="sì")]))
    state = FakeState()
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x"}]
    app = create_app(pages, lambda page: registry, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta", media_for=lambda page: FakeMedia(listing))
    tc = TestClient(app)
    tc.creds = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    return tc


def test_day_view_shows_image_preview():
    tc = _media_client({"Images": {"330.jpg": ("id-img", "image/jpeg")}, "Video": {}})
    response = tc.get("/p/SdS?giorno=330", headers=tc.creds)
    assert 'src="/p/SdS/file/id-img"' in response.text


def test_day_view_shows_missing_media():
    tc = _media_client({"Images": {}, "Video": {}})
    response = tc.get("/p/SdS?giorno=330", headers=tc.creds)
    assert "manca" in response.text


def test_media_file_served_only_when_listed():
    tc = _media_client({"Images": {"330.jpg": ("id-img", "image/jpeg")}, "Video": {}})
    ok = tc.get("/p/SdS/file/id-img", headers=tc.creds)
    assert ok.status_code == 200 and ok.content == b"BYTES" and ok.headers["content-type"] == "image/jpeg"
    assert tc.get("/p/SdS/file/altro-id", headers=tc.creds).status_code == 404


def test_media_file_requires_login():
    tc = _media_client({"Images": {"330.jpg": ("id-img", "image/jpeg")}, "Video": {}})
    response = tc.get("/p/SdS/file/id-img", follow_redirects=False)
    assert response.status_code == 303
