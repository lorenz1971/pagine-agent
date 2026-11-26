"""Inserisce il tag XMP DigitalSourceType (contenuto generato da IA) in una copia
del file, cosi' Facebook mostra l'etichetta "Info IA". L'originale non viene toccato.
Formati: JPEG (segmento APP1), PNG (chunk iTXt), MP4/MOV (box uuid).
"""
import os
import struct
import tempfile
import zlib

XMP_EXT_HEADER = b"http://ns.adobe.com/xap/1.0/\x00"
PNG_XMP_KEYWORD = b"XML:com.adobe.xmp"
MP4_XMP_UUID = bytes.fromhex("BE7ACFCB97A942E89C71999491E3AFAC")
DIGITAL_SOURCE_TYPE = "http://cv.iptc.org/newscodes/digitalsourcetype/trainedAlgorithmicMedia"

_XMP_PACKET = (
    '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>'
    '<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="pagine-agent">'
    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    '<rdf:Description rdf:about="" '
    'xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/" '
    f'Iptc4xmpExt:DigitalSourceType="{DIGITAL_SOURCE_TYPE}"/>'
    '</rdf:RDF></x:xmpmeta><?xpacket end="w"?>'
).encode("utf-8")


def with_ai_disclosure(path):
    """Restituisce il percorso di una copia taggata (file temporaneo da eliminare),
    oppure il percorso originale se il formato non e' gestito."""
    suffix = os.path.splitext(path)[1].lower()
    with open(path, "rb") as handle:
        data = handle.read()
    if suffix in (".jpg", ".jpeg"):
        tagged = _tag_jpeg(data)
    elif suffix == ".png":
        tagged = _tag_png(data)
    elif suffix in (".mp4", ".mov"):
        tagged = _tag_mp4(data)
    else:
        return path
    if tagged is None:
        return path
    fd, tmp_name = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as handle:
        handle.write(tagged)
    return tmp_name


def _tag_jpeg(data):
    if not data.startswith(b"\xff\xd8"):
        return None
    packet = XMP_EXT_HEADER + _XMP_PACKET
    segment = b"\xff\xe1" + struct.pack(">H", len(packet) + 2) + packet
    return data[:2] + segment + data[2:]


def _tag_png(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    payload = PNG_XMP_KEYWORD + b"\x00" + b"\x00\x00\x00" + _XMP_PACKET
    chunk = (struct.pack(">I", len(payload)) + b"iTXt" + payload
             + struct.pack(">I", zlib.crc32(b"iTXt" + payload) & 0xFFFFFFFF))
    iend = data.rfind(b"IEND")
    if iend < 0:
        return None
    return data[:iend - 4] + chunk + data[iend - 4:]


def _tag_mp4(data):
    if len(data) < 8 or data[4:8] not in (b"ftyp", b"moov", b"free", b"wide"):
        return None
    box = struct.pack(">I", 8 + 16 + len(_XMP_PACKET)) + b"uuid" + MP4_XMP_UUID + _XMP_PACKET
    return data + box
