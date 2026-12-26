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
        self.uploads = []

    def list(self, folder):
        return self.listing.get(folder, {})

    def download(self, file_id):
        return self.content

    def upload(self, folder, name, data, mime):
        self.uploads.append((folder, name, data, mime))


def _media_client(listing, rows=None, media=None):
    media = media or FakeMedia(listing)
    registry = FakeRegistry(_csv(rows or [_row("Post", "19:00", testo="Testo A", approvato="sì")]))
    state = FakeState()
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x"}]
    app = create_app(pages, lambda page: registry, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta",
                     media_for=lambda page: media)
    tc = TestClient(app)
    tc.creds = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    tc.media = media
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


def test_upload_image_is_named_by_day_and_stored_in_images():
    tc = _media_client({"Images": {}, "Video": {}})
    response = tc.post("/p/SdS/riga/1/media", data={"giorno": "330"},
                       files={"file": ("foto.JPG", b"IMG", "image/jpeg")},
                       headers=tc.creds, follow_redirects=False)
    assert response.status_code == 303
    assert tc.media.uploads == [("Images", "330.jpg", b"IMG", "image/jpeg")]


def test_upload_second_row_gets_letter_suffix():
    rows = [_row("Post", "19:00", testo="A"), _row("Post", "20:00", testo="B")]
    tc = _media_client({"Images": {}, "Video": {}}, rows=rows)
    tc.post("/p/SdS/riga/2/media", data={"giorno": "330"},
            files={"file": ("x.png", b"P", "image/png")}, headers=tc.creds, follow_redirects=False)
    assert tc.media.uploads[0][1] == "330b.png"


def test_upload_refused_when_file_exists():
    tc = _media_client({"Images": {"330.png": ("id", "image/png")}, "Video": {}})
    response = tc.post("/p/SdS/riga/1/media", data={"giorno": "330"},
                       files={"file": ("x.jpg", b"P", "image/jpeg")}, headers=tc.creds,
                       follow_redirects=False)
    assert response.status_code == 409 and tc.media.uploads == []


def test_upload_rejects_wrong_format_and_video_rows():
    tc = _media_client({"Images": {}, "Video": {}})
    bad = tc.post("/p/SdS/riga/1/media", data={"giorno": "330"},
                  files={"file": ("x.gif", b"G", "image/gif")}, headers=tc.creds,
                  follow_redirects=False)
    assert bad.status_code == 400
    video_rows = [_row("Video", "19:00", testo="V")]
    tc2 = _media_client({"Images": {}, "Video": {}}, rows=video_rows)
    resp = tc2.post("/p/SdS/riga/1/media", data={"giorno": "330"},
                    files={"file": ("x.mp4", b"V", "video/mp4")}, headers=tc2.creds,
                    follow_redirects=False)
    assert resp.status_code == 400 and tc2.media.uploads == []


def test_upload_text_for_testo_row():
    rows = [_row("Testo", "19:00", testo="T")]
    tc = _media_client({"Images": {}, "Video": {}}, rows=rows)
    tc.post("/p/SdS/riga/1/media", data={"giorno": "330"},
            files={"file": ("nota.md", b"# T", "text/markdown")}, headers=tc.creds,
            follow_redirects=False)
    assert tc.media.uploads == [("Text", "330.md", b"# T", "text/markdown")]


def test_day_view_links_published_post(client):
    client.state.data = {f"{DAY}:Testo:0": {"status": "published", "post_id": "123_456"}}
    response = client.get(f"/p/SdS?giorno={DAY - 0}", headers=client.creds)
    assert 'href="https://www.facebook.com/123_456"' in response.text


def test_day_view_without_post_shows_dash(client):
    client.state.data = {}
    response = client.get(f"/p/SdS?giorno={DAY - 0}", headers=client.creds)
    assert "apri post" not in response.text


# ---- utente guest (sola lettura) ------------------------------------------

@pytest.fixture
def guest_client():
    registry = FakeRegistry(_csv([_row("Post", "19:00", testo="Testo A", approvato="sì")]))
    state = FakeState()
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x"}]
    app = create_app(pages, lambda page: registry, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta",
                     guest_user="ospite", guest_password="visita")
    tc = TestClient(app)
    tc.registry = registry
    tc.state = state
    tc.guest = {"Authorization": "Basic " + base64.b64encode(b"ospite:visita").decode()}
    return tc


def test_guest_can_view_day(guest_client):
    response = guest_client.get("/p/SdS?giorno=330", headers=guest_client.guest, follow_redirects=False)
    assert response.status_code == 200


def test_guest_cannot_approve(guest_client):
    response = guest_client.post("/p/SdS/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                                 headers=guest_client.guest, follow_redirects=False)
    assert response.status_code == 403
    assert read_csv(guest_client.registry.text)[1][0].approved is True


def test_guest_cannot_add_or_delete(guest_client):
    before = guest_client.registry.text
    r1 = guest_client.post("/p/SdS/aggiungi", data={"giorno": "330", "TIPO": "Testo", "ORA": "10:00"},
                           headers=guest_client.guest, follow_redirects=False)
    r2 = guest_client.post("/p/SdS/riga/1/elimina", data={"giorno": "330"},
                           headers=guest_client.guest, follow_redirects=False)
    assert r1.status_code == 403 and r2.status_code == 403
    assert guest_client.registry.text == before


def test_guest_login_cookie_is_read_only(guest_client):
    response = guest_client.post("/login", data={"username": "ospite", "password": "visita",
                                                 "next": "/p/SdS?giorno=330"}, follow_redirects=False)
    assert response.status_code == 303
    cookie = response.headers["set-cookie"].split("pa_session=")[1].split(";")[0]
    assert cookie.startswith("g")
    jar = {"Cookie": f"pa_session={cookie}"}
    assert guest_client.get("/p/SdS?giorno=330", headers=jar, follow_redirects=False).status_code == 200
    denied = guest_client.post("/p/SdS/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                               headers=jar, follow_redirects=False)
    assert denied.status_code == 403


def test_admin_still_writes_with_guest_configured(guest_client):
    headers = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    response = guest_client.post("/p/SdS/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                                 headers=headers, follow_redirects=False)
    assert response.status_code == 303
    assert read_csv(guest_client.registry.text)[1][0].approved is False


def test_wrong_guest_password_rejected(guest_client):
    response = guest_client.post("/login", data={"username": "ospite", "password": "sbagliata",
                                                 "next": "/"}, follow_redirects=False)
    assert response.status_code == 401


def test_guest_day_page_has_no_write_controls(guest_client):
    response = guest_client.get("/p/SdS?giorno=330", headers=guest_client.guest, follow_redirects=False)
    assert response.status_code == 200
    body = response.text
    assert '/approva"' not in body
    assert "/stato\"" not in body
    assert "/elimina\"" not in body
    assert "/aggiungi\"" not in body
    assert ">modifica<" not in body
    assert ">anteprima<" in body


def test_admin_day_page_has_write_controls(client):
    response = client.get("/p/SdS?giorno=330", headers=client.creds)
    assert response.status_code == 200
    assert '/approva"' in response.text
    assert "/aggiungi\"" in response.text


def test_home_shows_one_band_per_page(client):
    response = client.get("/", headers=client.creds)
    assert response.status_code == 200
    assert response.text.count('class="band"') == 1
    assert 'class="band-link" href="/p/SdS"' in response.text
    assert "band-empty" in response.text


def test_day_page_shows_full_text_below_row(client):
    response = client.get("/p/SdS?giorno=330", headers=client.creds)
    assert response.status_code == 200
    assert 'class="testo-box"' in response.text
    assert "testo-row" in response.text


def test_admin_actions_are_in_toolbar_above_table(client):
    response = client.get("/p/SdS?giorno=330", headers=client.creds)
    text = response.text
    assert '<div class="toolbar">' in text
    assert text.index('<div class="toolbar">') < text.index("<table>")
    assert ">riprova<" in text and ">elimina<" in text
    assert 'class="azioni"' not in text


def test_guest_toolbar_has_no_write_buttons(guest_client):
    response = guest_client.get("/p/SdS?giorno=330", headers=guest_client.guest, follow_redirects=False)
    assert ">riprova<" not in response.text and ">elimina<" not in response.text


def test_home_images_are_served_locally(client):
    for name in ("cdl.jpg", "sds.jpg", "pdp.jpg"):
        r = client.get(f"/static/home/{name}")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"


def test_day_view_links_to_calendar_next_to_title(client):
    response = client.get("/p/SdS?giorno=330", headers=client.creds)
    assert response.status_code == 200
    assert '/calendario?tag=SdS"' in response.text
    assert 'calendario</a> <a href="/p/SdS/eventi"' in response.text
    assert 'registro eventi</a></h1>' in response.text


def test_day_view_jumps_to_monday_of_chosen_week(client):
    response = client.get("/p/SdS?settimana=48", headers=client.creds)
    assert response.status_code == 200
    assert "giorno 327" in response.text
    assert client.get("/p/SdS?settimana=60", headers=client.creds).status_code == 400


def test_calendar_shows_iso_week_number_on_each_row(client):
    response = client.get("/calendario?tag=SdS", headers=client.creds)
    assert response.status_code == 200
    assert '<th class="wk">1</th>' in response.text
    assert '<th class="wk">49</th>' in response.text



# ---- ospite limitato a una pagina (GUEST_PAGES, es. Anna Cibotti su A-C) ----

@pytest.fixture
def scoped_guest():
    registry = FakeRegistry(_csv([_row("Post", "19:00", testo="Testo A", approvato="sì")]))
    state = FakeState()
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x", "nome": "Sangue delle Stelle"},
             {"tag": "A-C", "registry_file": "reg2026.csv", "drive_folder_id": "y", "nome": "Anna Cibotti"}]
    app = create_app(pages, lambda page: registry, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta",
                     guest_user="ospite", guest_password="visita", guest_pages=["A-C"])
    tc = TestClient(app)
    tc.registry = registry
    tc.guest = {"Authorization": "Basic " + base64.b64encode(b"ospite:visita").decode()}
    return tc


def test_scoped_guest_sees_only_her_page(scoped_guest):
    h = scoped_guest.guest
    assert scoped_guest.get("/p/A-C?giorno=330", headers=h, follow_redirects=False).status_code == 200
    assert scoped_guest.get("/p/SdS?giorno=330", headers=h, follow_redirects=False).status_code == 403
    assert scoped_guest.get("/calendario?tag=SdS", headers=h, follow_redirects=False).status_code == 403
    home = scoped_guest.get("/", headers=h, follow_redirects=False)
    assert home.status_code == 200 and "Anna Cibotti" in home.text and "Sangue delle Stelle" not in home.text
    cal = scoped_guest.get("/calendario", headers=h, follow_redirects=False)
    assert cal.status_code == 200 and "A-C" in cal.text and "?tag=SdS" not in cal.text


def test_scoped_guest_cannot_write(scoped_guest):
    before = scoped_guest.registry.text
    r = scoped_guest.post("/p/A-C/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                          headers=scoped_guest.guest, follow_redirects=False)
    assert r.status_code == 403 and scoped_guest.registry.text == before


def test_scoped_guest_login_cookie(scoped_guest):
    response = scoped_guest.post("/login", data={"username": "ospite", "password": "visita",
                                                 "next": "/p/A-C?giorno=330"}, follow_redirects=False)
    cookie = response.headers["set-cookie"].split("pa_session=")[1].split(";")[0]
    jar = {"Cookie": f"pa_session={cookie}"}
    assert scoped_guest.get("/p/A-C?giorno=330", headers=jar, follow_redirects=False).status_code == 200
    assert scoped_guest.get("/p/SdS?giorno=330", headers=jar, follow_redirects=False).status_code == 403


def test_admin_sees_all_with_scoped_guest(scoped_guest):
    admin = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    home = scoped_guest.get("/", headers=admin, follow_redirects=False)
    assert "Anna Cibotti" in home.text and "Sangue delle Stelle" in home.text


def test_routed_state_usa_il_repository_della_pagina():
    from webapp.stores import RoutedState

    class Fake:
        def __init__(self, name):
            self.name, self.saved = name, []

        def load(self, tag):
            return {"da": self.name}, "sha"

        def save(self, tag, state, sha, message):
            self.saved.append(tag)

    comune, roberta = Fake("comune"), Fake("roberta")
    router = RoutedState(comune, {"SdV": roberta})
    assert router.load("SdV")[0] == {"da": "roberta"}
    assert router.load("CdL")[0] == {"da": "comune"}
    router.save("SdV", {}, "sha", "msg")
    router.save("CdL", {}, "sha", "msg")
    assert roberta.saved == ["SdV"] and comune.saved == ["CdL"]


# ---- più ospiti, ognuno con le sue pagine (OSPITI_JSON, es. Roberta solo su SdV) ----

@pytest.fixture
def two_guests():
    registry = FakeRegistry(_csv([_row("Post", "19:00", testo="Testo A", approvato="sì")]))
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x", "nome": "Sangue delle Stelle"},
             {"tag": "SdV", "registry_file": "reg2026.csv", "drive_folder_id": "y", "nome": "Sentiero delle Voci"}]
    app = create_app(pages, lambda page: registry, FakeState(), timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta",
                     guest_user="anna", guest_password="visita",
                     extra_guests=[{"user": "roberta", "password": "ortolano", "pages": ["SdV"]}])
    tc = TestClient(app)
    tc.registry = registry
    return tc


def test_second_guest_sees_only_her_page_and_reads_only(two_guests):
    h = {"Authorization": "Basic " + base64.b64encode(b"roberta:ortolano").decode()}
    assert two_guests.get("/p/SdV?giorno=330", headers=h, follow_redirects=False).status_code == 200
    assert two_guests.get("/p/SdS?giorno=330", headers=h, follow_redirects=False).status_code == 403
    before = two_guests.registry.text
    r = two_guests.post("/p/SdV/approva", data={"index": "1", "valore": "no", "giorno": "330"},
                        headers=h, follow_redirects=False)
    assert r.status_code == 403 and two_guests.registry.text == before
    # il primo ospite (senza GUEST_PAGES) vede ancora tutto
    anna = {"Authorization": "Basic " + base64.b64encode(b"anna:visita").decode()}
    assert two_guests.get("/p/SdS?giorno=330", headers=anna, follow_redirects=False).status_code == 200


def test_second_guest_cookie_keeps_her_scope(two_guests):
    response = two_guests.post("/login", data={"username": "roberta", "password": "ortolano",
                                               "next": "/p/SdV?giorno=330"}, follow_redirects=False)
    cookie = response.headers["set-cookie"].split("pa_session=")[1].split(";")[0]
    jar = {"Cookie": f"pa_session={cookie}"}
    assert two_guests.get("/p/SdV?giorno=330", headers=jar, follow_redirects=False).status_code == 200
    assert two_guests.get("/p/SdS?giorno=330", headers=jar, follow_redirects=False).status_code == 403
    # un cookie con l'indice cambiato non vale
    forged = cookie.replace("g1-", "g0-", 1)
    assert two_guests.get("/p/SdS?giorno=330", headers={"Cookie": f"pa_session={forged}"},
                          follow_redirects=False).status_code == 303
