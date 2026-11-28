"""Sorgente su Google Drive (service account), usata da GitHub Actions.

Struttura attesa nella cartella di pagina su Drive:
  reg2026.csv
  Images/  Video/  Text/
I file vengono scaricati solo quando servono (per i post del momento).
"""
import io
import json
import os

from .media import MediaError

FOLDER_MIME = "application/vnd.google-apps.folder"


class DriveSource:
    def __init__(self, folder_id, service_account_json, cache_dir):
        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        info = json.loads(service_account_json)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.readonly"])
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)
        self.folder_id = folder_id
        self.cache_dir = cache_dir
        self._subfolders = {}
        self._listing = {}
        os.makedirs(cache_dir, exist_ok=True)

    def _children(self, parent_id):
        files, token = [], None
        while True:
            resp = self.service.files().list(
                q=f"'{parent_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, name, mimeType)",
                pageSize=1000, pageToken=token).execute()
            files.extend(resp.get("files", []))
            token = resp.get("nextPageToken")
            if not token:
                return files

    def _subfolder_id(self, name):
        if name not in self._subfolders:
            for item in self._children(self.folder_id):
                if item["name"] == name and item["mimeType"] == FOLDER_MIME:
                    self._subfolders[name] = item["id"]
                    break
            else:
                self._subfolders[name] = None
        return self._subfolders[name]

    def csv_text(self, name):
        """Contenuto del registro (es. reg2026.csv) letto dalla cartella di pagina."""
        for item in self._children(self.folder_id):
            if item["name"] == name:
                return self._download(item["id"]).decode("utf-8-sig")
        raise MediaError(f"{name} non trovato nella cartella Drive della pagina")

    def list(self, folder):
        """Nomi dei file nella sottocartella (Images, Video, Text). Vuoto se assente."""
        if folder not in self._listing:
            sub = self._subfolder_id(folder)
            files = {}
            if sub:
                for item in self._children(sub):
                    if item["mimeType"] != FOLDER_MIME:
                        files[item["name"]] = item["id"]
            self._listing[folder] = files
        return {name: name for name in self._listing[folder]}

    def local_path(self, folder, name):
        file_id = self._listing[folder][name]
        target = os.path.join(self.cache_dir, folder, name)
        if not os.path.exists(target):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as handle:
                handle.write(self._download(file_id))
        return target

    def public_url(self, folder, name):
        """URL di download diretto, leggibile da Instagram (la cartella deve essere pubblica)."""
        self.list(folder)
        file_id = self._listing[folder].get(name)
        if not file_id:
            raise MediaError(f"{name} non trovato in {folder}")
        return f"https://drive.google.com/uc?export=download&id={file_id}"

    def read_text(self, folder, name):
        with open(self.local_path(folder, name), encoding="utf-8") as handle:
            return handle.read().strip()

    def _download(self, file_id):
        from googleapiclient.http import MediaIoBaseDownload

        request = self.service.files().get_media(fileId=file_id)
        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buffer.getvalue()
