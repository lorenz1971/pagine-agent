import base64
from datetime import date, timedelta

from fastapi.testclient import TestClient

from webapp.app import create_app
from webapp.pubblicazioni import PubblicazioniSource


class FakeDownload:
    def __init__(self, source):
        self.source = source

    def execute(self):
        if self.source.fail:
            raise RuntimeError("rete")
        return self.source.payload


class FakeFiles:
    def __init__(self, source):
        self.source = source

    def get_media(self, fileId):
        self.source.calls.append(fileId)
        return FakeDownload(self.source)


class FakeDrive:
    def __init__(self, payload):
        self.payload = payload
        self.fail = False
        self.calls = []

    def files(self):
        return FakeFiles(self)


def _data(in_corso):
    return {"pubblicati": [], "in_corso": in_corso}


def test_source_caches_within_ttl_and_refreshes_after():
    now = [0.0]
    drive = FakeDrive(b'{"in_corso": []}')
    src = PubblicazioniSource(drive, "file-id", ttl_seconds=300, clock=lambda: now[0])
    assert src.get() == {"in_corso": []}
    now[0] = 100.0
    assert src.get() == {"in_corso": []}
    assert len(drive.calls) == 1
    now[0] = 400.0
    drive.payload = b'{"in_corso": [{"titolo_esteso": "Nuovo"}]}'
    assert src.get()["in_corso"][0]["titolo_esteso"] == "Nuovo"
    assert len(drive.calls) == 2


def test_source_keeps_last_valid_copy_on_error():
    now = [0.0]
    drive = FakeDrive(b'{"in_corso": []}')
    src = PubblicazioniSource(drive, "file-id", ttl_seconds=1, clock=lambda: now[0])
    src.get()
    drive.fail = True
    now[0] = 10.0
    assert src.get() == {"in_corso": []}


def _client(uscite):
    from tests.test_webapp import FakeRegistry, FakeState, _csv
    registry = FakeRegistry(_csv([]))
    pages = [{"tag": "SdS", "registry_file": "reg2026.csv", "drive_folder_id": "x", "nome": "Sangue"}]
    app = create_app(pages, lambda page: registry, FakeState(), timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta", uscite=uscite)
    creds = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}
    return TestClient(app), creds


def test_home_shows_upcoming_releases_in_column():
    future = (date.today() + timedelta(days=5)).isoformat()
    past = (date.today() - timedelta(days=10)).isoformat()
    tc, creds = _client(lambda: _data([
        {"titolo_esteso": "Sangue delle Stelle, vol. 1 · La Tredicesima Vena", "data": future},
        {"titolo_esteso": "Vecchio titolo", "data": past},
        {"titolo_esteso": "Senza data", "data": None},
    ]))
    html = tc.get("/", headers=creds).text
    assert "Prossime uscite" in html
    assert "La Tredicesima Vena" in html
    assert "Vecchio titolo" not in html
    assert "Senza data" not in html


def test_home_has_no_column_without_data():
    tc, creds = _client(lambda: None)
    html = tc.get("/", headers=creds).text
    assert 'class="roll"' not in html
    assert 'class="bands"' in html
