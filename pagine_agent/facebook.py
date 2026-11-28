"""Connettore Facebook Graph API (pubblicazione su Pagina).

Porting essenziale del connettore del motore v2: testo, foto (allegate al
post), video singolo, primo commento. Nessuna gestione licenze o engagement.
"""
import json
import mimetypes
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .ai_label import with_ai_disclosure


class FacebookError(Exception):
    def __init__(self, message, response=None, retryable=False):
        super().__init__(message)
        self.response = response
        self.retryable = retryable


class FacebookPage:
    def __init__(self, page_id, access_token, graph_version="v21.0", ai_label=True,
                 timeout=60, max_retries=3):
        if not page_id or not access_token:
            raise FacebookError("page_id o token mancanti")
        self.page_id = page_id
        self.token = access_token
        self.base = f"https://graph.facebook.com/{graph_version}"
        self.ai_label = ai_label
        self.timeout = timeout
        self.max_retries = max(1, max_retries)

    # ---- pubblicazione -------------------------------------------------
    def publish(self, text, images=(), video=None, ai_label=False):
        """Restituisce l'id del post sul feed. images e video sono percorsi locali."""
        if video:
            return self._upload_video(video, text, ai_label=ai_label)
        media_ids = [self._upload_photo(path, ai_label=ai_label) for path in images]
        fields = {"message": text}
        if media_ids:
            fields["attached_media"] = json.dumps([{"media_fbid": m} for m in media_ids])
        response = self._post(f"{self.page_id}/feed", fields)
        post_id = response.get("id")
        if not post_id:
            raise FacebookError("Risposta senza id per il post", response=response)
        return post_id

    def first_comment(self, post_id, message):
        response = self._post(f"{post_id}/comments", {"message": message})
        return response.get("id")

    # ---- interni -------------------------------------------------------
    def _upload_photo(self, path, ai_label=False):
        response = self._post(f"{self.page_id}/photos", {"published": "false"},
                              file_field="source", file_path=path, ai_label=ai_label)
        photo_id = response.get("id")
        if not photo_id:
            raise FacebookError("Upload foto senza id", response=response)
        return photo_id

    def _upload_video(self, path, description, ai_label=False):
        response = self._post(f"{self.page_id}/videos", {"description": description},
                              file_field="source", file_path=path, ai_label=ai_label)
        video_id = response.get("id")
        if not video_id:
            raise FacebookError("Upload video senza id", response=response)
        # l'id del video non e' quello del post: lo cerchiamo nel feed
        return self._resolve_video_post(video_id) or video_id

    def _resolve_video_post(self, video_id, attempts=15, delay=8):
        for _ in range(attempts):
            data = self._get(f"{self.page_id}/feed", {"fields": "id,attachments{type,target{id}}", "limit": 10})
            for post in data.get("data", []):
                for attachment in (post.get("attachments") or {}).get("data", []):
                    if str((attachment.get("target") or {}).get("id")) == str(video_id):
                        return post["id"]
            time.sleep(delay)
        return None

    def _post(self, endpoint, fields, file_field=None, file_path=None, ai_label=False):
        url = f"{self.base}/{endpoint.lstrip('/')}"
        headers = {"User-Agent": "pagine-agent/1.0"}
        fields = {**fields, "access_token": self.token}
        tmp_path = None
        if file_path:
            upload = file_path
            if ai_label:
                tagged = with_ai_disclosure(file_path)
                if tagged != file_path:
                    tmp_path = tagged
                    upload = tagged
            try:
                body, content_type = _multipart(fields, file_field, upload)
            finally:
                if tmp_path:
                    os.unlink(tmp_path)
            headers["Content-Type"] = content_type
        else:
            body = urllib.parse.urlencode(fields).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        return self._send(urllib.request.Request(url, data=body, headers=headers, method="POST"))

    def _get(self, endpoint, params):
        query = urllib.parse.urlencode({**params, "access_token": self.token})
        url = f"{self.base}/{endpoint.lstrip('/')}?{query}"
        return self._send(urllib.request.Request(url, headers={"User-Agent": "pagine-agent/1.0"}))

    def _send(self, request):
        last = None
        for attempt in range(1, self.max_retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                retryable = exc.code == 429 or exc.code >= 500
                last = FacebookError(f"Facebook API {exc.code}: {_scrub(raw, self.token)}",
                                     response=_json_or_text(raw), retryable=retryable)
            except (urllib.error.URLError, TimeoutError) as exc:
                last = FacebookError(f"Richiesta Facebook fallita: {exc}", retryable=True)
            if not last.retryable or attempt == self.max_retries:
                break
            time.sleep(min(2 ** (attempt - 1), 10))
        raise last


def _multipart(fields, file_field, file_path):
    boundary = f"----pagine-agent-{uuid.uuid4().hex}"
    body = bytearray()
    for name, value in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        body += str(value).encode("utf-8") + b"\r\n"
    name = os.path.basename(file_path)
    content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="{file_field}"; filename="{name}"\r\n'.encode()
    body += f"Content-Type: {content_type}\r\n\r\n".encode()
    with open(file_path, "rb") as handle:
        body += handle.read()
    body += f"\r\n--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _json_or_text(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def _scrub(text, secret):
    return text.replace(secret, "***") if secret else text
