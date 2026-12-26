"""Connettore Threads (Threads API di Meta) per l'account Threads dell'autrice.

Il token NON è quello della Pagina Facebook: è un token utente Threads
(permessi threads_basic e threads_content_publish) che dura 60 giorni e va
rinnovato (vedi pagine_agent/threads_token.py e il workflow threads-token).
Pubblica testo da solo o testo con un'immagine (URL pubblico). Il «primo
commento» diventa una risposta al post.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from .facebook import FacebookError

THREADS_BASE = "https://graph.threads.net/v1.0"
MAX_TEXT = 500


class ThreadsError(FacebookError):
    pass


class ThreadsPublisher:
    def __init__(self, user_id, access_token, base=THREADS_BASE, timeout=60,
                 status_attempts=10, status_delay=5, opener=None):
        if not user_id or not access_token:
            raise ThreadsError("Threads: user id o token mancanti")
        self.user_id = user_id
        self.token = access_token
        self.base = base
        self.timeout = timeout
        self.status_attempts = status_attempts
        self.status_delay = status_delay
        self.opener = opener or urllib.request.urlopen

    def publish(self, text, image_url=None):
        """Restituisce l'id del post pubblicato su Threads."""
        if len(text) > MAX_TEXT:
            raise ThreadsError(f"Threads: testo di {len(text)} caratteri, il massimo è {MAX_TEXT}")
        fields = {"media_type": "IMAGE" if image_url else "TEXT", "text": text}
        if image_url:
            fields["image_url"] = image_url
        return self._create_and_publish(fields)

    def first_comment(self, post_id, message):
        return self._create_and_publish({"media_type": "TEXT", "text": message[:MAX_TEXT],
                                         "reply_to_id": post_id})

    def _create_and_publish(self, fields):
        creation = self._request("POST", f"{self.user_id}/threads", fields).get("id")
        if not creation:
            raise ThreadsError("Threads: container senza id")
        self._wait_ready(creation)
        post_id = self._request("POST", f"{self.user_id}/threads_publish",
                                {"creation_id": creation}).get("id")
        if not post_id:
            raise ThreadsError("Threads: pubblicazione senza id")
        return post_id

    def _wait_ready(self, creation_id):
        for _ in range(self.status_attempts):
            data = self._request("GET", creation_id, {"fields": "status,error_message"})
            status = data.get("status")
            if status in ("FINISHED", "PUBLISHED"):
                return
            if status in ("ERROR", "EXPIRED"):
                raise ThreadsError(f"Threads: container {status} {data.get('error_message', '')}".strip())
            time.sleep(self.status_delay)
        raise ThreadsError("Threads: elaborazione non terminata in tempo")

    def _request(self, method, path, fields):
        params = dict(fields, access_token=self.token)
        url = f"{self.base}/{path}"
        data = None
        if method == "GET":
            url = f"{url}?{urllib.parse.urlencode(params)}"
        else:
            data = urllib.parse.urlencode(params).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        try:
            with self.opener(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise ThreadsError(f"Threads HTTP {exc.code}: {body[:300]}") from exc
        except urllib.error.URLError as exc:
            raise ThreadsError(f"Threads: rete non raggiungibile ({exc.reason})", retryable=True) from exc
