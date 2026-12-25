"""The folder of the files brain keeps: one file for each content, named by its
SHA-256. A file is written aside in the same folder and renamed when it is
whole. Which record a content belongs to is in the database (held_file)."""

import hashlib
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

CHUNK = 64 * 1024
# The slowest a client may send or take a file, in bytes a second on average, after a first minute.
SLOWEST = 50_000
GRACE = 60
HALF = "half-"  # what the name of an upload still under way starts with
SHA256 = re.compile(r"[0-9a-f]{64}")
UNKNOWN = "application/octet-stream"
# The types a browser may show. Neither SVG nor HTML is among them: both can run scripts.
SHOWN = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF87a", "image/gif"),
         (b"GIF89a", "image/gif"), (b"ID3", "audio/mpeg"), (b"\xff\xfb", "audio/mpeg"), (b"\xff\xf3", "audio/mpeg"),
         (b"\xff\xf2", "audio/mpeg"), (b"OggS", "audio/ogg"), (b"fLaC", "audio/flac"))
RIFF = {b"WEBP": "image/webp", b"WAVE": "audio/wav"}
# The brand of an ISO media file, which is its bytes 8 to 12.
BRANDS = {b"avif": "image/avif", b"heic": "image/heic", b"heix": "image/heic", b"mif1": "image/heic",
          b"M4A ": "audio/mp4", b"qt  ": "video/quicktime",
          **dict.fromkeys((b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V "),
                          "video/mp4")}


def media_type(head):
    """The type of a file that starts with HEAD (64 bytes will do), if a browser may show it, or else UNKNOWN."""
    if head[:4] == b"RIFF":
        return RIFF.get(head[8:12], UNKNOWN)
    if head[4:8] == b"ftyp":
        return BRANDS.get(head[8:12], UNKNOWN)
    if head[:4] == b"\x1a\x45\xdf\xa3" and b"webm" in head:
        return "video/webm"
    return next((kind for start, kind in SHOWN if head.startswith(start)), UNKNOWN)


def too_slow(started, done):
    return done < (time.monotonic() - started - GRACE) * SLOWEST


class Store:
    def __init__(self, settings):
        self.directory = Path(settings["directory"])
        self.file_bytes, self.total_bytes = settings["fileBytes"], settings["totalBytes"]
        self.lock, self.running = Lock(), 0
        if not os.access(self.directory, os.W_OK | os.X_OK):
            raise SystemExit(f"files: {self.directory} is not a folder the service can write to")
        # Uploads that a crash broke off. Only one service uses the folder.
        for half in self.directory.glob(HALF + "*"):
            half.unlink()

    @contextmanager
    def half(self):
        """A new file to write an upload to. It is gone afterwards, unless keep() gave it its name."""
        path = self.directory / f"{HALF}{uuid.uuid4().hex}"
        try:
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                yield file, path
        finally:
            path.unlink(missing_ok=True)

    def keep(self, path, sha256):
        """Put a whole file in its place. One of the same content is replaced, so
        that an upload does the same work, and takes as long, either way."""
        os.replace(path, self.directory / sha256)
        folder = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def open(self, sha256, size):
        """The file of a content, or None if it is missing or not as long as it was."""
        try:
            file = open(self.directory / sha256, "rb")
        except FileNotFoundError:
            return None
        if os.fstat(file.fileno()).st_size == size:
            return file
        file.close()
        return None


def check(directory, rows):
    """What is wrong in the folder by the ROWS of held_file, a line each, and what was counted. It changes nothing."""
    faults = []
    kept = {entry.name for entry in os.scandir(directory) if SHA256.fullmatch(entry.name)}
    named = {row["sha256"] for row in rows}
    for row in rows:
        if row["sha256"] not in kept:
            faults.append(f"record {row['node_id']}: its file {row['sha256']} is missing")
    for name in sorted(kept):
        try:
            with open(Path(directory) / name, "rb") as file:
                found = hashlib.file_digest(file, "sha256").hexdigest()
        except OSError as error:
            found = f"none, for it cannot be read ({error.strerror})"
        if found != name:
            of = ", ".join(str(row["node_id"]) for row in rows if row["sha256"] == name) or "none"
            faults.append(f"file {name}: its checksum is {found}; records: {of}")
    return faults, f"{len(rows)} records, {len(kept)} files, {len(kept - named)} of them named by no record"
