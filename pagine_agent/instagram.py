"""Connettore Instagram (Content Publishing della Graph API) per l'account collegato alla Pagina.

Solo immagini singole: il container va creato con un URL pubblico dell'immagine,
poi pubblicato con media_publish. Il primo commento usa l'endpoint dei commenti.
Richiede i permessi instagram_basic, instagram_content_publish e instagram_manage_comments.
"""
import time

from .facebook import FacebookError, FacebookPage


class InstagramPublisher:
    def __init__(self, account_id, access_token, graph_version="v21.0", timeout=60,
                 max_retries=3, status_attempts=10, status_delay=5):
        self.account_id = account_id
        # riusa il client della Graph API: stesso token di Pagina, endpoint diverso
        self.client = FacebookPage(account_id, access_token, graph_version=graph_version,
                                   ai_label=False, timeout=timeout, max_retries=max_retries)
        self.status_attempts = status_attempts
        self.status_delay = status_delay

    def publish_image(self, image_url, caption):
        """Restituisce l'id del media pubblicato su Instagram."""
        creation = self.client._post(f"{self.account_id}/media",
                                     {"image_url": image_url, "caption": caption}).get("id")
        if not creation:
            raise FacebookError("Instagram: container senza id")
        self._wait_ready(creation)
        media_id = self.client._post(f"{self.account_id}/media_publish",
                                     {"creation_id": creation}).get("id")
        if not media_id:
            raise FacebookError("Instagram: pubblicazione senza id")
        return media_id

    def first_comment(self, media_id, message):
        return self.client._post(f"{media_id}/comments", {"message": message}).get("id")

    def _wait_ready(self, creation_id):
        for _ in range(self.status_attempts):
            status = self.client._get(creation_id, {"fields": "status_code"}).get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise FacebookError(f"Instagram: container {status}")
            time.sleep(self.status_delay)
        raise FacebookError("Instagram: elaborazione dell'immagine non terminata in tempo")
