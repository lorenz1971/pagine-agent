"""Un ciclo di pubblicazione: per ogni pagina pubblica le righe approvate in scadenza.

Regole (come il motore v2, con approvazione obbligatoria):
- la riga deve avere APPROVATO = sì;
- l'orario (ORA) deve essere passato; oltre "grace" minuti senza tentativo -> skipped;
- published/skipped sono definitivi; failed si ritenta dopo "retry" minuti, stesso giorno;
- se manca il media -> skipped (non ritentato).
"""
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .facebook import FacebookError, FacebookPage
from .media import MediaError, MediaResolver
from .registry import occurrences, parse_registry
from .state import PageState


AI_FLAG_VALUES = ("sì", "si", "yes", "true", "1")


def run_cycle(config, pages_cfg, sources, fb_factory, now=None, notify=None):
    """sources: {tag: fonte con csv_text() e media}; fb_factory(page) -> FacebookPage.
    Restituisce la lista di esiti (tag, giorno, tipo, esito)."""
    tz = _zone(config["timezone"])
    now = (now or datetime.now(tz)).astimezone(tz)
    results = []
    for page in pages_cfg:
        tag = page["tag"]
        state = PageState(os.path.join(config["state_dir"], f"{tag}.json"))
        source = sources[tag]
        rows = parse_registry(source.csv_text(page["registry_file"]))
        occ = occurrences(rows)
        resolver = MediaResolver(source)
        fb = None
        for row in rows:
            if row.day != now.timetuple().tm_yday or not row.kind or row.publish_time is None:
                continue
            if not row.approved:
                continue
            key = f"{row.day}:{row.kind}:{occ[row.index]}"
            entry = state.get(key)
            status = entry.get("status")
            # STATO gia' scritto dall'agent locale nel CSV: evita doppie pubblicazioni
            if status in ("published", "skipped") or row.status in ("published", "skipped"):
                continue
            if now.time() < row.publish_time:
                continue
            late = _minutes_between(row.publish_time, now.time())
            if status is None and late > config["grace_minutes"]:
                state.set(key, status="skipped", error=f"Orario superato di {late} min: saltato")
                results.append((tag, row.day, row.kind, "skipped-late"))
                continue
            if status == "failed" and not _retry_due(entry, now, config["retry_minutes"]):
                continue
            if fb is None:
                fb = fb_factory(page)
            outcome = _publish_row(tag, key, row, occ, resolver, fb, state, now, notify)
            results.append((tag, row.day, row.kind, outcome))
        state.save()
    return results


def _publish_row(tag, key, row, occ, resolver, fb, state, now, notify):
    day, kind, n = row.day, row.kind, occ[row.index]
    text = row.text
    if kind != "Testo":
        text = text or resolver.text(day, n) or ""
    if row.hashtags:
        text = f"{text}\n\n{row.hashtags}" if text else row.hashtags
    images, video = [], None
    if kind != "Testo":
        asset = resolver.media(day, kind, n, row.media)
        if asset is None:
            error = f"Media mancante per {kind} giorno {day}"
            state.set(key, status="skipped", error=error)
            _alert(notify, f"[{tag}] SALTATO giorno {day}: {error}")
            return "skipped-missing-media"
        if asset.type == "IMAGE":
            images = [asset.path]
        else:
            video = asset.path
    if not text.strip():
        return _fail(tag, key, state, now, "Testo vuoto", notify, day)
    try:
        ai_label = row.get("CONTENUTO_IA").lower() in AI_FLAG_VALUES
        post_id = fb.publish(text, images=images, video=video, ai_label=ai_label)
    except (FacebookError, MediaError, OSError) as exc:
        return _fail(tag, key, state, now, str(exc), notify, day)
    state.set(key, status="published", post_id=post_id, error="", last_attempt=_iso(now))
    if row.first_comment:
        try:
            fb.first_comment(post_id, row.first_comment)
        except FacebookError as exc:
            _alert(notify, f"[{tag}] primo commento non inviato (giorno {day}): {exc}")
    _alert(notify, f"[{tag}] pubblicato giorno {day} ({kind}): post {post_id}")
    return "published"


def _fail(tag, key, state, now, error, notify, day):
    state.set(key, status="failed", error=error, last_attempt=_iso(now))
    _alert(notify, f"[{tag}] FALLITO giorno {day}: {error}")
    return "failed"


def _retry_due(entry, now, retry_minutes):
    try:
        last = datetime.fromisoformat(entry.get("last_attempt", ""))
    except ValueError:
        return True
    return (now - last).total_seconds() >= retry_minutes * 60


def _minutes_between(start, end):
    return (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)


def _iso(now):
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def _zone(name):
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def telegram_notifier(token, chat_id):
    """Avvisi su Telegram. Senza token/chat non fa nulla."""
    if not token or not chat_id:
        return None

    def send(message):
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
        request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        with urllib.request.urlopen(request, timeout=15) as resp:
            resp.read()
    return send


def _alert(notify, message):
    if notify is None:
        return
    try:
        notify(message)
    except Exception as exc:  # un avviso fallito non deve fermare le pubblicazioni
        print(f"avviso non inviato: {exc}")
