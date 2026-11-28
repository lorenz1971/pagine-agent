"""Lettura del file pubblicazioni.json dalla cartella Drive «Pubblicazioni».

Il file è generato a mano dall'artefatto «Pubblicazioni Lorenzo» (vedi Skills Claudia).
La home lo legge con cache di qualche minuto; in caso di errore usa l'ultima copia valida.
"""
import json
import time


class PubblicazioniSource:
    def __init__(self, service, file_id, ttl_seconds=300, clock=time.monotonic):
        self.service = service
        self.file_id = file_id
        self.ttl = ttl_seconds
        self.clock = clock
        self._cached = None
        self._cached_at = None

    def _download(self):
        raw = self.service.files().get_media(fileId=self.file_id).execute()
        return json.loads(raw.decode("utf-8-sig"))

    def get(self):
        now = self.clock()
        if self._cached_at is not None and now - self._cached_at < self.ttl:
            return self._cached
        try:
            self._cached = self._download()
            self._cached_at = now
        except Exception:  # rete o file mancante: resta l'ultima copia valida
            pass
        return self._cached
