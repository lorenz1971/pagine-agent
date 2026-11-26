"""Stato delle pubblicazioni, un file JSON per pagina: state/<TAG>.json.

Chiave: "<giorno>:<tipo>:<occorrenza>". Valori: status (published, failed,
skipped), post_id, error, last_attempt (UTC ISO). Il workflow committa il file
dopo ogni esecuzione che l'ha modificato.
"""
import json
import os


class PageState:
    def __init__(self, path):
        self.path = path
        self.data = {}
        self.dirty = False
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                self.data = json.load(handle)

    def get(self, key):
        return self.data.get(key, {})

    def set(self, key, **fields):
        self.data[key] = {**self.data.get(key, {}), **fields}
        self.dirty = True

    def save(self):
        if not self.dirty:
            return False
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        self.dirty = False
        return True
