"""Selettore dell'anno (sola lettura per il registro non attivo) e pagina eventi. Finti, nessun Drive."""
import base64
import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

from tests.test_webapp import FakeRegistry, FakeState, _csv, _row  # noqa: E402
from webapp.app import create_app  # noqa: E402

CREDS = {"Authorization": "Basic " + base64.b64encode(b"lorenzo:segreta").decode()}


def _client(events_text=None):
    files = {
        "reg2026.csv": FakeRegistry(_csv([_row("Post", "19:00", testo="Testo 2026", approvato="sì")])),
        "reg2027.csv": FakeRegistry(_csv([_row("Post", "09:00", testo="Testo 2027", approvato="sì", giorno=1)])),
    }
    events = FakeRegistry(events_text) if events_text is not None else None

    def registry_for(page, file_name=None):
        return files[file_name or page["registry_file"]]

    def events_for(page):
        return events

    state = FakeState()
    state.data = {"330:Post:1": {"status": "published", "post_id": "p1", "error": "", "last_attempt": ""}}
    pages = [{"tag": "CdL", "registry_file": "reg2026.csv", "drive_folder_id": "x",
              "registry_years": [2026, 2027]}]
    app = create_app(pages, registry_for, state, timezone="Europe/Rome",
                     auth_user="lorenzo", auth_password="segreta", events_for=events_for if events else None)
    client = TestClient(app)
    client.events = events
    return client, files


def test_anno_attivo_mostra_registro_e_stato_normali():
    client, _ = _client()
    response = client.get("/p/CdL?giorno=330", headers=CREDS)
    assert response.status_code == 200
    assert "Registro 2027: sola lettura" not in response.text
    assert "modifica" in response.text  # l'anno attivo resta scrivibile


def test_anno_non_attivo_e_sola_lettura_senza_stato():
    client, _ = _client()
    response = client.get("/p/CdL?giorno=1&anno=2027", headers=CREDS)
    assert response.status_code == 200
    assert "Registro 2027: sola lettura" in response.text
    assert "Testo 2027" in response.text
    assert "modifica" not in response.text  # nessun pulsante di scrittura
    assert "published" not in response.text  # lo stato del 2026 non si applica al 2027


def test_anno_non_ammesso_risponde_400():
    client, _ = _client()
    assert client.get("/p/CdL?giorno=1&anno=2030", headers=CREDS).status_code == 400
    assert client.get("/p/CdL?giorno=1&anno=abc", headers=CREDS).status_code == 400


def test_calendario_usa_l_anno_scelto():
    client, _ = _client()
    response = client.get("/calendario?tag=CdL&anno=2027", headers=CREDS)
    assert response.status_code == 200
    assert "CdL · 2027" in response.text
    assert "Registro 2027: sola lettura" in response.text


def test_pagina_eventi_mostra_le_righe():
    text = "DATA;RIPETI;TIPO;TITOLO\r\n02-gen;ogni anno;Ricorrenza;Nascita di Asimov\r\n"
    client, _ = _client(events_text=text)
    response = client.get("/p/CdL/eventi", headers=CREDS)
    assert response.status_code == 200
    assert "Nascita di Asimov" in response.text
    assert "eventi (1)" in response.text


EVENTI = "DATA;RIPETI;TIPO;TITOLO\r\n02-gen;ogni anno;Ricorrenza;Asimov\r\n16-dic;ogni anno;Ricorrenza;Dick\r\n"


def test_copia_duplica_la_riga_dopo():
    client, _ = _client(events_text=EVENTI)
    response = client.post("/p/CdL/eventi/riga/0/copia", headers=CREDS, follow_redirects=False)
    assert response.status_code == 303
    rows = [line for line in client.events.text.split("\r\n") if line]
    assert rows[1] == rows[2] == "02-gen;ogni anno;Ricorrenza;Asimov"
    assert rows[3] == "16-dic;ogni anno;Ricorrenza;Dick"


def test_cancella_rimuove_la_riga():
    client, _ = _client(events_text=EVENTI)
    response = client.post("/p/CdL/eventi/riga/0/elimina", headers=CREDS, follow_redirects=False)
    assert response.status_code == 303
    assert "Asimov" not in client.events.text and "Dick" in client.events.text


def test_modifica_salva_i_campi():
    client, _ = _client(events_text=EVENTI)
    response = client.post("/p/CdL/eventi/riga/1", headers=CREDS, follow_redirects=False,
                           data={"c0": "16-dic", "c1": "ogni anno", "c2": "Ricorrenza", "c3": "Philip K. Dick; ristampa"})
    assert response.status_code == 303
    assert '"Philip K. Dick; ristampa"' in client.events.text  # il ; nel titolo viene quotato


def test_riga_inesistente_risponde_404():
    client, _ = _client(events_text=EVENTI)
    assert client.post("/p/CdL/eventi/riga/9/copia", headers=CREDS, follow_redirects=False).status_code == 404
    assert client.get("/p/CdL/eventi/riga/9", headers=CREDS).status_code == 404


def test_pagina_eventi_mostra_i_tasti():
    client, _ = _client(events_text=EVENTI)
    response = client.get("/p/CdL/eventi", headers=CREDS)
    assert "MODIFICA" in response.text and "COPIA" in response.text and "CANCELLA" in response.text


def test_importa_aggiunge_solo_le_righe_nuove():
    client, _ = _client(events_text=EVENTI)
    csv_bytes = ("DATA;RIPETI;TIPO;TITOLO\r\n02-gen;ogni anno;Ricorrenza;Asimov\r\n"
                 "03-gen;ogni anno;Ricorrenza;Tolkien\r\n").encode("utf-8-sig")
    preview = client.post("/p/CdL/eventi/importa/anteprima", headers=CREDS,
                          files={"file": ("e.csv", csv_bytes, "text/csv")})
    assert preview.status_code == 200
    assert "Righe nuove: <b>1</b>" in preview.text and "già presenti (saltate): <b>1</b>" in preview.text
    response = client.post("/p/CdL/eventi/importa", headers=CREDS, follow_redirects=False,
                           data={"dati": csv_bytes.decode("utf-8-sig")})
    assert response.status_code == 303
    assert client.events.text.count("Asimov") == 1 and "Tolkien" in client.events.text


def test_importa_rifiuta_colonne_diverse():
    client, _ = _client(events_text=EVENTI)
    bad = "A;B\r\n1;2\r\n".encode("utf-8")
    response = client.post("/p/CdL/eventi/importa/anteprima", headers=CREDS,
                           files={"file": ("e.csv", bad, "text/csv")})
    assert response.status_code == 400
