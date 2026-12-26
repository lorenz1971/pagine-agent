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


def test_esporta_anteprima_non_scrive_e_salta_i_passati():
    text = ("DATA;RIPETI;TIPO;TITOLO\r\n16-dic;ogni anno;Ricorrenza;Dick\r\n"
            "02-gen;ogni anno;Ricorrenza;Asimov\r\n12/11/2025;;Lancio;Vecchio\r\n")
    client, _ = _client(events_text=text)
    before = client.events.text
    response = client.get("/p/CdL/eventi/esporta", headers=CREDS)
    assert response.status_code == 200
    assert "Dick" in response.text and "GIORNO 350" in response.text
    assert "data non riconosciuta o di altro anno" in response.text  # anno diverso: segnalato, non esportato
    assert client.events.text == before  # nessuna scrittura


EVENTI_TESTO = ("DATA;RIPETI;TIPO;TITOLO;OPERA;LINK;NOTE;TESTO\r\n"
                "16-dic;ogni anno;Ricorrenza;Nascita di Dick;;;genere: sci-fi;Presentazione di prova.\r\n")


def test_esporta_conferma_scrive_una_volta_sola():
    # Dipende dalla data di oggi: 16/12/2026 deve essere ancora futuro.
    client, files = _client(events_text=EVENTI_TESTO)
    response = client.post("/p/CdL/eventi/esporta", headers=CREDS, follow_redirects=False)
    assert response.status_code == 303
    testo = files["reg2026.csv"].text
    riga = [r for r in testo.split("\r\n") if r.startswith("350;")]
    assert len(riga) == 1
    campi = riga[0].split(";")
    header = testo.split("\r\n")[0].split(";")
    dati = dict(zip(header, campi))
    assert dati["NOME_GIORNO"] == "Mercoledì" and dati["ARGOMENTO"] == "Ricorrenza: Nascita di Dick"
    assert dati["TIPO"] == "Post" and dati["TESTO"] == "Presentazione di prova." and dati["APPROVATO"] == ""
    assert dati["ORA"] and "08:00" <= dati["ORA"] <= "20:00"
    client.post("/p/CdL/eventi/esporta", headers=CREDS, follow_redirects=False)
    assert files["reg2026.csv"].text.count("Nascita di Dick") == 1  # confronto: nessun duplicato


def _client_con_rubrica(ora_rubrica, events_text):
    rubrica = _csv([_row("Post", ora_rubrica, testo="Rubrica", approvato="sì", giorno=350)])
    files = {"reg2026.csv": FakeRegistry(rubrica), "reg2027.csv": FakeRegistry(_csv([]))}
    events = FakeRegistry(events_text)
    pages = [{"tag": "CdL", "registry_file": "reg2026.csv", "drive_folder_id": "x",
              "registry_years": [2026, 2027]}]
    app = create_app(pages, lambda page, file_name=None: files[file_name or page["registry_file"]],
                     FakeState(), timezone="Europe/Rome", auth_user="lorenzo", auth_password="segreta",
                     events_for=lambda page: events)
    return TestClient(app), files


def test_giorno_doppio_evento_nella_fascia_opposta():
    # Rubrica alle 10:00 (fascia 09–12): l'evento deve andare nella 14–18.
    client, files = _client_con_rubrica("10:00", EVENTI_TESTO)
    client.post("/p/CdL/eventi/esporta", headers=CREDS, follow_redirects=False)
    testo = files["reg2026.csv"].text
    header = testo.split("\r\n")[0].split(";")
    evento = [dict(zip(header, r.split(";"))) for r in testo.split("\r\n")[1:]
              if r.startswith("350;") and "Nascita di Dick" in r][0]
    assert "14:00" <= evento["ORA"] <= "18:00", evento["ORA"]


def test_giorno_senza_rubrica_usa_la_regola_standard():
    # Senza post programmato il giorno non è doppio: la regola standard (vicino alle 18:30) resta.
    client, files = _client_con_rubrica("10:00", EVENTI_TESTO)
    files["reg2026.csv"].text = _csv([])
    client.post("/p/CdL/eventi/esporta", headers=CREDS, follow_redirects=False)
    testo = files["reg2026.csv"].text
    header = testo.split("\r\n")[0].split(";")
    evento = [dict(zip(header, r.split(";"))) for r in testo.split("\r\n")[1:] if r.startswith("350;")][0]
    assert evento["ORA"] == "18:29", evento["ORA"]  # primo minuto libero più vicino alle 18:30


def _client_programmazioni(righe, state=None):
    files = {"reg2026.csv": FakeRegistry(_csv(righe)), "reg2027.csv": FakeRegistry(_csv([]))}
    app_state = FakeState()
    app_state.data = state or {}
    pages = [{"tag": "CdL", "registry_file": "reg2026.csv", "drive_folder_id": "x",
              "registry_years": [2026, 2027]}]
    app = create_app(pages, lambda page, file_name=None: files[file_name or page["registry_file"]],
                     app_state, timezone="Europe/Rome", auth_user="lorenzo", auth_password="segreta",
                     events_for=None)
    return TestClient(app), files


def test_programmazioni_stessa_struttura_della_pagina_eventi():
    client, _ = _client_programmazioni([_row("Post", "10:00", testo="Uno", giorno=350)])
    response = client.get("/p/CdL/programmazioni", headers=CREDS)
    assert response.status_code == 200
    assert "<th>azioni</th>" in response.text and "MODIFICA" in response.text
    assert "COPIA" in response.text and "CANCELLA" in response.text
    assert "programmazioni 2026 (1)" in response.text


def test_programmazioni_copia_inserisce_la_riga_senza_stato():
    client, files = _client_programmazioni([_row("Post", "10:00", testo="Uno", approvato="sì", giorno=350)])
    response = client.post("/p/CdL/programmazioni/riga/1/copia", headers=CREDS, follow_redirects=False)
    assert response.status_code == 303
    righe = files["reg2026.csv"].text.split("\r\n")[1:]
    assert len([r for r in righe if r.startswith("350;")]) == 2
    approvate = [r for r in righe if r.endswith(";sì")]
    assert len(approvate) == 1  # solo l'originale resta approvata: la copia no


def test_programmazioni_copia_bloccata_se_la_riga_successiva_ha_stato():
    stato = {"350:Post:1": {"status": "published", "post_id": "p9", "error": "", "last_attempt": ""}}
    righe = [_row("Post", "10:00", testo="Uno", giorno=350), _row("Post", "16:00", testo="Due", giorno=350)]
    client, files = _client_programmazioni(righe, state=stato)
    before = files["reg2026.csv"].text
    response = client.post("/p/CdL/programmazioni/riga/1/copia", headers=CREDS, follow_redirects=False)
    assert response.status_code == 409
    assert files["reg2026.csv"].text == before  # nessuna scrittura


def test_programmazioni_cancella_e_modifica():
    righe = [_row("Post", "10:00", testo="Uno", giorno=350), _row("Post", "16:00", testo="Due", giorno=351)]
    client, files = _client_programmazioni(righe)
    client.post("/p/CdL/programmazioni/riga/1/elimina", headers=CREDS, follow_redirects=False)
    assert "Uno" not in files["reg2026.csv"].text and "Due" in files["reg2026.csv"].text
    client.post("/p/CdL/programmazioni/riga/1/copia", headers=CREDS, follow_redirects=False)  # riga 1 = Due
    response = client.post("/p/CdL/programmazioni/riga/1", headers=CREDS, data={"TESTO": "Cambiato", "ORA": "17:00"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert "Cambiato" in files["reg2026.csv"].text and "17:00" in files["reg2026.csv"].text


def test_maschera_modifica_stesso_layout_su_pagina_giorno_e_programmazioni():
    righe = [_row("Post", "10:00", testo="Uno", giorno=350)]
    client, files = _client_programmazioni(righe)
    giorno = client.get("/p/CdL/riga/1?giorno=350", headers=CREDS)
    prog = client.get("/p/CdL/programmazioni/riga/1", headers=CREDS)
    for risposta in (giorno, prog):
        assert risposta.status_code == 200
        for campo in ('name="ORA"', 'name="TIPO"', 'name="MEDIA"', 'name="ARGOMENTO"', 'name="ROMANZO"',
                      'name="TESTO"', 'readonly'):
            assert campo in risposta.text, campo
    client.post("/p/CdL/riga/1", headers=CREDS, data={"giorno": "350", "ORA": "16:47", "TIPO": "Post",
                "TESTO": "Nuovo", "ARGOMENTO": "Prova", "ROMANZO": "", "HASHTAGS": "", "PIATTAFORME": "facebook",
                "MEDIA": "", "LINK NEL PRIMO COMMENTO": ""}, follow_redirects=False)
    assert "16:47" in files["reg2026.csv"].text and "Nuovo" in files["reg2026.csv"].text


def test_maschera_modifica_layout_ac_con_upload_media():
    righe = [_row("Post", "10:00", testo="Uno", giorno=350)]
    client, _files = _client_programmazioni(righe)
    for url in ("/p/CdL/riga/1?giorno=350", "/p/CdL/programmazioni/riga/1"):
        testo = client.get(url, headers=CREDS).text
        assert "Ora (HH:MM)" in testo and "Link nel primo commento" in testo
        assert 'cols="70"' in testo and "grid-template-columns" not in testo
        assert "Carica e collega" in testo and "/p/CdL/riga/1/media" in testo
        assert testo.index('name="TIPO"') < testo.index('name="ORA"') < testo.index('name="TESTO"')
