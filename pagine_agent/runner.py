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


KNOWN_PLATFORMS = ("facebook", "instagram", "threads")


def run_cycle(config, pages_cfg, sources, fb_factory, now=None, notify=None, ig_factory=None,
              th_factory=None):
    """sources: {tag: fonte con csv_text() e media}; fb_factory(page) -> FacebookPage;
    ig_factory(page) -> InstagramPublisher, oppure None se la pagina non ha Instagram.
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
        publishers = {}
        for row in rows:
            if row.day != now.timetuple().tm_yday or not row.kind or row.publish_time is None:
                continue
            if not row.approved:
                continue
            for platform in row.platforms:
                base_key = f"{row.day}:{row.kind}:{occ[row.index]}"
                # Facebook mantiene la chiave storica; le altre piattaforme hanno la propria
                key = base_key if platform == "facebook" else f"{base_key}:{platform}"
                if platform not in KNOWN_PLATFORMS:
                    results.append((tag, row.day, row.kind, "skipped-platform"))
                    state.set(key, status="skipped", error=f"Piattaforma sconosciuta: {platform}")
                    continue
                entry = state.get(key)
                status = entry.get("status")
                # STATO gia' scritto dall'agent locale nel CSV: evita doppie pubblicazioni su Facebook
                if status in ("published", "skipped"):
                    continue
                if platform == "facebook" and row.status in ("published", "skipped"):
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
                if platform not in publishers:
                    if platform == "facebook":
                        publishers[platform] = fb_factory(page)
                    elif platform == "threads":
                        if th_factory is None or not page.get("threads_user_id"):
                            state.set(key, status="skipped", error="Threads non configurato per questa pagina")
                            results.append((tag, row.day, row.kind, "skipped-platform"))
                            continue
                        try:
                            publishers[platform] = th_factory(page)
                        except FacebookError as exc:
                            # token mancante o non valido: fallisce solo Threads, non il ciclo
                            results.append((tag, row.day, row.kind,
                                            _fail(tag, key, state, now, str(exc), notify, row.day)))
                            continue
                    elif ig_factory is None or not page.get("instagram_account_id"):
                        state.set(key, status="skipped", error="Instagram non configurato per questa pagina")
                        results.append((tag, row.day, row.kind, "skipped-platform"))
                        continue
                    else:
                        publishers[platform] = ig_factory(page)
                if platform == "facebook":
                    outcome = _publish_row(tag, key, row, occ, resolver, publishers[platform],
                                           state, now, notify)
                elif platform == "threads":
                    outcome = _publish_threads(tag, key, row, occ, resolver, source,
                                               publishers[platform], state, now, notify)
                else:
                    outcome = _publish_instagram(tag, key, row, occ, resolver, source,
                                                 publishers[platform], state, now, notify)
                results.append((tag, row.day, row.kind, outcome))
        state.save()
    return results


def _publish_threads(tag, key, row, occ, resolver, source, th, state, now, notify):
    """Threads: testo da solo (Testo) o testo con immagine (Post, URL pubblico da Images su Drive)."""
    day, kind, n = row.day, row.kind, occ[row.index]
    if kind not in ("Post", "Testo"):
        state.set(key, status="skipped", error=f"Threads non pubblica {kind.lower()} con questo agent")
        return "skipped-platform"
    text = row.text or resolver.text(day, n) or ""
    if row.hashtags:
        text = f"{text}\n\n{row.hashtags}" if text else row.hashtags
    if not text.strip():
        return _fail(tag, key, state, now, "Testo vuoto", notify, day)
    url = None
    if kind == "Post":
        asset = resolver.media(day, kind, n, row.media)
        if asset is None:
            error = f"Media mancante per {kind} giorno {day}"
            state.set(key, status="skipped", error=error)
            _alert(notify, f"[{tag}] SALTATO su Threads giorno {day}: {error}")
            return "skipped-missing-media"
    try:
        if kind == "Post":
            url = source.public_url("Images", os.path.basename(asset.path))
        post_id = th.publish(text, image_url=url)
    except (FacebookError, MediaError, OSError) as exc:
        return _fail(tag, key, state, now, f"Threads: {exc}", notify, day)
    state.set(key, status="published", post_id=post_id, error="", last_attempt=_iso(now))
    if row.first_comment:
        try:
            th.first_comment(post_id, row.first_comment)
        except FacebookError as exc:
            _alert(notify, f"[{tag}] risposta Threads non inviata (giorno {day}): {exc}")
    _alert(notify, f"[{tag}] pubblicato su Threads giorno {day} ({kind}): post {post_id}")
    return "published"


def _publish_instagram(tag, key, row, occ, resolver, source, ig, state, now, notify):
    """Instagram: solo immagini singole, con URL pubblico ricavato dalla cartella Images di Drive."""
    day, kind, n = row.day, row.kind, occ[row.index]
    if kind != "Post":
        error = f"Instagram non pubblica {kind.lower()} con questo agent"
        state.set(key, status="skipped", error=error)
        return "skipped-platform"
    text = row.text or resolver.text(day, n) or ""
    if row.hashtags:
        text = f"{text}\n\n{row.hashtags}" if text else row.hashtags
    if not text.strip():
        return _fail(tag, key, state, now, "Testo vuoto", notify, day)
    asset = resolver.media(day, kind, n, row.media)
    if asset is None:
        error = f"Media mancante per {kind} giorno {day}"
        state.set(key, status="skipped", error=error)
        _alert(notify, f"[{tag}] SALTATO su Instagram giorno {day}: {error}")
        return "skipped-missing-media"
    try:
        url = source.public_url("Images", os.path.basename(asset.path))
        media_id = ig.publish_image(url, text)
    except (FacebookError, MediaError, OSError) as exc:
        return _fail(tag, key, state, now, f"Instagram: {exc}", notify, day)
    state.set(key, status="published", post_id=media_id, error="", last_attempt=_iso(now))
    if row.first_comment:
        try:
            ig.first_comment(media_id, row.first_comment)
        except FacebookError as exc:
            _alert(notify, f"[{tag}] primo commento Instagram non inviato (giorno {day}): {exc}")
    _alert(notify, f"[{tag}] pubblicato su Instagram giorno {day} ({kind}): media {media_id}")
    return "published"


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
    # dettaglio completo nel log di GitHub Actions
    print(f"[{tag}] FALLITO giorno {day}: {error}")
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


def ntfy_notifier(topic):
    """Notifiche push su ntfy.sh (app ntfy sul cellulare). Senza topic non fa nulla."""
    if not topic:
        return None

    def send(message):
        request = urllib.request.Request(f"https://ntfy.sh/{topic}", data=message.encode("utf-8"),
                                         headers={"Title": "pagine-agent"})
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
