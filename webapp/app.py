"""Web app per gestire le pubblicazioni delle pagine SdS e CdL.

Funzioni: vedere lo stato dei post del giorno, approvare, modificare testo/hashtag/orario/link,
riprovare, saltare o segnare come pubblicato. Accesso con utente e password (HTTP Basic).

Configurazione (variabili d'ambiente):
  APP_USER, APP_PASSWORD          accesso alla web app
  GDRIVE_SA_JSON                  service account con accesso in scrittura alle cartelle Drive
  GITHUB_TOKEN                    token fine-grained, solo contenuti del repository pagine-agent
  GITHUB_REPO                     es. lorenz1971/pagine-agent
"""
import html
import os
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from pagine_agent.registry import occurrences, read_csv, write_csv
from webapp.stores import ConflictError

APPROVED = "sì"
STATE_ACTIONS = {"riprova", "salta", "pubblicato"}


def create_app(pages, registry_for, state_store, timezone="Europe/Rome",
               calendar_year=2026, auth_user=None, auth_password=None):
    """pages: [{tag, registry_file, ...}]. registry_for(page) -> store con load()/save().
    state_store: oggetto con load(tag) e save(tag, state, sha, message)."""
    app = FastAPI(title="pagine-agent")
    security = HTTPBasic()
    tz = ZoneInfo(timezone)
    by_tag = {p["tag"]: p for p in pages}

    def require_auth(credentials: HTTPBasicCredentials = Depends(security)):
        ok_user = secrets.compare_digest(credentials.username.encode(), (auth_user or "").encode())
        ok_pass = secrets.compare_digest(credentials.password.encode(), (auth_password or "").encode())
        if not (auth_user and auth_password and ok_user and ok_pass):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                headers={"WWW-Authenticate": "Basic"})

    def page_or_404(tag):
        if tag not in by_tag:
            raise HTTPException(status_code=404, detail="Pagina sconosciuta")
        return by_tag[tag]

    def today():
        return datetime.now(tz).timetuple().tm_yday

    @app.get("/", response_class=HTMLResponse)
    def home(_=Depends(require_auth)):
        items = "".join(
            f'<li><a href="/p/{h(p["tag"])}">{h(p["tag"])}</a> &middot; giorno {today()}</li>'
            for p in pages)
        return page_html("Pagine", f"<h1>Pagine</h1><ul>{items}</ul>")

    @app.get("/p/{tag}", response_class=HTMLResponse)
    def day_view(tag: str, giorno: int = 0, _=Depends(require_auth)):
        page = page_or_404(tag)
        day = giorno or today()
        header, rows, sha_md5 = load_registry(page)
        state, _sha = state_store.load(tag)
        occ = occurrences(rows)
        body = [f'<h1>{h(tag)} &middot; giorno {day}</h1>',
                f'<p><a href="/p/{h(tag)}?giorno={day - 1}">&larr; giorno prec.</a> | '
                f'<a href="/p/{h(tag)}?giorno={day + 1}">giorno succ. &rarr;</a></p>',
                '<table><tr><th>Ora</th><th>Tipo</th><th>Argomento</th><th>Testo</th>'
                '<th>Media</th><th>Approvato</th><th>Esito</th><th>Azioni</th></tr>']
        for row in rows:
            if row.day != day or not row.kind:
                continue
            key = f"{row.day}:{row.kind}:{occ[row.index]}"
            entry = state.get(key, {})
            esito = entry.get("status") or row.status or "in attesa"
            detail = entry.get("error") or ""
            approved = row.approved
            toggle = "no" if approved else APPROVED
            label = "Revoca" if approved else "Approva"
            body.append(
                f"<tr><td>{h(row.get('ORA'))}</td><td>{h(row.kind)}</td>"
                f"<td>{h(row.get('ARGOMENTO'))}</td>"
                f"<td>{h(row.text[:160])}{'…' if len(row.text) > 160 else ''}</td>"
                f"<td>{h(row.media or '(auto)')}</td>"
                f"<td>{'sì' if approved else 'no'}</td>"
                f"<td>{h(esito)}<br><small>{h(detail)}</small></td>"
                f"<td>"
                f'<form method="post" action="/p/{h(tag)}/approva">'
                f'<input type="hidden" name="index" value="{row.index}">'
                f'<input type="hidden" name="giorno" value="{day}">'
                f'<input type="hidden" name="valore" value="{toggle}">'
                f'<button>{label}</button></form>'
                f'<a href="/p/{h(tag)}/riga/{row.index}?giorno={day}">modifica</a>'
                f'<form method="post" action="/p/{h(tag)}/stato">'
                f'<input type="hidden" name="key" value="{h(key)}">'
                f'<input type="hidden" name="giorno" value="{day}">'
                f'<button name="azione" value="riprova">riprova</button>'
                f'<button name="azione" value="salta">salta</button>'
                f'<button name="azione" value="pubblicato">segna pubblicato</button>'
                f'<input name="post_id" placeholder="post_id" size="12"></form>'
                f"</td></tr>")
        body.append("</table>")
        return page_html(tag, "".join(body))

    @app.post("/p/{tag}/approva")
    def approve(tag: str, index: int = Form(...), valore: str = Form(...),
                giorno: int = Form(...), _=Depends(require_auth)):
        page = page_or_404(tag)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            row.data["APPROVATO"] = valore
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    @app.get("/p/{tag}/riga/{index}", response_class=HTMLResponse)
    def edit_form(tag: str, index: int, giorno: int = 0, _=Depends(require_auth)):
        page = page_or_404(tag)
        header, rows, _md5 = load_registry(page)
        row = find_row(rows, index)
        day = giorno or row.day
        fields = [("ORA", "Ora (HH:MM)"), ("TESTO", "Testo"), ("HASHTAGS", "Hashtag"),
                  ("LINK NEL PRIMO COMMENTO", "Link nel primo commento")]
        inputs = []
        for name, label in fields:
            value = row.get(name)
            if name == "TESTO":
                control = f'<textarea name="{name}" rows="8" cols="70">{h(value)}</textarea>'
            else:
                control = f'<input name="{name}" value="{h(value)}" size="70">'
            inputs.append(f"<p><label>{label}<br>{control}</label></p>")
        form = (f'<h1>{h(tag)} · riga {index}</h1>'
                f'<form method="post" action="/p/{h(tag)}/riga/{index}">'
                f'<input type="hidden" name="giorno" value="{day}">'
                + "".join(inputs) + '<button>Salva</button></form>')
        return page_html(f"{tag} riga {index}", form)

    @app.post("/p/{tag}/riga/{index}")
    def edit_save(tag: str, index: int, giorno: int = Form(...),
                  ORA: str = Form(""), TESTO: str = Form(""), HASHTAGS: str = Form(""),
                  LINK: str = Form("", alias="LINK NEL PRIMO COMMENTO"),
                  _=Depends(require_auth)):
        page = page_or_404(tag)
        if ORA:
            try:
                datetime.strptime(ORA, "%H:%M")
            except ValueError:
                raise HTTPException(status_code=400, detail="ORA deve essere HH:MM")
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            if ORA:
                row.data["ORA"] = ORA
            row.data["TESTO"] = TESTO
            row.data["HASHTAGS"] = HASHTAGS
            row.data["LINK NEL PRIMO COMMENTO"] = LINK
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    @app.post("/p/{tag}/stato")
    def change_state(tag: str, key: str = Form(...), azione: str = Form(...),
                     giorno: int = Form(...), post_id: str = Form(""), _=Depends(require_auth)):
        page_or_404(tag)
        if azione not in STATE_ACTIONS:
            raise HTTPException(status_code=400, detail="Azione sconosciuta")
        now = datetime.now(tz).isoformat(timespec="seconds")
        try:
            state, sha = state_store.load(tag)
            if azione == "riprova":
                state.pop(key, None)
            elif azione == "salta":
                state[key] = {"status": "skipped", "error": "Saltato dalla web app", "last_attempt": now}
            else:
                state[key] = {"status": "published", "post_id": post_id.strip(), "error": "",
                              "last_attempt": now}
            state_store.save(tag, state, sha, f"web: {azione} {key}")
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    def load_registry(page):
        text, md5 = registry_for(page).load()
        header, rows = read_csv(text)
        return header, rows, md5

    def find_row(rows, index):
        for row in rows:
            if row.index == index:
                return row
        raise HTTPException(status_code=404, detail="Riga non trovata")

    return app


def h(value):
    return html.escape(str(value), quote=True)


def page_markup(title, body):
    return f"""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)} · pagine-agent</title>
<style>body{{font-family:system-ui,sans-serif;margin:1rem;}}
table{{border-collapse:collapse;width:100%;font-size:14px;}}
td,th{{border:1px solid #ccc;padding:4px;vertical-align:top;}}
button{{margin:2px;}}</style></head><body>{body}</body></html>"""


def page_html(title, body):
    return HTMLResponse(page_markup(title, body))


def error_page(message, tag, giorno):
    body = (f"<h1>Errore</h1><p>{h(message)}</p>"
            f'<p><a href="/p/{h(tag)}?giorno={giorno}">Torna alla pagina</a></p>')
    return HTMLResponse(page_markup("Errore", body), status_code=409)


def from_environment():
    """Costruisce l'app leggendo config/pages.json e le variabili d'ambiente."""
    import json
    from webapp.stores import DriveRegistry, GitHubState, drive_service

    with open("config/pages.json", encoding="utf-8") as handle:
        config = json.load(handle)
    service = drive_service(os.environ["GDRIVE_SA_JSON"])
    state = GitHubState(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPO"])

    def registry_for(page):
        return DriveRegistry(service, page["drive_folder_id"], page["registry_file"])

    return create_app(config["pages"], registry_for, state, timezone=config["timezone"],
                      auth_user=os.environ.get("APP_USER"), auth_password=os.environ.get("APP_PASSWORD"))


app = None
if os.environ.get("GDRIVE_SA_JSON"):  # in produzione (es. uvicorn webapp.app:app)
    app = from_environment()
