"""Web app per gestire le pubblicazioni delle pagine SdS e CdL.

Funzioni: vedere lo stato dei post del giorno, approvare, modificare testo/hashtag/orario/link,
riprovare, saltare o segnare come pubblicato. Accesso con utente e password (HTTP Basic).

Configurazione (variabili d'ambiente):
  APP_USER, APP_PASSWORD          accesso alla web app (completo)
  GUEST_USER, GUEST_PASSWORD      accesso di sola lettura (opzionale)
  <drive_sa_env>                  per le pagine con "drive_sa_env" in config: chiave JSON del service
                                  account che vede già la loro cartella Drive (es. GDRIVE_SA_JSON_SDV)
  OSPITI_JSON                     altri ospiti in sola lettura, ognuno con le sue pagine, es.
                                  [{"user": "roberta", "password": "...", "pages": ["SdV"]}]
  GDRIVE_SA_JSON                  service account con accesso in scrittura alle cartelle Drive
  GITHUB_TOKEN                    token fine-grained, solo contenuti del repository pagine-agent
  GITHUB_REPO                     es. lorenz1971/pagine-agent
  <state_token_env>               per le pagine con "state_repo" in config (agente in un altro
                                  repository, es. SdV): token con Contenuti in lettura e scrittura
                                  su quel repository (es. GITHUB_TOKEN_SDV)
"""
import csv
import hashlib
import hmac
import html
import io
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from pagine_agent.media import MediaError, MediaResolver, stem_suffix
from pagine_agent.registry import Row, occurrences, read_csv, write_csv
from webapp.stores import ConflictError

APPROVED = "sì"
STATE_ACTIONS = {"riprova", "salta", "pubblicato"}
TIPI = ("Post", "Video", "Testo")
SESSION_COOKIE = "pa_session"
MAX_UPLOAD = 15 * 1024 * 1024
UPLOAD_FOLDERS = {"Post": ("Images", {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}),
                  "Testo": ("Text", {".txt": "text/plain", ".md": "text/markdown"})}


def create_app(pages, registry_for, state_store, timezone="Europe/Rome",
               calendar_year=2026, auth_user=None, auth_password=None, media_for=None,
               guest_user=None, guest_password=None, uscite=None, events_for=None, guest_pages=(),
               extra_guests=()):
    """pages: [{tag, registry_file, ...}]. registry_for(page) -> store con load()/save().
    state_store: oggetto con load(tag) e save(tag, state, sha, message).
    guest_pages: se non vuoto, l'ospite vede solo queste pagine (es. Anna Cibotti su A-C).
    extra_guests: altri ospiti in sola lettura, [{"user", "password", "pages"}] (pages vuoto = tutte)."""
    app = FastAPI(title="pagine-agent")
    app.mount("/static", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")), name="static")
    security = HTTPBasic(auto_error=False)
    tz = ZoneInfo(timezone)
    by_tag = {p["tag"]: p for p in pages}

    def credentials_ok(username, password):
        if not (auth_user and auth_password):
            return False
        ok_user = secrets.compare_digest(username.encode(), auth_user.encode())
        ok_pass = secrets.compare_digest(password.encode(), auth_password.encode())
        return ok_user and ok_pass

    # ospiti in sola lettura: il primo è GUEST_USER/GUEST_PASSWORD, gli altri da extra_guests
    guests = []
    if guest_user and guest_password:
        guests.append((guest_user, guest_password, {t for t in (guest_pages or ()) if t in by_tag}))
    for g in extra_guests or ():
        if g.get("user") and g.get("password"):
            guests.append((g["user"], g["password"], {t for t in g.get("pages", ()) if t in by_tag}))

    def guest_ok(username, password):
        """Indice dell'ospite con queste credenziali, oppure None."""
        for i, (user, pwd, _tags) in enumerate(guests):
            ok_user = secrets.compare_digest(username.encode(), user.encode())
            ok_pass = secrets.compare_digest(password.encode(), pwd.encode())
            if ok_user and ok_pass:
                return i
        return None

    def cookie_role(request):
        """('admin', None), ('guest', indice ospite) oppure (None, None), dal cookie firmato."""
        raw = request.cookies.get(SESSION_COOKIE, "")
        if "." not in raw:
            return None, None
        head, signature = raw.rsplit(".", 1)
        guest = None
        if head.startswith("g"):
            role, rest = "guest", head[1:]
            num, _, expires = rest.partition("-") if "-" in rest else ("0", "", rest)
            if not num.isdigit() or int(num) >= len(guests):
                return None, None
            guest = int(num)
        else:
            role, expires = "admin", head
        if not expires.isdigit() or int(expires) < int(time.time()):
            return None, None
        key = guests[guest][1] if role == "guest" else auth_password
        if not key:
            return None, None
        expected = session_signature(key, expires, role)
        return (role, guest) if secrets.compare_digest(signature, expected) else (None, None)

    def is_guest(request):
        return getattr(request.state, "role", "admin") == "guest"

    def guest_tags_of(request):
        """Pagine visibili all'ospite collegato (insieme vuoto = tutte)."""
        i = getattr(request.state, "guest", None)
        return guests[i][2] if is_guest(request) and i is not None else set()

    def visible_pages(request):
        guest_tags = guest_tags_of(request)
        if guest_tags:
            return [p for p in pages if p["tag"] in guest_tags]
        return pages

    def check_guest_scope(request):
        """Con guest_pages l'ospite vede solo quelle pagine: ogni percorso tranne la home deve nominarne una."""
        guest_tags = guest_tags_of(request)
        if not guest_tags or request.url.path == "/":
            return
        tag = request.path_params.get("tag") or request.query_params.get("tag", "")
        if request.url.path == "/calendario" and not tag:
            return  # il calendario senza tag apre la prima pagina visibile
        if tag not in guest_tags:
            raise HTTPException(status_code=403, detail="Questa pagina non è tra quelle che puoi vedere.")

    def require_auth(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)):
        if credentials and credentials_ok(credentials.username, credentials.password):
            request.state.role = "admin"
            return
        guest = guest_ok(credentials.username, credentials.password) if credentials else None
        if guest is not None:
            request.state.role, request.state.guest = "guest", guest
            check_guest_scope(request)
            return
        role, guest = cookie_role(request)
        if role:
            request.state.role, request.state.guest = role, guest
            check_guest_scope(request)
            return
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise HTTPException(status_code=303, headers={"Location": f"/login?next={quote(target)}"})

    def require_write(request: Request, _=Depends(require_auth)):
        if getattr(request.state, "role", "admin") == "guest":
            raise HTTPException(status_code=403, detail="Accesso di sola lettura: non puoi modificare nulla.")

    @app.get("/login", response_class=HTMLResponse)
    def login_form(next: str = "/", error: str = ""):
        return page_html("Accesso", login_markup(next, error), music=False)

    @app.post("/login")
    def login_submit(username: str = Form(...), password: str = Form(...),
                     remember: str = Form(""), next_url: str = Form("/", alias="next")):
        guest = None
        if credentials_ok(username, password):
            role = "admin"
        elif (guest := guest_ok(username, password)) is not None:
            role = "guest"
        else:
            return HTMLResponse(page_markup("Accesso", login_markup(next_url, "Utente o password errati."), music=False),
                                status_code=401)
        days = 30 if remember else None
        lifetime = 30 * 24 * 3600 if remember else 12 * 3600
        expires = str(int(time.time()) + lifetime)
        key = auth_password if role == "admin" else guests[guest][1]
        head = expires if role == "admin" else (f"g{expires}" if guest == 0 else f"g{guest}-{expires}")
        response = RedirectResponse(safe_next(next_url), status_code=303)
        response.set_cookie(SESSION_COOKIE, f"{head}.{session_signature(key, expires, role)}",
                            httponly=True, secure=True, samesite="lax",
                            max_age=(days * 24 * 3600) if days else None)
        return response

    @app.post("/logout")
    def logout():
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, httponly=True, secure=True, samesite="lax")
        return response

    def page_or_404(tag):
        if tag not in by_tag:
            raise HTTPException(status_code=404, detail="Pagina sconosciuta")
        return by_tag[tag]

    def today():
        return datetime.now(tz).timetuple().tm_yday

    def active_year(page):
        return int(re.search(r"(\d{4})", page["registry_file"]).group(1))

    def years_of(page):
        return page.get("registry_years") or [active_year(page)]

    def selected_year(page, request):
        raw = request.query_params.get("anno", "")
        if not raw:
            return active_year(page)
        try:
            year = int(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Anno non valido")
        if year not in years_of(page):
            raise HTTPException(status_code=400, detail="Registro non disponibile per questa pagina")
        return year

    def anno_suffix(page, year):
        return "" if year == active_year(page) else f"&anno={year}"

    def year_selector(page, year, action, hidden=""):
        years = years_of(page)
        if len(years) < 2:
            return ""
        options = "".join(
            f'<option value="{y}"{" selected" if y == year else ""}>{y}'
            f'{" (agent)" if y == active_year(page) else " (sola lettura)"}</option>'
            for y in years)
        return (f'<form method="get" action="{h(action)}" style="display:inline">{hidden}'
                f'<label>Registro <select name="anno" onchange="this.form.submit()">{options}</select></label>'
                f'<noscript><button>Vai</button></noscript></form>')

    def read_only_banner(page, year):
        if year == active_year(page):
            return ""
        return ('<p class="mut" style="border:1px solid #888;padding:8px"><b>Registro ' + str(year) +
                ': sola lettura.</b> L\'agent pubblica dal file ' + h(page["registry_file"]) +
                '. Per passare all\'anno, cambia registry_file in config/pages.json.</p>')

    def media_listing(page):
        """{Images: {nome: (id, mime)}, Video: {...}} della pagina; vuoto se non disponibile."""
        if media_for is None:
            return {}
        try:
            media = media_for(page)
            return {"Images": media.list("Images"), "Video": media.list("Video")}
        except Exception:
            return {}

    def media_info(tag, row, occ, listing):
        """((cartella, url), None) se il media esiste; (None, motivo) altrimenti."""
        folder = {"Post": "Images", "Video": "Video"}.get(row.kind)
        if not folder or not listing:
            return None, "Nessun media per questo tipo di riga."
        try:
            asset = MediaResolver(_NameSource(listing)).media(
                row.day, row.kind, occ[row.index], media_name=row.media)
        except MediaError:
            return None, "Ci sono più file con lo stesso nome del giorno."
        if asset is None:
            return None, f"File mancante nella cartella {folder}."
        file_id, _mime = listing[folder][asset.path]
        return (folder, f"/p/{h(tag)}/file/{h(file_id)}"), None

    def viewer_html(info, reason):
        if info is None:
            return f'<p class="mut">{h(reason)}</p>'
        folder, url = info
        if folder == "Images":
            return f'<img src="{url}" alt="" style="max-width:100%;max-height:75vh">'
        return f'<video src="{url}" controls preload="metadata" style="max-width:100%;max-height:75vh"></video>'

    def roll_html():
        """Colonna «Prossime uscite» a destra delle fasce, da pubblicazioni.json."""
        data = uscite() if uscite else None
        if not data:
            return ""
        hoy = datetime.now(tz).date()
        items = []
        for x in data.get("in_corso", []):
            if not x.get("data"):
                continue
            try:
                when = date.fromisoformat(x["data"])
            except ValueError:
                continue
            if when >= hoy - timedelta(days=1):
                items.append((when, x))
        if not items:
            return ""
        items.sort(key=lambda item: item[0])
        lis = "".join(
            f'<li><span class="roll-date">{when.day} {MESI[when.month - 1]} {when.year}</span>'
            f'<span class="roll-title">{h(x.get("titolo_esteso", ""))}</span></li>'
            for when, x in items)
        # Ogni metà del nastro ripete le uscite fino a coprire la colonna: lo scorrimento resta continuo.
        block = lis
        while block.count("<li>") < 20:
            block += lis
        seconds = max(20, block.count("<li>") * 3)
        return (f'<aside class="roll" aria-label="Prossime uscite">'
                f'<div class="roll-head">Prossime uscite</div>'
                f'<div class="roll-viewport"><div class="roll-track" style="animation-duration:{seconds}s">'
                f'<ul>{block}</ul><ul aria-hidden="true">{block}</ul>'
                f'</div></div></aside>')

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, _=Depends(require_auth)):
        bands = "".join(
            f'<section class="band">'
            f'<a class="band-link" href="/p/{h(p["tag"])}">{h(p.get("nome", p["tag"]))}</a>'
            + (f'<img class="band-img" src="{h(p["home_image"])}" alt="{h(p.get("nome", p["tag"]))}">'
               if p.get("home_image") else '<div class="band-img band-empty"></div>')
            + '</section>'
            for p in visible_pages(request))
        roll = "" if guest_tags_of(request) else roll_html()
        logout = ('<form method="post" action="/logout"><button>Esci</button></form>')
        return page_html("Pagine", f'<style>{HOME_CSS}</style><div class="home-row"><div class="bands">{bands}</div>{roll}</div>{logout}')

    @app.get("/calendario", response_class=HTMLResponse)
    def calendar_view(request: Request, tag: str = "", _=Depends(require_auth)):
        page = page_or_404(tag) if tag else visible_pages(request)[0]
        tag = page["tag"]
        year = selected_year(page, request)
        header, rows, _md5 = load_registry(page, year)
        if year == active_year(page):
            state, _sha = state_store.load(tag)
        else:
            state = {}
        occ = occurrences(rows)
        per_day = {}
        for row in rows:
            if not row.kind:
                continue
            try:
                day = row.day
            except ValueError:
                continue
            entry = state.get(f"{row.day}:{row.kind}:{occ[row.index]}", {})
            status_value = entry.get("status") or row.status
            per_day.setdefault(day, []).append((status_value, row.approved))
        first = date(year, 1, 1)
        days_in_year = (date(year + 1, 1, 1) - first).days
        today_real = datetime.now(tz).date()
        nav = " ".join(f'<a href="/calendario?tag={h(p["tag"])}">{h(p["tag"])}</a>' for p in visible_pages(request))
        legend = ('<p>verde = tutti pubblicati · rosso = almeno un fallito · '
                  'giallo = approvato, in attesa · bianco = da approvare · contorno blu = oggi</p>')
        body = [f'<p><a href="/">&#8962; Home</a> &middot; {nav} &middot; <a href="/p/{h(tag)}/programmazioni">registro programmazioni</a></p>', f'<h2>{h(tag)} · {year}</h2>',
                read_only_banner(page, year),
                year_selector(page, year, "/calendario", hidden=f'<input type="hidden" name="tag" value="{h(tag)}">'),
                legend]
        for month in range(1, 13):
            body.append(f"<h3>{MESI[month - 1]} {year}</h3>")
            body.append('<table class="cal"><tr><th>Sett.</th>' +
                        "".join(f"<th>{g}</th>" for g in GIORNI) + "</tr><tr>")
            month_first = date(year, month, 1)
            first_monday = month_first - timedelta(days=month_first.weekday())
            body.append(f'<th class="wk">{first_monday.isocalendar()[1]}</th>')
            body.append("<td></td>" * month_first.weekday())
            for offset in range(days_in_year):
                real = first + timedelta(days=offset)
                if real.month != month:
                    continue
                if real.weekday() == 0 and real.day != 1:
                    body.append(f'</tr><tr><th class="wk">{real.isocalendar()[1]}</th>')
                day = offset + 1
                items = per_day.get(day, [])
                cls = _calendar_class(items)
                if real == today_real:
                    cls += " today"
                count = len(items) or ""
                body.append(f'<td class="{cls}"><a href="/p/{h(tag)}?giorno={day}{anno_suffix(page, year)}">'
                            f'{real.day}<br><small>{count}</small></a></td>')
            body.append("</tr></table>")
        body.append("<script>document.addEventListener('DOMContentLoaded', function () {"
                    "var t = document.querySelector('td.today');"
                    "if (t) { t.scrollIntoView({block: 'center'}); }"
                    "});</script>")
        return page_html(f"Calendario {tag}", "".join(body), theme=tag)

    def events_grid(page):
        if events_for is None:
            raise HTTPException(status_code=404, detail="Registro eventi non disponibile")
        try:
            text, md5 = events_for(page).load()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        grid = list(csv.reader(io.StringIO(text, newline=""), delimiter=";"))
        header = [c.strip() for c in grid[0]] if grid else []
        width = len(header)
        rows = [(list(r) + [""] * width)[:width] for r in grid[1:] if any(c.strip() for c in r)]
        return header, rows, md5

    def events_save(page, tag, header, rows, md5):
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
        writer.writerow(header)
        writer.writerows(rows)
        try:
            events_for(page).save(buf.getvalue(), md5)
        except ConflictError as exc:
            return page_html("Errore", f'<h1>Errore</h1><p>{h(str(exc))}</p>'
                             f'<p><a href="/p/{h(tag)}/eventi">Torna al registro eventi</a></p>')
        return RedirectResponse(f"/p/{tag}/eventi", status_code=303)

    @app.get("/p/{tag}/eventi", response_class=HTMLResponse)
    def events_view(tag: str, request: Request, _=Depends(require_auth)):
        page = page_or_404(tag)
        header, rows, _md5 = events_grid(page)
        can_write = getattr(request.state, "role", "admin") != "guest"
        head_html = "".join(f"<th>{h(c)}</th>" for c in header) + ("<th>azioni</th>" if can_write else "")
        confirm_js = "return confirm('Eliminare questa riga?')"
        body_rows = []
        for i, r in enumerate(rows):
            cells = "".join(f"<td>{h(c)}</td>" for c in r)
            actions = ""
            if can_write:
                actions = (f'<td><a href="/p/{h(tag)}/eventi/riga/{i}">MODIFICA</a> '
                           f'<form method="post" action="/p/{h(tag)}/eventi/riga/{i}/copia" style="display:inline">'
                           f'<button>COPIA</button></form> '
                           f'<form method="post" action="/p/{h(tag)}/eventi/riga/{i}/elimina" '
                           f'style="display:inline" onsubmit="{h(confirm_js)}">'
                           f'<button class="b-del">CANCELLA</button></form></td>')
            body_rows.append(f"<tr>{cells}{actions}</tr>")
        body = [f'<p><a href="/">&#8962; Home</a> &middot; <a href="/p/{h(tag)}">{h(tag)}</a></p>',
                f'<h1>{h(tag)} · eventi ({len(rows)})</h1>',
                f'<table><tr>{head_html}</tr>{"".join(body_rows)}</table>']
        if can_write:
            body.insert(2, f'<p><a href="/p/{h(tag)}/eventi/esporta">ESPORTA nel registro {active_year(page)}</a></p>')
        return page_html(f"Eventi {tag}", "".join(body), theme=tag)

    MESI_ABBR = {"gen": 1, "feb": 2, "mar": 3, "apr": 4, "mag": 5, "giu": 6,
                 "lug": 7, "ago": 8, "set": 9, "ott": 10, "nov": 11, "dic": 12}

    def event_date(data, year):
        """Data di un evento nell'anno dato: «GG/MM», «GG/MM/AAAA» o «GG-mes» (es. 02-gen)."""
        data = data.strip().lower()
        m = re.fullmatch(r"(\d{2})-([a-z]{3})", data)
        if m and m.group(2) in MESI_ABBR:
            day, month, found_year = int(m.group(1)), MESI_ABBR[m.group(2)], year
        else:
            m = re.fullmatch(r"(\d{2})/(\d{2})(?:/(\d{4}))?", data)
            if not m:
                return None
            day, month = int(m.group(1)), int(m.group(2))
            found_year = int(m.group(3)) if m.group(3) else year
        if found_year != year:
            return None
        try:
            return date(year, month, day)
        except ValueError:
            return None

    GIORNI_IT = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]

    def hhmm(value):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", (value or "").strip())
        return int(m.group(1)) * 60 + int(m.group(2)) if m else None

    # Giorno con un post programmato: un post nella fascia 09–12 e uno nella 14–18.
    FASCE = ((540, 720, 630), (840, 1080, 960))  # (inizio, fine, centro) in minuti

    def free_time(taken, window=(480, 1200), center=1110):
        """Primo orario libero nella finestra, minuti irregolari, almeno 4 ore da quelli presi."""
        for minute in sorted(range(window[0], window[1] + 1), key=lambda m: abs(m - center)):
            if minute % 60 in (0, 30):
                continue
            if all(abs(minute - t) >= 240 for t in taken):
                return f"{minute // 60:02d}:{minute % 60:02d}"
        return None

    def fascia_occupate(times):
        return {i for i, (lo, hi, _c) in enumerate(FASCE)
                for t in times if t is not None and lo <= t <= hi}

    def build_export(page, header, rows, ev_header, ev_rows, year, today_day):
        """Confronta gli eventi con il registro e prepara le righe nuove. Non scrive nulla."""
        idx = {name: i for i, name in enumerate(header)}
        width = len(header)
        sigle = set(page.get("sigle", []))
        existing = {(r[idx["GIORNO"]], r[idx["ARGOMENTO"]]) for r in rows}
        taken = {}
        programmed = set()  # giorni con un post già nel registro
        for r in rows:
            if r[idx["TIPO"]].strip():
                taken.setdefault(r[idx["GIORNO"]], []).append(hhmm(r[idx["ORA"]]))
                programmed.add(r[idx["GIORNO"]])
        hashtags = {}
        for r in rows:
            if r[idx["HASHTAGS"]].strip():
                hashtags.setdefault(r[idx["GIORNO"]], r[idx["HASHTAGS"]])
        report, new_rows = [], []
        for ev in ev_rows:
            data = dict(zip(ev_header, ev + [""] * len(ev_header)))
            when = event_date(data.get("DATA", ""), year)
            titolo = data.get("TITOLO", "")
            if when is None:
                report.append(("", titolo, "data non riconosciuta o di altro anno"))
                continue
            if when < today_day:
                continue
            giorno = str(when.timetuple().tm_yday)
            when_txt = f"{when.day:02d}/{when.month:02d}/{when.year} (GIORNO {giorno})"
            if not data.get("TESTO", "").strip():
                report.append((when_txt, titolo, "senza TESTO: non esportato"))
                continue
            argomento = f"{data.get('TIPO', '')}: {titolo}"
            if (giorno, argomento) in existing:
                report.append((when_txt, titolo, "già presente nel registro"))
                continue
            day_taken = taken.setdefault(giorno, [])
            if len([t for t in day_taken if t is not None]) >= 3:
                report.append((when_txt, titolo, "giorno pieno (3 post)"))
                continue
            occupied = [t for t in day_taken if t is not None]
            if giorno in programmed:
                # Doppio: l'evento va nella fascia non ancora occupata (09–12 oppure 14–18).
                libere = [i for i in range(len(FASCE)) if i not in fascia_occupate(occupied)]
                if not libere:
                    report.append((when_txt, titolo, "giorno doppio: fasce 09–12 e 14–18 già occupate"))
                    continue
                ora = None
                for i in libere:
                    lo, hi, centro = FASCE[i]
                    ora = free_time(occupied, (lo, hi), centro)
                    if ora:
                        break
            else:
                ora = free_time(occupied)
            if ora is None:
                report.append((when_txt, titolo, "nessun orario libero"))
                continue
            row = [""] * width
            row[idx["GIORNO"]] = giorno
            row[idx["NOME_GIORNO"]] = GIORNI_IT[when.weekday()]
            row[idx["ARGOMENTO"]] = argomento
            opera = data.get("OPERA", "").strip()
            row[idx["ROMANZO"]] = opera if opera in sigle else ""
            row[idx["TIPO"]] = "Post"
            row[idx["TESTO"]] = data.get("TESTO", "").strip()
            row[idx["HASHTAGS"]] = hashtags.get(giorno, "")
            row[idx["ORA"]] = ora
            row[idx["PIATTAFORME"]] = "facebook"
            row[idx["LINK NEL PRIMO COMMENTO"]] = data.get("LINK", "").strip()
            day_taken.append(hhmm(ora))
            existing.add((giorno, argomento))
            new_rows.append(row)
            report.append((when_txt, titolo, f"da esportare, ore {ora}"))
        return report, new_rows

    def insert_by_day(rows, idx, new_rows):
        for row in new_rows:
            giorno = int(row[idx["GIORNO"]])
            pos = len(rows)
            for i, r in enumerate(rows):
                if int(r[idx["GIORNO"]]) > giorno:
                    pos = i
                    break
            rows.insert(pos, row)
        return rows

    def registry_grid(page):
        """Registro dell'anno attivo come griglia di liste (per scriverlo senza perdere campi)."""
        try:
            text, md5 = registry_for(page).load()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        grid = list(csv.reader(io.StringIO(text, newline=""), delimiter=";"))
        header = [c.strip() for c in grid[0]] if grid else []
        width = len(header)
        rows = [(list(r) + [""] * width)[:width] for r in grid[1:] if any(c.strip() for c in r)]
        return header, rows, md5

    def export_inputs(page):
        header, rows, md5 = registry_grid(page)
        ev_header, ev_rows, _ev_md5 = events_grid(page)
        return header, rows, md5, ev_header, ev_rows

    @app.get("/p/{tag}/eventi/esporta", response_class=HTMLResponse)
    def events_export_preview(tag: str, _=Depends(require_write)):
        """Anteprima dell'esportazione nel registro dell'anno attivo. Non scrive nulla."""
        page = page_or_404(tag)
        header, rows, _md5, ev_header, ev_rows = export_inputs(page)
        year = active_year(page)
        today_day = datetime.now(tz).date()
        report, new_rows = build_export(page, header, rows, ev_header, ev_rows, year, today_day)
        table = "".join(f"<tr><td>{h(a)}</td><td>{h(b)}</td><td>{h(c)}</td></tr>" for a, b, c in report)
        button = ""
        if new_rows:
            button = (f'<form method="post" action="/p/{h(tag)}/eventi/esporta">'
                      '<button>CONFERMA ESPORTAZIONE</button></form>')
        body = [f'<p><a href="/p/{h(tag)}/eventi">&larr; registro eventi</a></p>',
                f'<h1>{h(tag)} · esportazione nel registro {year}</h1>',
                '<p class="mut">Le righe esportate sono Post non approvati: non escono finché non le approvi nella pagina del giorno.</p>',
                f'<p>Righe nuove: <b>{len(new_rows)}</b></p>',
                f'<table><tr><th>Data</th><th>Titolo</th><th>Esito</th></tr>{table}</table>', button]
        return page_html(f"Esporta eventi {tag}", "".join(body), theme=tag)

    @app.post("/p/{tag}/eventi/esporta")
    def events_export_confirm(tag: str, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, md5, ev_header, ev_rows = export_inputs(page)
        year = active_year(page)
        today_day = datetime.now(tz).date()
        _report, new_rows = build_export(page, header, rows, ev_header, ev_rows, year, today_day)
        if not new_rows:
            return RedirectResponse(f"/p/{tag}/eventi/esporta", status_code=303)
        idx = {name: i for i, name in enumerate(header)}
        rows = insert_by_day(rows, idx, new_rows)
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
        writer.writerow(header)
        writer.writerows(rows)
        try:
            registry_for(page).save(buf.getvalue(), md5)
        except ConflictError as exc:
            return page_html("Errore", f'<h1>Errore</h1><p>{h(str(exc))}</p>'
                             f'<p><a href="/p/{h(tag)}/eventi/esporta">Torna all\'anteprima</a></p>')
        return RedirectResponse(f"/p/{tag}?giorno={int(new_rows[0][idx['GIORNO']])}", status_code=303)

    @app.get("/p/{tag}/eventi/riga/{index}", response_class=HTMLResponse)
    def events_edit_form(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, _md5 = events_grid(page)
        if not 0 <= index < len(rows):
            raise HTTPException(status_code=404, detail="Riga non trovata")
        fields = "".join(
            f'<label style="display:block;margin:8px 0"><b>{h(name)}</b><br>'
            f'<textarea name="c{i}" rows="2" style="width:100%">{h(value)}</textarea></label>'
            for i, (name, value) in enumerate(zip(header, rows[index])))
        body = [f'<p><a href="/p/{h(tag)}/eventi">&larr; registro eventi</a></p>',
                f'<h1>{h(tag)} · modifica evento {index + 1}</h1>',
                f'<form method="post" action="/p/{h(tag)}/eventi/riga/{index}">{fields}'
                f'<button>Salva</button></form>']
        return page_html(f"Modifica evento {tag}", "".join(body), theme=tag)

    @app.post("/p/{tag}/eventi/riga/{index}")
    async def events_save_row(tag: str, index: int, request: Request, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, md5 = events_grid(page)
        if not 0 <= index < len(rows):
            raise HTTPException(status_code=404, detail="Riga non trovata")
        form = await request.form()
        rows[index] = [str(form.get(f"c{i}", "")) for i in range(len(header))]
        return events_save(page, tag, header, rows, md5)

    @app.post("/p/{tag}/eventi/riga/{index}/copia")
    def events_copy_row(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, md5 = events_grid(page)
        if not 0 <= index < len(rows):
            raise HTTPException(status_code=404, detail="Riga non trovata")
        rows.insert(index + 1, list(rows[index]))
        return events_save(page, tag, header, rows, md5)

    @app.post("/p/{tag}/eventi/riga/{index}/elimina")
    def events_delete_row(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, md5 = events_grid(page)
        if not 0 <= index < len(rows):
            raise HTTPException(status_code=404, detail="Riga non trovata")
        del rows[index]
        return events_save(page, tag, header, rows, md5)

    # ---- registro programmazioni: stessa pagina del registro eventi, sul file dei post ----
    PROG_AGENT_COLS = ("STATO", "POST_ID", "ERRORE", "ULTIMO_TENTATIVO")
    PROG_EDITABLE = ("GIORNO", "ARGOMENTO", "ROMANZO", "TIPO", "MEDIA", "TESTO", "HASHTAGS",
                     "ORA", "PIATTAFORME", "LINK NEL PRIMO COMMENTO", "APPROVATO")

    def programmazioni_blocked(tag, rows, row, extra=0):
        """True se una riga dello stesso giorno e tipo, dopo questa, ha già uno stato dell'agent:
        inserire o togliere una riga sposterebbe lo stato su un'altra riga."""
        mine = occurrences(rows)[row.index] + extra
        prefix = f"{row.day}:{row.kind}:"
        state, _sha = state_store.load(tag)
        for key in state:
            suffix = key[len(prefix):] if key.startswith(prefix) else ""
            if suffix.isdigit() and int(suffix) >= mine:
                return True
        return False

    @app.get("/p/{tag}/programmazioni", response_class=HTMLResponse)
    def programmazioni_view(tag: str, request: Request, _=Depends(require_auth)):
        page = page_or_404(tag)
        year = selected_year(page, request)
        header, rows, _md5 = load_registry(page, year)
        can_write = getattr(request.state, "role", "admin") != "guest" and year == active_year(page)
        head_html = "".join(f"<th>{h(c)}</th>" for c in header) + ("<th>azioni</th>" if can_write else "")
        confirm_js = "return confirm('Eliminare questa riga?')"
        body_rows = []
        for row in rows:
            cells = "".join(f"<td>{h(row.data.get(c, ''))}</td>" for c in header)
            actions = ""
            if can_write:
                actions = (f'<td><a href="/p/{h(tag)}/programmazioni/riga/{row.index}">MODIFICA</a> '
                           f'<form method="post" action="/p/{h(tag)}/programmazioni/riga/{row.index}/copia" style="display:inline">'
                           f'<button>COPIA</button></form> '
                           f'<form method="post" action="/p/{h(tag)}/programmazioni/riga/{row.index}/elimina" '
                           f'style="display:inline" onsubmit="{h(confirm_js)}">'
                           f'<button class="b-del">CANCELLA</button></form></td>')
            body_rows.append(f"<tr>{cells}{actions}</tr>")
        body = [f'<p><a href="/">&#8962; Home</a> &middot; <a href="/p/{h(tag)}">{h(tag)}</a></p>',
                f'<h1>{h(tag)} · programmazioni {year} ({len(rows)})</h1>',
                read_only_banner(page, year),
                year_selector(page, year, f"/p/{tag}/programmazioni"),
                f'<table><tr>{head_html}</tr>{"".join(body_rows)}</table>']
        return page_html(f"Programmazioni {tag}", "".join(body), theme=tag)

    @app.get("/p/{tag}/programmazioni/riga/{index}", response_class=HTMLResponse)
    def programmazioni_edit_form(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        header, rows, _md5 = load_registry(page)
        row = find_row(rows, index)
        body = [f'<p><a href="/p/{h(tag)}/programmazioni">&larr; registro programmazioni</a></p>',
                f'<h1>{h(tag)} · modifica riga {index}</h1>',
                row_mask_html(tag, row, f"/p/{tag}/programmazioni/riga/{index}", row.day)]
        return page_html(f"Modifica programmazione {tag}", "".join(body), theme=tag)

    @app.post("/p/{tag}/programmazioni/riga/{index}")
    async def programmazioni_save_row(tag: str, index: int, request: Request, _=Depends(require_write)):
        page = page_or_404(tag)
        form = await request.form()
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            erro = row_mask_apply(row, form)
            if erro:
                return HTMLResponse(page_markup("Errore", f"<h1>Errore</h1><p>{h(erro)}</p>"
                                    f'<p><a href="/p/{h(tag)}/programmazioni">Torna al registro</a></p>'),
                                    status_code=400)
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return HTMLResponse(page_markup("Errore", f"<h1>Errore</h1><p>{h(str(exc))}</p>"), status_code=409)
        return RedirectResponse(f"/p/{tag}/programmazioni", status_code=303)

    @app.post("/p/{tag}/programmazioni/riga/{index}/copia")
    def programmazioni_copy_row(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            if programmazioni_blocked(tag, rows, row, extra=1):
                return HTMLResponse(page_markup("Errore", "<h1>Errore</h1><p>Copia non possibile: una riga "
                                    "successiva dello stesso giorno e tipo ha già uno stato di pubblicazione.</p>"
                                    f'<p><a href="/p/{h(tag)}/programmazioni">Torna al registro</a></p>'),
                                    status_code=409)
            pos = next(i for i, r in enumerate(rows) if r.index == index)
            data = dict(row.data)
            for name in PROG_AGENT_COLS + ("APPROVATO",):
                data[name] = ""
            rows.insert(pos + 1, Row(index=0, data=data))
            for i, r in enumerate(rows, start=1):
                r.index = i
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return HTMLResponse(page_markup("Errore", f"<h1>Errore</h1><p>{h(str(exc))}</p>"), status_code=409)
        return RedirectResponse(f"/p/{tag}/programmazioni", status_code=303)

    @app.post("/p/{tag}/programmazioni/riga/{index}/elimina")
    def programmazioni_delete_row(tag: str, index: int, _=Depends(require_write)):
        page = page_or_404(tag)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            if programmazioni_blocked(tag, rows, row):
                return HTMLResponse(page_markup("Errore", "<h1>Errore</h1><p>Riga non eliminabile: ha già uno "
                                    "stato di pubblicazione, o una riga successiva dello stesso giorno e tipo ce l'ha.</p>"
                                    f'<p><a href="/p/{h(tag)}/programmazioni">Torna al registro</a></p>'),
                                    status_code=409)
            rows = [r for r in rows if r.index != index]
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return HTMLResponse(page_markup("Errore", f"<h1>Errore</h1><p>{h(str(exc))}</p>"), status_code=409)
        return RedirectResponse(f"/p/{tag}/programmazioni", status_code=303)

    @app.get("/p/{tag}/file/{file_id}")
    def media_file(tag: str, file_id: str, _=Depends(require_auth)):
        page = page_or_404(tag)
        listing = media_listing(page)
        allowed = {fid: mime for folder in listing.values() for fid, mime in folder.values()}
        if file_id not in allowed:
            raise HTTPException(status_code=404, detail="File non trovato")
        return Response(content=media_for(page).download(file_id), media_type=allowed[file_id])

    @app.get("/p/{tag}", response_class=HTMLResponse)
    def day_view(tag: str, request: Request, giorno: int = 0, mostra: int = 0, settimana: int = 0,
                 _=Depends(require_auth)):
        page = page_or_404(tag)
        year = selected_year(page, request)
        if settimana and not giorno:
            if not 1 <= settimana <= 53:
                raise HTTPException(status_code=400, detail="Settimana deve essere tra 1 e 53")
            try:
                monday = date.fromisocalendar(year, settimana, 1)
                giorno = monday.timetuple().tm_yday if monday.year == year else 1
            except ValueError:
                raise HTTPException(status_code=400, detail="Settimana non valida per l'anno")
        is_active = year == active_year(page)
        day = giorno or (today() if is_active else 1)
        can_write = getattr(request.state, "role", "admin") != "guest" and is_active
        header, rows, sha_md5 = load_registry(page, year)
        if is_active:
            state, _sha = state_store.load(tag)
        else:
            state = {}
        anno = anno_suffix(page, year)
        anno_field = "" if is_active else f'<input type="hidden" name="anno" value="{year}">'
        occ = occurrences(rows)
        body = [f'<p><a href="/">&#8962; Home</a></p>',
                f'<h1 style="display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;">{h(tag)} &middot; giorno {day} <a href="/calendario?tag={h(tag)}{anno}" style="font-size:14px;font-weight:400;letter-spacing:0;text-transform:none;white-space:nowrap;">calendario</a> <a href="/p/{h(tag)}/eventi" style="font-size:14px;font-weight:400;letter-spacing:0;text-transform:none;white-space:nowrap;">registro eventi</a></h1>',
                f'<p><a href="/p/{h(tag)}?giorno={day - 1}{anno}">&larr; giorno prec.</a> | '
                f'<a href="/p/{h(tag)}?giorno={day + 1}{anno}">giorno succ. &rarr;</a></p>',
                '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:24px;">'
                f'<form method="get" action="/p/{h(tag)}">{anno_field}'
                f'<label>Vai al giorno (1-366) <input type="number" name="giorno" min="1" max="366" '
                f'value="{day}" required></label> '
                f'<button type="submit">Vai</button></form> '
                f'<form method="get" action="/p/{h(tag)}">{anno_field}'
                f'<label>Vai alla settimana (1-53) <input type="number" name="settimana" min="1" max="53" '
                f'required></label> '
                f'<button type="submit">Vai</button></form></div>',
                TESTO_CSS_TAG + '<table><tr><th>Ora</th><th>Tipo</th><th>Argomento</th>'
                '<th>Media</th><th>Approvato</th><th>Esito</th><th>Link post</th></tr>']
        body.insert(2, read_only_banner(page, year) + year_selector(
            page, year, f"/p/{tag}", hidden=f'<input type="hidden" name="giorno" value="{day}">') +
            '')
        table_at = len(body) - 1
        listing = media_listing(page)
        day_rows = [r for r in rows if r.day == day and r.kind]
        target = next((r for r in day_rows if r.index == mostra), None)
        if target is None:
            target = next((r for r in day_rows if media_info(tag, r, occ, listing)[0]), None)
        if target is None and day_rows:
            target = day_rows[0]
        toolbar_html = ""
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
            cls_ap = "b-revoca" if approved else "b-ok"
            anteprima = (f'<a class="b-info" href="/p/{h(tag)}?giorno={day}&mostra={row.index}{anno}#anteprima">'
                         f'anteprima</a>')
            if can_write:
                azioni = (
                    f'<form method="post" action="/p/{h(tag)}/approva">'
                    f'<input type="hidden" name="index" value="{row.index}">'
                    f'<input type="hidden" name="giorno" value="{day}">'
                    f'<input type="hidden" name="valore" value="{toggle}">'
                    f'<button class="{cls_ap}">{label}</button></form>'
                    f'<a class="b-edit" href="/p/{h(tag)}/riga/{row.index}?giorno={day}">modifica</a> · '
                    + anteprima +
                    f'<form method="post" action="/p/{h(tag)}/stato">'
                    f'<input type="hidden" name="key" value="{h(key)}">'
                    f'<input type="hidden" name="giorno" value="{day}">'
                    f'<button class="b-info" name="azione" value="riprova">riprova</button>'
                    f'<button class="b-skip" name="azione" value="salta">salta</button>'
                    f'<button class="b-pub" name="azione" value="pubblicato">segna pubblicato</button>'
                    f'<input name="post_id" placeholder="post_id" size="12"></form>'
                    f'<form method="post" action="/p/{h(tag)}/riga/{row.index}/elimina" '
                    f'onsubmit="return confirm(\'Eliminare questa riga?\')">'
                    f'<input type="hidden" name="giorno" value="{day}">'
                    f'<button class="b-del">elimina</button></form>')
            else:
                azioni = anteprima
            if target is not None and row.index == target.index:
                toolbar_html = azioni
            selected = " class=\"sel\"" if target is not None and row.index == target.index else ""
            body.append(
                f"<tr{selected}><td><a href=\"/p/{h(tag)}?giorno={day}&mostra={row.index}{anno}#anteprima\">"
                f"{h(row.get('ORA'))}</a></td><td>{h(row.kind)}</td>"
                f"<td>{h(row.get('ARGOMENTO'))}</td>"
                f"<td>{h(row.media or '(auto)')}</td>"
                f"<td>{'sì' if approved else 'no'}</td>"
                f"<td>{h(esito)}<br><small>{h(detail)}</small></td>"
                f"<td>{post_link(entry)}</td></tr>"
                f'<tr class="testo-row"><td colspan="7"><div class="testo-box">'
                f'<span class="lbl">Testo</span>{h(row.text)}</div></td></tr>')
        body.append("</table>")
        if toolbar_html:
            body.insert(table_at, f'<div class="toolbar">{toolbar_html}</div>')
        if target is None:
            viewer = '<p class="mut">Nessuna riga per questo giorno.</p>'
        else:
            info, reason = media_info(tag, target, occ, listing)
            viewer = (f'<h3>Riga {target.index} · {h(target.kind)} · {h(target.media or "(auto)")}</h3>'
                      + viewer_html(info, reason))
            if can_write and target.kind in UPLOAD_FOLDERS:
                accept = ",".join(UPLOAD_FOLDERS[target.kind][1])
                viewer += (f'<form method="post" action="/p/{h(tag)}/riga/{target.index}/media" '
                           f'enctype="multipart/form-data" style="margin-top:16px">'
                           f'<input type="hidden" name="giorno" value="{day}">'
                           f'<input type="file" name="file" accept="{accept}" required> '
                           f'<button>Carica e collega</button><br><small class="mut">'
                           f'max 15 MB · il nome del file viene scelto dal sistema</small></form>')
        add_form = new_row_form(tag, day) if can_write else ""
        body.append('<div class="split"><div>' + add_form + '</div>'
                    f'<div class="viewer" id="anteprima">{viewer}</div></div>')
        return page_html(tag, "".join(body), theme=tag)

    @app.post("/p/{tag}/approva")
    def approve(tag: str, index: int = Form(...), valore: str = Form(...),
                giorno: int = Form(...), _=Depends(require_write)):
        page = page_or_404(tag)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            row.data["APPROVATO"] = valore
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    ROW_MASK_LEFT = ("ORA", "TIPO", "MEDIA")
    ROW_MASK_RIGHT = ("ARGOMENTO", "ROMANZO", "HASHTAGS", "PIATTAFORME", "LINK NEL PRIMO COMMENTO")
    ROW_MASK_SAVED = ("ORA", "TIPO", "MEDIA", "ARGOMENTO", "ROMANZO", "HASHTAGS", "PIATTAFORME",
                      "LINK NEL PRIMO COMMENTO", "TESTO")
    ROW_MASK_READONLY = ("STATO", "POST_ID", "ERRORE", "ULTIMO_TENTATIVO")

    def row_mask_html(tag, row, action, giorno):
        """Maschera di MODIFICA della riga: stessa per la pagina del giorno e per il registro programmazioni."""
        def field(name, label=None):
            value = row.data.get(name, "")
            if name == "TIPO":
                opts = "".join(f'<option value="{o}"{" selected" if value == o else ""}>{o or "(vuoto)"}</option>'
                               for o in ("", "Post", "Video", "Testo"))
                control = f'<select name="TIPO">{opts}</select>'
            else:
                control = f'<input name="{h(name)}" value="{h(value)}">'
            return f'<label>{h(label or name)}<br>{control}</label>'

        left = "".join(field(n) for n in ROW_MASK_LEFT)
        right = "".join(field(n) for n in ROW_MASK_RIGHT)
        readonly = "".join(
            f'<label>{h(n)}<br><input value="{h(row.data.get(n, ""))}" readonly></label>'
            for n in ROW_MASK_READONLY)
        return (f'<form method="post" action="{h(action)}" style="display:grid;'
                f'grid-template-columns:1fr 1fr;gap:12px 24px;max-width:960px">'
                f'<input type="hidden" name="giorno" value="{giorno}">'
                f'<div style="display:grid;gap:10px">{left}{readonly}</div>'
                f'<div style="display:grid;gap:10px">{right}</div>'
                f'<label style="grid-column:1/3">TESTO<br>'
                f'<textarea name="TESTO" rows="8" style="width:100%">{h(row.data.get("TESTO", ""))}</textarea></label>'
                f'<div style="grid-column:1/3"><button>Salva</button></div></form>')

    def row_mask_apply(row, form):
        """Applica i campi della maschera alla riga. Restituisce un messaggio d'errore o None."""
        ora = str(form.get("ORA", "")).strip()
        if ora:
            try:
                datetime.strptime(ora, "%H:%M")
            except ValueError:
                return "ORA deve essere HH:MM"
        tipo = str(form.get("TIPO", "")).strip()
        if tipo not in ("",) + TIPI:
            return "TIPO deve essere Post, Video, Testo o vuoto"
        if tipo != row.get("TIPO") and (row.status or row.get("POST_ID")):
            return "Non cambio il TIPO di una riga che ha già uno stato di pubblicazione"
        row.data["ORA"] = ora
        for name in ROW_MASK_SAVED:
            if name not in ("ORA",) and name in form:
                row.data[name] = str(form.get(name, ""))
        return None

    @app.get("/p/{tag}/riga/{index}", response_class=HTMLResponse)
    def edit_form(tag: str, index: int, giorno: int = 0, _=Depends(require_auth)):
        page = page_or_404(tag)
        header, rows, _md5 = load_registry(page)
        row = find_row(rows, index)
        day = giorno or row.day
        form = (f'<h1>{h(tag)} · riga {index}</h1>'
                + row_mask_html(tag, row, f"/p/{tag}/riga/{index}", day))
        return page_html(f"{tag} riga {index}", form, theme=tag)

    @app.post("/p/{tag}/riga/{index}")
    async def edit_save(tag: str, index: int, request: Request, _=Depends(require_write)):
        page = page_or_404(tag)
        form = await request.form()
        giorno = int(str(form.get("giorno", "0")) or 0)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            erro = row_mask_apply(row, form)
            if erro:
                return error_page(erro, tag, giorno, status_code=400)
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    @app.post("/p/{tag}/aggiungi")
    def add_row(tag: str, giorno: int = Form(...), TIPO: str = Form(...), ORA: str = Form(...),
                ARGOMENTO: str = Form(""), TESTO: str = Form(""), HASHTAGS: str = Form(""),
                LINK: str = Form("", alias="LINK NEL PRIMO COMMENTO"), _=Depends(require_write)):
        page = page_or_404(tag)
        if TIPO not in TIPI:
            raise HTTPException(status_code=400, detail="TIPO deve essere Post, Video o Testo")
        try:
            datetime.strptime(ORA, "%H:%M")
        except ValueError:
            raise HTTPException(status_code=400, detail="ORA deve essere HH:MM")
        try:
            header, rows, md5 = load_registry(page)
            data = {name: "" for name in header}
            data.update({"GIORNO": str(giorno), "TIPO": TIPO, "ORA": ORA, "ARGOMENTO": ARGOMENTO,
                         "TESTO": TESTO, "HASHTAGS": HASHTAGS, "LINK NEL PRIMO COMMENTO": LINK,
                         "PIATTAFORME": "facebook"})
            # in coda: le occorrenze delle righe esistenti non cambiano
            rows.append(Row(index=len(rows) + 1, data=data))
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    @app.post("/p/{tag}/riga/{index}/elimina")
    def delete_row(tag: str, index: int, giorno: int = Form(...), _=Depends(require_write)):
        page = page_or_404(tag)
        try:
            header, rows, md5 = load_registry(page)
            row = find_row(rows, index)
            # le chiavi di stato usano l'occorrenza: non si elimina se la riga o una successiva
            # dello stesso giorno e tipo ha già uno stato, altrimenti lo stato scivola su un'altra riga
            mine = occurrences(rows)[row.index]
            prefix = f"{row.day}:{row.kind}:"
            state, _sha = state_store.load(tag)
            for key in state:
                suffix = key[len(prefix):] if key.startswith(prefix) else ""
                if suffix.isdigit() and int(suffix) >= mine:
                    return error_page("Riga non eliminabile: ha già uno stato di pubblicazione "
                                      "(o una riga successiva dello stesso giorno e tipo ce l'ha). "
                                      "Usa 'salta' o modifica il testo.", tag, giorno)
            rows = [r for r in rows if r.index != index]
            registry_for(page).save(write_csv(header, rows), md5)
        except ConflictError as exc:
            return error_page(str(exc), tag, giorno)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}", status_code=303)

    @app.post("/p/{tag}/riga/{index}/media")
    def upload_media(tag: str, index: int, giorno: int = Form(...),
                     file: UploadFile = File(...), _=Depends(require_write)):
        page = page_or_404(tag)
        if media_for is None:
            raise HTTPException(status_code=503, detail="Cartelle media non configurate")
        header, rows, _md5 = load_registry(page)
        row = find_row(rows, index)
        if row.kind not in UPLOAD_FOLDERS:
            return error_page("Per i video carica il file direttamente su Drive, nella cartella Video.",
                              tag, giorno, status_code=400)
        folder, allowed = UPLOAD_FOLDERS[row.kind]
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in allowed:
            return error_page(f"Formato non valido. Per questa riga: {', '.join(allowed)}.",
                              tag, giorno, status_code=400)
        data = file.file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return error_page("File troppo grande (massimo 15 MB).", tag, giorno, status_code=413)
        stem = f"{row.day:03d}{stem_suffix(occurrences(rows)[row.index])}"
        try:  # errori di Drive: messaggio leggibile invece di «Internal Server Error»
            media = media_for(page)
            for name in media.list(folder):
                base = os.path.splitext(name)[0]
                if base == stem or base.endswith("_" + stem):
                    return error_page(f"Esiste già «{name}» in {folder}: non sovrascrivo. "
                                      "Eliminalo su Drive se vuoi sostituirlo.", tag, giorno)
            media.upload(folder, f"{stem}{ext}", data, allowed[ext])
        except Exception as exc:
            logging.getLogger("pagine-agent").exception("upload media fallito: %s/%s", folder, stem)
            return error_page(f"Caricamento su Drive non riuscito ({type(exc).__name__}): {exc}",
                              tag, giorno, status_code=502)
        return RedirectResponse(f"/p/{tag}?giorno={giorno}&mostra={index}#anteprima", status_code=303)

    @app.post("/p/{tag}/stato")
    def change_state(tag: str, key: str = Form(...), azione: str = Form(...),
                     giorno: int = Form(...), post_id: str = Form(""), _=Depends(require_write)):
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

    def load_registry(page, year=None):
        try:
            if year is None or year == active_year(page):
                text, md5 = registry_for(page).load()
            else:
                text, md5 = registry_for(page, f"reg{year}.csv").load()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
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


LANDWAR_CSS = '''
:root{--bg:#16120d;--panel:#211a12;--ink:#e6d8b8;--muted:#9c8d6c;--line:#4a3b26;--gold:#c9a24a;--crimson:#9b2335;--green:#3c6e47;--mist:#2a2a2e;}
body{font-family:Georgia,"Times New Roman",serif;margin:0;padding:1.2rem;background:radial-gradient(ellipse at top,#241c13 0%,var(--bg) 70%);color:var(--ink);min-height:100vh;}
h1,h2,h3{font-weight:normal;letter-spacing:.04em;color:var(--gold);}
h1{border-bottom:1px solid var(--line);padding-bottom:.3rem;}
a{color:var(--gold);} a:hover{color:#e7c673;}
table{border-collapse:collapse;width:100%;font-size:14px;background:var(--panel);}
td,th{border:1px solid var(--line);padding:4px;vertical-align:top;color:var(--ink);}
th{color:var(--gold);background:#2b2216;}
button,input,select,textarea{font-family:inherit;background:#2b2216;color:var(--ink);border:1px solid var(--line);border-radius:2px;}
button{cursor:pointer;padding:3px 8px;} button:hover{border-color:var(--gold);color:var(--gold);}
table.cal{table-layout:fixed;}
table.cal td{height:60px;text-align:center;border:1px solid var(--line);}
table.cal td a{display:block;color:inherit;text-decoration:none;height:100%;}
.cal-ok{background:#1f3324;} .cal-fail{background:#3a1820;}
.cal-appr{background:#3b2f14;} .cal-plan,.cal-empty{background:var(--panel);}
.today{outline:2px solid var(--gold);}
.split{display:flex;gap:48px;align-items:flex-start;margin-top:20px;}
td.azioni{min-width:190px;}
td.azioni form{display:flex;flex-direction:column;align-items:stretch;gap:4px;margin:0 0 8px;}
td.azioni button{text-align:left;width:100%;}
td.azioni input[type=text],td.azioni input:not([type]){width:100%;box-sizing:border-box;}
.split>div{flex:1;min-width:0;}
@media (max-width:700px){.split{flex-direction:column;gap:16px;}td.azioni{min-width:0;}table{font-size:13px;}td{word-break:break-word;}.viewer{min-height:0;order:-1;}}
.viewer{padding:12px;border:1px solid var(--line);min-height:360px;background:var(--mist);text-align:center;}
.mut{color:var(--muted);font-style:italic;}
'''

HOME_CSS = '''body{background:#efe3c6;}
.bands{display:flex;flex-direction:column;gap:18px;max-width:900px;margin:0 auto;}
.band{display:flex;flex-direction:column;}
.band-link{display:flex;align-items:center;justify-content:center;height:110px;background:#e9d7aa;color:#2a2318;text-decoration:none;font-size:22px;letter-spacing:.08em;text-transform:uppercase;border-top:1px solid #8a6d1e;border-bottom:1px solid #8a6d1e;}
.band-link:hover{background:#dfc896;}
.band-img{display:block;width:100%;height:220px;object-fit:cover;background:#ddd;}
.band-empty{background:linear-gradient(135deg,#c9c0ab,#8a8170);}
@media (max-width:700px){.band-link{height:80px;font-size:17px;}.band-img{height:150px;}}
.home-row{display:flex;gap:16px;align-items:stretch;max-width:1140px;margin:0 auto;}
.home-row .bands{flex:1;min-width:0;margin:0;max-width:900px;}
.roll{width:240px;flex:none;background:#2a2318;color:#e9d7aa;border-top:1px solid #8a6d1e;border-bottom:1px solid #8a6d1e;display:flex;flex-direction:column;overflow:hidden;}
.roll-head{padding:10px 12px;font-size:11px;letter-spacing:.12em;text-transform:uppercase;border-bottom:1px solid #8a6d1e;}
.roll-viewport{position:relative;flex:1;overflow:hidden;min-height:200px;}
.roll-track{animation:roll-up linear infinite;}
.roll-track:hover{animation-play-state:paused;}
.roll-track ul{margin:0;padding:0;list-style:none;}
.roll li{padding:10px 12px;border-bottom:1px solid #4a3d24;}
.roll-date{display:block;font-size:11px;letter-spacing:.08em;text-transform:uppercase;opacity:.85;}
.roll-title{display:block;font-size:14px;line-height:1.35;}
@keyframes roll-up{from{transform:translateY(0);}to{transform:translateY(-50%);}}
@media (max-width:700px){.roll{display:none;}.home-row{display:block;}}
@media (prefers-reduced-motion:reduce){.roll-track{animation:none;}}
'''

TESTO_CSS_TAG = ('<style>.testo-row td{border:none;padding:0 4px 14px;}'
                 '.testo-box{background:var(--panel,#f7f5ef);color:var(--ink,#222);border:1px solid var(--line,#ddd);border-radius:8px;'
                 'padding:10px 12px;font-size:15px;line-height:1.6;max-width:68ch;white-space:normal;}'
                 '.testo-box .lbl{display:block;font-size:12px;color:var(--muted,#666);margin-bottom:4px;}'
                 '.toolbar{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;margin:10px 0;'
                 'padding:8px 10px;border:1px solid var(--line,#ddd);border-radius:8px;}'
                 '.toolbar form{display:inline-flex;gap:4px;align-items:center;margin:0;}'
                 '.toolbar input{width:130px;font-size:15px;padding:6px;}'
                 '.toolbar button,.toolbar a{font-size:15px;font-weight:700;text-transform:uppercase;'
                 'letter-spacing:.04em;color:#fff;border:none;border-radius:6px;padding:9px 14px;'
                 'text-decoration:none;display:inline-block;cursor:pointer;font-family:system-ui,sans-serif;}'
                 '.toolbar a{text-decoration:none;}'
                 '.b-ok{background:#1f8a4c;}.b-revoca{background:#5b5b66;}.b-edit{background:#e07b1f;}'
                 '.b-info{background:#2f6fd6;}.b-skip{background:#b8860b;}.b-pub{background:#117a72;}'
                 '.b-del{background:#c62828;}'
                 'tr.sel td{background:var(--line,#eee);}'
                 '@media (max-width:700px){.testo-box{max-width:none;}}</style>')

BASE_CSS = '''body{font-family:system-ui,sans-serif;margin:1rem;}
table{border-collapse:collapse;width:100%;font-size:14px;}
td,th{border:1px solid #ccc;padding:4px;vertical-align:top;}
button{margin:2px;}
table.cal{table-layout:fixed;}
table.cal td{height:60px;text-align:center;border:1px solid #ccc;}
table.cal td a{display:block;color:inherit;text-decoration:none;height:100%;}
.cal-ok{background:#c8e6c9;} .cal-fail{background:#ffcdd2;}
.cal-appr{background:#fff9c4;} .cal-plan,.cal-empty{background:#fff;}
.today{outline:2px solid #1565c0;}
.split{display:flex;gap:48px;align-items:flex-start;margin-top:20px;}
td.azioni{min-width:190px;}
td.azioni form{display:flex;flex-direction:column;align-items:stretch;gap:4px;margin:0 0 8px;}
td.azioni button{text-align:left;width:100%;}
td.azioni input[type=text],td.azioni input:not([type]){width:100%;box-sizing:border-box;}
.split>div{flex:1;min-width:0;}
@media (max-width:700px){.split{flex-direction:column;gap:16px;}td.azioni{min-width:0;}table{font-size:13px;}td{word-break:break-word;}.viewer{min-height:0;order:-1;}}
.viewer{padding:12px;border:1px solid #ccc;min-height:360px;background:#fafafa;text-align:center;}'''


SCIFI_PALETTE = dict(
    bg="#0a0d12", bg_grad="radial-gradient(ellipse at top,#111a24 0%,#0a0d12 70%)",
    panel="#121922", ink="#c4ced9", muted="#6b7b8c", line="#24313f", accent="#9fb4c7",
    hover="#ffffff", ok="#173a31", fail="#4a1620", appr="#1d2a3d", field="#17212c",
    th="#17212c", viewer="#0f151c", h1line="#c8283c", orn="",
    font="Consolas,'Courier New',monospace", ls=".08em")

HORROR_PALETTE = dict(
    bg="#07060d", bg_grad="radial-gradient(ellipse at 50% 0%,#1a1430 0%,#07060d 70%)",
    panel="#0e0c1a", ink="#cfc6e6", muted="#7a6f9c", line="#2d2650", accent="#9d86d6",
    hover="#e0d4ff", ok="#1c3a33", fail="#3b1024", appr="#2a2150", field="#17142a",
    th="#15122a", viewer="#0b0917", h1line="#2d2650", orn="\\25C6  ",
    font="'Palatino Linotype',Palatino,'Book Antiqua',serif", ls=".2em")

THEME_TEMPLATE = """
:root{--bg:@bg@;--panel:@panel@;--ink:@ink@;--muted:@muted@;--line:@line@;--accent:@accent@;--hover:@hover@;}
body{font-family:@font@;margin:0;padding:1.2rem;background:@bg_grad@;color:var(--ink);min-height:100vh;}
h1,h2,h3{font-weight:normal;letter-spacing:@ls@;color:var(--accent);text-transform:uppercase;}
h1{border-bottom:1px solid @h1line@;padding-bottom:.3rem;}
h1::before{content:"@orn@";color:var(--accent);}
a{color:var(--accent);} a:hover{color:var(--hover);}
table{border-collapse:collapse;width:100%;font-size:14px;background:var(--panel);}
td,th{border:1px solid var(--line);padding:4px;vertical-align:top;color:var(--ink);}
th{color:var(--accent);background:@th@;}
button,input,select,textarea{font-family:inherit;background:@field@;color:var(--ink);border:1px solid var(--line);border-radius:2px;}
button{cursor:pointer;padding:3px 8px;} button:hover{border-color:var(--accent);color:var(--accent);}
table.cal{table-layout:fixed;}
table.cal td{height:60px;text-align:center;border:1px solid var(--line);}
table.cal td a{display:block;color:inherit;text-decoration:none;height:100%;}
.cal-ok{background:@ok@;} .cal-fail{background:@fail@;}
.cal-appr{background:@appr@;} .cal-plan,.cal-empty{background:var(--panel);}
.today{outline:2px solid var(--accent);}
.split{display:flex;gap:48px;align-items:flex-start;margin-top:20px;}
td.azioni{min-width:190px;}
td.azioni form{display:flex;flex-direction:column;align-items:stretch;gap:4px;margin:0 0 8px;}
td.azioni button{text-align:left;width:100%;}
td.azioni input[type=text],td.azioni input:not([type]){width:100%;box-sizing:border-box;}
.split>div{flex:1;min-width:0;}
.viewer{padding:12px;border:1px solid var(--line);min-height:360px;background:@viewer@;text-align:center;}
.mut{color:var(--muted);font-style:italic;}
@media (max-width:700px){.split{flex-direction:column;gap:16px;}td.azioni{min-width:0;}table{font-size:13px;}td{word-break:break-word;}.viewer{min-height:0;order:-1;}}
"""


def theme_css(palette):
    css = THEME_TEMPLATE
    for key, value in palette.items():
        css = css.replace("@" + key + "@", value)
    return css


THEME_CSS = {"CdL": LANDWAR_CSS, "SdS": theme_css(SCIFI_PALETTE), "RdP": theme_css(HORROR_PALETTE)}
THEME_SUFFIX = {"CdL": " · Registro di Landwar", "SdS": " · Sangue delle Stelle",
                "RdP": " · Racconti dal Profondo"}


MUSIC_TRACKS = {"CdL": "/static/music/cdl.mp3", "SdS": "/static/music/sds.mp3", "RdP": "/static/music/rdp.mp3"}
MUSIC_HOME = "/static/music/home_page.mp3"


def music_bar(theme):
    src = MUSIC_TRACKS.get(theme, MUSIC_HOME)
    return MUSIC_BAR_TEMPLATE.replace("__SRC__", src)


MUSIC_BAR_TEMPLATE = """<div style="display:flex;justify-content:flex-end;align-items:center;gap:10px;padding:8px 12px;font-size:13px">
<audio id="bgm" src="__SRC__" loop preload="none"></audio>
<button id="bgm-play" type="button" aria-label="Riproduci musica" style="width:34px;height:34px;border-radius:50%;cursor:pointer">&#9654;</button>
<input id="bgm-vol" type="range" min="0" max="100" value="60" aria-label="Volume musica" style="width:90px">
</div>
<script>
(function(){
  var a=document.getElementById('bgm'), b=document.getElementById('bgm-play'), v=document.getElementById('bgm-vol');
  var saved=null; try{ saved=localStorage.getItem('bgm-volume'); }catch(e){}
  if(saved!==null){ v.value=saved; }
  a.volume=v.value/100;
  v.addEventListener('input',function(){ a.volume=v.value/100; try{ localStorage.setItem('bgm-volume',v.value); }catch(e){} });
  b.addEventListener('click',function(){
    if(a.paused){ a.play(); } else { a.pause(); }
  });
  a.addEventListener('play',function(){ b.innerHTML='&#10074;&#10074;'; b.setAttribute('aria-label','Pausa musica'); });
  a.addEventListener('pause',function(){ b.innerHTML='&#9654;'; b.setAttribute('aria-label','Riproduci musica'); });
})();
</script>"""


def page_markup(title, body, theme=None, music=True):
    """Ogni opera ha il suo tema; home e pagine senza tema usano lo stile base."""
    css = THEME_CSS.get(theme, BASE_CSS)
    suffix = THEME_SUFFIX.get(theme, " · pagine-agent")
    return f"""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{h(title)}{suffix}</title>
<style>{css}</style></head><body>{music_bar(theme) if music else ""}{body}</body></html>"""


def post_link(entry):
    """Link al post pubblicato su Facebook, dall'ID salvato nello stato."""
    post_id = (entry.get("post_id") or "").strip()
    if not post_id:
        return "—"
    return (f'<a href="https://www.facebook.com/{quote(post_id)}" target="_blank" '
            f'rel="noopener">apri post</a>')


class _NameSource:
    """Adattatore: il resolver lavora su nomi di file, qui gli elenchi vengono da Drive."""

    def __init__(self, listing):
        self.listing = listing

    def list(self, folder):
        return {name: name for name in self.listing.get(folder, {})}

    def local_path(self, folder, name):
        return name


def session_signature(password, expires, role="admin"):
    key = hashlib.sha256(("pagine-agent-session:" + password).encode()).digest()
    message = expires if role == "admin" else f"{role}:{expires}"
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def safe_next(target):
    """Accetta solo percorsi interni, per evitare redirect verso altri siti."""
    if not target.startswith("/") or target.startswith("//"):
        return "/"
    return target


def login_markup(next_url, error=""):
    msg = f'<p style="color:#b00020">{h(error)}</p>' if error else ""
    return (f'<h1>Accesso</h1>{msg}'
            f'<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{h(next_url)}">'
            f'<p><label>Utente<br><input name="username" autocomplete="username" required></label></p>'
            f'<p><label>Password<br><input name="password" type="password" '
            f'autocomplete="current-password" required></label></p>'
            f'<p><label><input type="checkbox" name="remember" value="1" checked> '
            f'Ricordami su questo dispositivo (30 giorni)</label></p>'
            f'<button>Entra</button></form>')


def page_html(title, body, theme=None, music=True):
    return HTMLResponse(page_markup(title, body, theme=theme, music=music))


MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]
GIORNI = ["Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"]


def _calendar_class(items):
    """items: [(stato, approvato)] dei post del giorno."""
    if not items:
        return "cal-empty"
    statuses = [s for s, _ in items]
    if "failed" in statuses:
        return "cal-fail"
    if all(s == "published" for s in statuses):
        return "cal-ok"
    if any(approved for _, approved in items):
        return "cal-appr"
    return "cal-plan"


def new_row_form(tag, day):
    options = "".join(f'<option value="{t}">{t}</option>' for t in TIPI)
    return (f'<h2>Aggiungi riga</h2><form method="post" action="/p/{h(tag)}/aggiungi">'
            f'<input type="hidden" name="giorno" value="{day}">'
            f'<p><label>TIPO <select name="TIPO">{options}</select></label> '
            f'<label>ORA <input name="ORA" value="10:00" size="6"></label></p>'
            f'<p><label>Argomento<br><input name="ARGOMENTO" size="70"></label></p>'
            f'<p><label>Testo<br><textarea name="TESTO" rows="6" cols="70"></textarea></label></p>'
            f'<p><label>Hashtag<br><input name="HASHTAGS" size="70"></label></p>'
            f'<p><label>Link nel primo commento<br><input name="LINK NEL PRIMO COMMENTO" size="70">'
            f'</label></p><button>Aggiungi</button></form>')


def error_page(message, tag, giorno, status_code=409):
    body = (f"<h1>Errore</h1><p>{h(message)}</p>"
            f'<p><a href="/p/{h(tag)}?giorno={giorno}">Torna alla pagina</a></p>')
    return HTMLResponse(page_markup("Errore", body), status_code=status_code)


def from_environment():
    """Costruisce l'app leggendo config/pages.json e le variabili d'ambiente."""
    import json
    from webapp.stores import DriveMedia, DriveRegistry, GitHubState, RoutedState, drive_service

    with open("config/pages.json", encoding="utf-8") as handle:
        config = json.load(handle)
    service = drive_service(os.environ["GDRIVE_SA_JSON"])
    # una pagina con "drive_sa_env" usa il service account del suo agente (es. quello di Roberta):
    # così non serve condividere la sua cartella Drive con il service account di questo portale
    services = {}
    for page in config["pages"]:
        env = page.get("drive_sa_env")
        if env and os.environ.get(env):
            services[page["tag"]] = drive_service(os.environ[env])

    def service_for(page):
        return services.get(page["tag"], service)
    default_state = GitHubState(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPO"])
    external = {}
    for page in config["pages"]:
        if page.get("state_repo"):
            token = os.environ.get(page.get("state_token_env", ""), "")
            if not token:
                print(f"[{page['tag']}] manca {page.get('state_token_env')}: stato non leggibile")
            external[page["tag"]] = GitHubState(token, page["state_repo"])
    state = RoutedState(default_state, external)
    from webapp.pubblicazioni import PubblicazioniSource
    uscite = PubblicazioniSource(service, config["pubblicazioni_file_id"]).get

    def registry_for(page, file_name=None):
        return DriveRegistry(service_for(page), page["drive_folder_id"], file_name or page["registry_file"])

    def events_for(page):
        return DriveRegistry(service_for(page), page["drive_folder_id"], "eventi.csv")

    def media_for(page):
        return DriveMedia(service_for(page), page["drive_folder_id"])

    return create_app(config["pages"], registry_for, state, timezone=config["timezone"],
                      auth_user=os.environ.get("APP_USER"), auth_password=os.environ.get("APP_PASSWORD"),
                      guest_user=os.environ.get("GUEST_USER"), guest_password=os.environ.get("GUEST_PASSWORD"),
                      guest_pages=[t.strip() for t in os.environ.get("GUEST_PAGES", "").split(",") if t.strip()],
                      extra_guests=json.loads(os.environ.get("OSPITI_JSON") or "[]"),
                      media_for=media_for, uscite=uscite, events_for=events_for)


app = None
if os.environ.get("GDRIVE_SA_JSON"):  # in produzione (es. uvicorn webapp.app:app)
    app = from_environment()
