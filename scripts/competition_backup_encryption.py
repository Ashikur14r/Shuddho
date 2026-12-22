"""Authenticated encryption of the bounded, already-verified competition archive."""
import argparse
import getpass
import os
from pathlib import Path
import stat
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"SHUDDHO-BACKUP-V1\x00"
LIMIT = 128 * 1024 * 1024


class ArchiveError(RuntimeError):
    pass


def _key(secret, salt):
    if len(secret) < 32:
        raise ArchiveError("Use a strong random passphrase of at least 32 characters.")
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(secret.encode("utf-8"))


def _read(path, maximum):
    with path.open("rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ArchiveError("Archive input is not a bounded regular file.")
        data = f.read(maximum + 1)
    if len(data) > maximum:
        raise ArchiveError("Archive input is too large for this competition workflow.")
    return data


def _write(path, data):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        raise ArchiveError("Use a fresh private output file.") from None
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise ArchiveError("Could not complete private archive output.") from None


def encrypt(source: Path, destination: Path, secret: str):
    salt = os.urandom(16)
    nonce = os.urandom(12)
    header = MAGIC + salt + nonce
    data = _read(source, LIMIT)
    _write(destination, header + AESGCM(_key(secret, salt)).encrypt(nonce, data, header))


def decrypt(source: Path, destination: Path, secret: str):
    size = len(MAGIC) + 28
    data = _read(source, LIMIT + size + 16)
    if len(data) < size + 16 or not data.startswith(MAGIC):
        raise ArchiveError("Invalid archive format.")
    header = data[:size]
    salt = header[len(MAGIC):len(MAGIC)+16]
    nonce = header[-12:]
    try:
        plain = AESGCM(_key(secret, salt)).decrypt(nonce, data[size:], header)
    except InvalidTag:
        raise ArchiveError("Archive authentication failed.") from None
    _write(destination, plain)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("encrypt","decrypt"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args=parser.parse_args()
    secret=os.environ.get("BACKUP_PASSPHRASE")
    if secret is None:
        if not sys.stdin.isatty():
            raise SystemExit("Configure BACKUP_PASSPHRASE securely.")
        secret=getpass.getpass("Backup passphrase: ")
    try:
        (encrypt if args.mode=="encrypt" else decrypt)(args.source,args.destination,secret)
    except Exception as error:
        raise SystemExit(f"Backup archive operation failed ({type(error).__name__}).") from None


if __name__ == "__main__":
    main()
