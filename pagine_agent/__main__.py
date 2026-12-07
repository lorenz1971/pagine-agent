"""Entry point: python -m pagine_agent [--only SdS] [--dry-run] [--local-root DIR --now ISO]

Variabili d'ambiente (GitHub Secrets in produzione):
  FB_TOKEN_SDS, FB_TOKEN_CDL, FB_TOKEN_PROVA, FB_TOKEN_AC   token di Pagina (nomi in config/pages.json)
  NTFY_TOPIC                   avvisi ntfy; una pagina può avere il suo topic con "notify_env"
  GDRIVE_SA_JSON               chiave JSON del service account Google Drive
  THREADS_TOKEN_<TAG>           token utente Threads (nome in threads_token_env, facoltativo)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   avvisi (opzionali)
"""
import argparse
import json
import os
import sys
import tempfile
from datetime import datetime

from .facebook import FacebookPage
from .instagram import InstagramPublisher
from .threads import ThreadsPublisher
from .media import LocalSource
from .runner import ntfy_notifier, run_cycle


class DryRunFacebook:
    """Non pubblica: stampa cosa farebbe."""

    def __init__(self, tag):
        self.tag = tag

    def publish(self, text, images=(), video=None, ai_label=False):
        media = video or (images[0] if images else "solo testo")
        print(f"[dry-run {self.tag}] pubblicherei: {media}\n{text}\n---")
        return "dry-run"

    def first_comment(self, post_id, message):
        print(f"[dry-run {self.tag}] primo commento: {message}")


class DryRunThreads:
    def __init__(self, tag):
        self.tag = tag

    def publish(self, text, image_url=None):
        print(f"[dry-run {self.tag}] Threads: pubblicherei {image_url or 'solo testo'}\n{text}\n---")
        return "dry-run"

    def first_comment(self, post_id, message):
        print(f"[dry-run {self.tag}] Threads risposta: {message}")


class DryRunInstagram:
    def __init__(self, tag):
        self.tag = tag

    def publish_image(self, url, caption):
        print(f"[dry-run {self.tag}] Instagram: pubblicherei {url}\n{caption}\n---")
        return "dry-run"

    def first_comment(self, media_id, message):
        print(f"[dry-run {self.tag}] Instagram primo commento: {message}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pagine_agent")
    parser.add_argument("--config", default="config/pages.json")
    parser.add_argument("--only", help="tag di una sola pagina (es. SdS)")
    parser.add_argument("--dry-run", action="store_true", help="non pubblica, non scrive lo stato")
    parser.add_argument("--local-root", help="prove: cartella con <TAG>/ contenente reg, Images, Video, Text")
    parser.add_argument("--now", help="data e ora ISO per le prove, es. 2026-11-26T19:30:00+01:00")
    args = parser.parse_args(argv)

    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    pages = [p for p in config["pages"] if not args.only or p["tag"] == args.only]
    if not pages:
        print("Nessuna pagina selezionata")
        return 1

    if args.dry_run:
        config["state_dir"] = tempfile.mkdtemp(prefix="pagine-dry-")

    if args.local_root:
        sources = {p["tag"]: LocalSource(os.path.join(args.local_root, p["tag"])) for p in pages}
    else:
        from .drive import DriveSource
        cache = os.path.join(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()), "pagine-cache")
        sa_json = os.environ["GDRIVE_SA_JSON"]
        sources = {p["tag"]: DriveSource(p["drive_folder_id"], sa_json, os.path.join(cache, p["tag"]))
                   for p in pages}

    def fb_factory(page):
        if args.dry_run:
            return DryRunFacebook(page["tag"])
        token = os.environ.get(page["token_env"], "")
        return FacebookPage(page["page_id"], token, ai_label=page.get("ai_label", True))

    def ig_factory(page):
        if args.dry_run:
            return DryRunInstagram(page["tag"])
        token = os.environ.get(page["token_env"], "")
        return InstagramPublisher(page["instagram_account_id"], token)

    def th_factory(page):
        if args.dry_run:
            return DryRunThreads(page["tag"])
        token = os.environ.get(page.get("threads_token_env", ""), "")
        return ThreadsPublisher(page["threads_user_id"], token)

    def notify_for(page):
        """Avvisi ntfy: topic della pagina (notify_env in config) oppure quello comune NTFY_TOPIC."""
        if args.dry_run:
            return None
        topic = os.environ.get(page.get("notify_env", ""), "") or os.environ.get("NTFY_TOPIC", "")
        return ntfy_notifier(topic)

    now = datetime.fromisoformat(args.now) if args.now else None

    # Una pagina alla volta: se una (es. cartella Drive non condivisa) va in errore,
    # le altre pubblicano lo stesso e il loro stato viene salvato.
    results = []
    for page in pages:
        notify = notify_for(page)
        try:
            results += run_cycle(config, [page], sources, fb_factory, now=now, notify=notify,
                                 ig_factory=ig_factory, th_factory=th_factory)
        except Exception as exc:  # noqa: BLE001
            print(f"[{page['tag']}] ERRORE nel ciclo: {exc!r}")
            if notify:
                try:
                    notify(f"[{page['tag']}] ERRORE nel ciclo: {exc}")
                except Exception as alert_exc:  # noqa: BLE001
                    print(f"avviso non inviato: {alert_exc}")
    if not results:
        print("Nessuna riga da pubblicare in questo ciclo")
    for tag, day, kind, outcome in results:
        print(f"{tag} giorno {day} {kind}: {outcome}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
