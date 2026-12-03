"""Encrypted-at-rest storage for the reports CSV.

The whole CSV is stored as one Fernet token (AES-128-CBC + HMAC-SHA256).
Plaintext only ever exists in memory; it is never written to disk.

Generate a key once and put it in .env as CSV_ENCRYPTION_KEY:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Losing the key means losing the data. Keep a copy somewhere safe.
"""
import csv
import fcntl
import io
import os
from contextlib import contextmanager

from cryptography.fernet import Fernet, InvalidToken


class EncryptedCSV:
    def __init__(self, path, headers, key):
        if not key:
            raise RuntimeError(
                "CSV_ENCRYPTION_KEY is not set. Generate one with:\n"
                '  python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )
        try:
            self._fernet = Fernet(key.encode() if isinstance(key, str) else key)
        except (ValueError, TypeError) as e:
            raise RuntimeError(f"CSV_ENCRYPTION_KEY is not a valid Fernet key: {e}")
        self.path = path
        self.headers = list(headers)
        self._lock_path = path + ".lock"

    @contextmanager
    def _locked(self):
        """Exclusive file lock so concurrent gunicorn workers don't overwrite each other."""
        with open(self._lock_path, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _read_unlocked(self):
        if not os.path.exists(self.path) or os.path.getsize(self.path) == 0:
            return ""
        with open(self.path, "rb") as f:
            token = f.read()
        try:
            return self._fernet.decrypt(token).decode("utf-8-sig")
        except InvalidToken:
            raise RuntimeError(
                f"Cannot decrypt {self.path}: wrong CSV_ENCRYPTION_KEY or the file is corrupted."
            )

    def _write_unlocked(self, text):
        token = self._fernet.encrypt(text.encode("utf-8"))
        tmp = self.path + ".tmp"
        # Write to a temp file then atomically replace, so a crash never leaves a half-written file
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(token)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def ensure_exists(self):
        with self._locked():
            if not self._read_unlocked():
                self._write_unlocked(self._rows_to_text([self.headers]))

    def read_text(self):
        """Decrypted CSV content as a string."""
        with self._locked():
            return self._read_unlocked()

    def append_row(self, row):
        with self._locked():
            text = self._read_unlocked()
            if not text.strip():
                text = self._rows_to_text([self.headers])
            if not text.endswith("\n"):
                text += "\r\n"
            self._write_unlocked(text + self._rows_to_text([row]))

    def migrate_plaintext(self, plaintext_path):
        """Encrypt an existing plaintext CSV into this store, then delete the plaintext file.

        Only runs when the encrypted file does not exist yet. The plaintext file is
        deleted only after the encrypted copy has been read back and verified.
        """
        if not os.path.exists(plaintext_path) or os.path.exists(self.path):
            return False
        with open(plaintext_path, "r", encoding="utf-8-sig", newline="") as f:
            text = f.read()
        with self._locked():
            self._write_unlocked(text)
            if self._read_unlocked() != text:
                raise RuntimeError("Migration check failed; plaintext file left in place.")
        os.remove(plaintext_path)
        return True

    @staticmethod
    def _rows_to_text(rows):
        buf = io.StringIO()
        csv.writer(buf).writerows(rows)
        return buf.getvalue()


if __name__ == "__main__":
    # Export the decrypted CSV, e.g.:  python encrypted_csv.py > export.csv
    # (the export is plaintext again: handle it carefully and delete it when done)
    import sys
    from dotenv import load_dotenv

    load_dotenv()
    path = sys.argv[1] if len(sys.argv) > 1 else "reports.csv.enc"
    store = EncryptedCSV(path, [], os.getenv("CSV_ENCRYPTION_KEY"))
    sys.stdout.write(store.read_text())
