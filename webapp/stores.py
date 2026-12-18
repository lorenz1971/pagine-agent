"""Accesso a registro (Google Drive) e stato (repository GitHub) per la web app.

- Registro: reg<anno>.csv nella cartella Drive della pagina. Scrittura con
  controllo md5: se il file e' cambiato dopo la lettura, la scrittura viene rifiutata.
- Stato: state/<TAG>.json nel repository. Scrittura con sha: stessa protezione.
"""
import base64
import io
import json
import urllib.error
import urllib.request

from pagine_agent.registry import read_csv, write_csv


class ConflictError(Exception):
    """Il file e' stato modificato da un altro processo: ricaricare e riprovare."""


class DriveRegistry:
    def __init__(self, service, folder_id, file_name):
        self.service = service
        self.folder_id = folder_id
        self.file_name = file_name
        self._file_id = None

    def _find_id(self):
        if self._file_id is None:
            resp = self.service.files().list(
                q=f"'{self.folder_id}' in parents and name = '{self.file_name}' and trashed = false",
                fields="files(id, name)").execute()
            files = resp.get("files", [])
            if not files:
                raise FileNotFoundError(f"{self.file_name} non trovato su Drive")
            self._file_id = files[0]["id"]
        return self._file_id

    def _meta(self):
        return self.service.files().get(fileId=self._find_id(), fields="md5Checksum").execute()

    def load(self):
        """Restituisce (testo, md5) del registro."""
        from googleapiclient.http import MediaIoBaseDownload
        request = self.service.files().get_media(fileId=self._find_id())
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        text = buf.getvalue().decode("utf-8-sig")
        return text, self._meta().get("md5Checksum")

    def save(self, text, expected_md5):
        from googleapiclient.http import MediaIoBaseUpload
        if self._meta().get("md5Checksum") != expected_md5:
            raise ConflictError("Il registro su Drive e' cambiato nel frattempo: ricarica la pagina")
        media = MediaIoBaseUpload(io.BytesIO(text.encode("utf-8-sig")), mimetype="text/csv")
        self.service.files().update(fileId=self._find_id(), media_body=media).execute()


class GitHubState:
    def __init__(self, token, repo, branch="main", api="https://api.github.com"):
        self.token = token
        self.repo = repo
        self.branch = branch
        self.api = api

    def _request(self, method, path, payload=None):
        url = f"{self.api}/repos/{self.repo}/contents/{path}"
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "pagine-agent-webapp",
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(request, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise ConflictError("Lo stato e' cambiato nel frattempo: ricarica la pagina") from exc
            raise

    def load(self, tag):
        """Restituisce (dizionario di stato, sha). Dizionario vuoto se il file non esiste."""
        try:
            data = self._request("GET", f"state/{tag}.json?ref={self.branch}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}, None
            raise
        text = base64.b64decode(data["content"]).decode("utf-8")
        return json.loads(text or "{}"), data["sha"]

    def save(self, tag, state, sha, message):
        content = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        payload = {"message": message, "branch": self.branch,
                   "content": base64.b64encode(content.encode("utf-8")).decode("ascii")}
        if sha:
            payload["sha"] = sha
        self._request("PUT", f"state/{tag}.json", payload)


class RoutedState:
    """Stato per pagina: le pagine con "state_repo" in config leggono e scrivono lo stato
    nel repository del loro agente (es. SdV di Roberta), le altre nel repository comune."""

    def __init__(self, default, per_tag=None):
        self.default = default
        self.per_tag = dict(per_tag or {})

    def _store(self, tag):
        return self.per_tag.get(tag, self.default)

    def load(self, tag):
        return self._store(tag).load(tag)

    def save(self, tag, state, sha, message):
        return self._store(tag).save(tag, state, sha, message)


class DriveMedia:
    """Cartelle Images/Video della pagina su Drive: elenco dei file e download."""

    def __init__(self, service, folder_id):
        self.service = service
        self.folder_id = folder_id
        self._subfolders = {}

    def _subfolder_id(self, name):
        if name not in self._subfolders:
            resp = self.service.files().list(
                q=(f"'{self.folder_id}' in parents and name = '{name}' and trashed = false "
                   "and mimeType = 'application/vnd.google-apps.folder'"),
                fields="files(id)").execute()
            files = resp.get("files", [])
            self._subfolders[name] = files[0]["id"] if files else None
        return self._subfolders[name]

    def list(self, folder):
        """{nome: (id, mimeType)} dei file della sottocartella. Vuoto se la cartella manca."""
        sub = self._subfolder_id(folder)
        if not sub:
            return {}
        resp = self.service.files().list(
            q=f"'{sub}' in parents and trashed = false",
            fields="files(id, name, mimeType)", pageSize=1000).execute()
        return {f["name"]: (f["id"], f["mimeType"]) for f in resp.get("files", [])}

    def download(self, file_id):
        """Contenuto del file in memoria. Adatto alle immagini e ai video di dimensione normale."""
        from googleapiclient.http import MediaIoBaseDownload
        request = self.service.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()


    def upload(self, folder, name, data, mime):
        """Crea il file nella sottocartella (la crea se manca)."""
        from googleapiclient.http import MediaIoBaseUpload
        sub = self._subfolder_id(folder)
        if not sub:
            meta = {"name": folder, "mimeType": "application/vnd.google-apps.folder",
                    "parents": [self.folder_id]}
            sub = self.service.files().create(body=meta, fields="id").execute()["id"]
            self._subfolders[folder] = sub
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
        self.service.files().create(body={"name": name, "parents": [sub]},
                                    media_body=media, fields="id").execute()


def drive_service(service_account_json):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    info = json.loads(service_account_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


__all__ = ["DriveRegistry", "GitHubState", "ConflictError", "drive_service", "read_csv", "write_csv"]
