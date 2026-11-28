"""Lettura del registro CSV (reg<anno>.csv), separatore ';', UTF-8 con BOM.

Solo lettura: lo stato di pubblicazione non torna nel CSV ma in state/<TAG>.json,
cosi' la copia del registro su Drive resta una fonte unica e non si sovrascrive.
"""
import csv
import io
from dataclasses import dataclass, field
from datetime import datetime

VALID_TYPES = {"post": "Post", "video": "Video", "testo": "Testo"}
APPROVED_VALUES = {"sì", "si", "s", "yes", "y", "1", "x"}
REQUIRED_COLUMNS = ("GIORNO", "TIPO", "ORA")


class RegistryError(Exception):
    pass


@dataclass
class Row:
    index: int
    data: dict = field(default_factory=dict)

    def get(self, key):
        return str(self.data.get(key, "")).strip()

    @property
    def day(self):
        return int(self.get("GIORNO"))

    @property
    def kind(self):
        return VALID_TYPES.get(self.get("TIPO").lower(), "")

    @property
    def publish_time(self):
        try:
            return datetime.strptime(self.get("ORA"), "%H:%M").time()
        except ValueError:
            return None

    @property
    def status(self):
        """STATO scritto dall'agent locale (published, failed, skipped...). Vuoto se assente."""
        return self.get("STATO").lower()

    @property
    def approved(self):
        return self.get("APPROVATO").lower() in APPROVED_VALUES

    @property
    def hashtags(self):
        return self.get("HASHTAGS")

    @property
    def media(self):
        return self.get("MEDIA")

    @property
    def text(self):
        return self.get("TESTO")

    @property
    def platforms(self):
        """Piattaforme della riga: PIATTAFORME vuota = facebook; «facebook,instagram» = entrambe.
        Valori sconosciuti restano nell'elenco e vengono scartati dal runner."""
        raw = self.get("PIATTAFORME").lower()
        if not raw:
            return ["facebook"]
        return [name.strip() for name in raw.split(",") if name.strip()]

    @property
    def first_comment(self):
        return self.get("LINK NEL PRIMO COMMENTO")


def read_csv(text):
    """Restituisce (intestazione, righe). Le righe vuote sono ignorate."""
    # StringIO (non splitlines): i campi quotati possono contenere a capo
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=";")
    try:
        header = [name.strip().upper() for name in next(reader)]
    except StopIteration:
        raise RegistryError("Registro vuoto")
    missing = [name for name in REQUIRED_COLUMNS if name not in header]
    if missing:
        raise RegistryError(f"Colonne mancanti: {', '.join(missing)}")
    rows = []
    for line in reader:
        if not any(cell.strip() for cell in line):
            continue
        # indice sulle sole righe non vuote: resta stabile dopo una riscrittura del CSV
        data = {name: (line[i] if i < len(line) else "") for i, name in enumerate(header)}
        rows.append(Row(index=len(rows) + 1, data=data))
    return header, rows


def parse_registry(text):
    """Solo le righe (vedi read_csv)."""
    return read_csv(text)[1]


def write_csv(header, rows):
    """Testo CSV con la stessa intestazione; i campi con ';', virgolette o a capo sono quotati."""
    def cell(value):
        value = str(value)
        if any(ch in value for ch in ';"\r\n'):
            return '"' + value.replace('"', '""') + '"'
        return value
    lines = [";".join(header)]
    for row in rows:
        lines.append(";".join(cell(row.data.get(name, "")) for name in header))
    return "\r\n".join(lines) + "\r\n"


def occurrences(rows):
    """Numero d'ordine (0, 1, 2...) di ogni riga tra quelle dello stesso giorno e tipo."""
    counter = {}
    result = {}
    for row in rows:
        key = (row.day, row.kind)
        result[row.index] = counter.get(key, 0)
        counter[key] = counter.get(key, 0) + 1
    return result
