"""Risoluzione di testi e media per giorno, come nel motore v2.

Convenzione: NNN.* dove NNN = giorno dell'anno; occorrenze multiple NNNb, NNNc...
Le sorgenti sono astratte: LocalSource per le prove, DriveSource in produzione.
"""
import os
from dataclasses import dataclass

IMAGE_EXT = {".jpg", ".jpeg", ".png"}
VIDEO_EXT = {".mp4", ".mov"}
TEXT_EXT = {".txt", ".md"}


class MediaError(Exception):
    pass


def stem_suffix(occurrence):
    return "" if occurrence <= 0 else chr(ord("a") + min(occurrence, 25))


def _matches(name, stem):
    base, ext = os.path.splitext(name)
    return base == stem or base.endswith("_" + stem)


class LocalSource:
    """Cartelle locali: root/Images, root/Video, root/Text."""

    def __init__(self, root):
        self.root = root

    def list(self, folder):
        """Mappa nome file -> percorso locale. Vuota se la cartella non esiste."""
        path = os.path.join(self.root, folder)
        if not os.path.isdir(path):
            return {}
        return {name: os.path.join(path, name) for name in os.listdir(path)
                if os.path.isfile(os.path.join(path, name))}

    def local_path(self, folder, name):
        return os.path.join(self.root, folder, name)

    def public_url(self, folder, name):
        raise MediaError("URL pubblico disponibile solo con Google Drive")

    def csv_text(self, name):
        with open(os.path.join(self.root, name), encoding="utf-8-sig") as handle:
            return handle.read()

    def read_text(self, folder, name):
        with open(self.local_path(folder, name), encoding="utf-8") as handle:
            return handle.read().strip()


@dataclass
class Asset:
    id: str
    type: str          # IMAGE | VIDEO
    path: str


class MediaResolver:
    def __init__(self, source):
        self.source = source
        self._cache = {}

    def _files(self, folder):
        if folder not in self._cache:
            self._cache[folder] = self.source.list(folder)
        return self._cache[folder]

    def _find(self, folder, day, occurrence, extensions):
        stem = f"{day:03d}{stem_suffix(occurrence)}"
        hits = [name for name in self._files(folder)
                if _matches(name, stem) and os.path.splitext(name)[1].lower() in extensions]
        if len(hits) > 1:
            raise MediaError(f"File multipli per {stem} in {folder}: {sorted(hits)}")
        return hits[0] if hits else None

    def text(self, day, occurrence=0):
        name = self._find("Text", day, occurrence, TEXT_EXT)
        if name is None:
            return None
        return self.source.read_text("Text", name)

    def media(self, day, kind, occurrence=0, media_name=""):
        """kind 'Post' -> Images (IMAGE); kind 'Video' -> Video (VIDEO). None se manca."""
        if kind == "Post":
            folder, extensions, media_type = "Images", IMAGE_EXT, "IMAGE"
        elif kind == "Video":
            folder, extensions, media_type = "Video", VIDEO_EXT, "VIDEO"
        else:
            raise MediaError(f"Tipo senza media: {kind}")
        if media_name:
            name = os.path.basename(media_name.strip())
            if name not in self._files(folder):
                return None
        else:
            name = self._find(folder, day, occurrence, extensions)
            if name is None:
                return None
        return Asset(id=f"{day:03d}{stem_suffix(occurrence)}-{media_type.lower()}",
                     type=media_type, path=self.source.local_path(folder, name))
