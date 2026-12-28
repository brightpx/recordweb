"""Passphrase-encrypted bundle archives (PBKDF2 + Fernet).

Format: b"RWENC1" || salt(16) || Fernet(zip-of-bundle-dir)
The bundle on disk stays plain (local tool); encryption is for sharing /
archiving a single recording without leaking its tokens in plaintext.
"""
import base64
import hashlib
import io
import zipfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

MAGIC = b"RWENC1"
_ITERATIONS = 200_000


def _key(passphrase: str, salt: bytes) -> bytes:
    raw = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, _ITERATIONS, dklen=32)
    return base64.urlsafe_b64encode(raw)


def encrypt_bundle(bundle_root, out_path, passphrase: str) -> Path:
    root = Path(bundle_root)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.name != "STOP":
                z.write(p, f"{root.name}/{p.relative_to(root)}")
    salt = __import__("os").urandom(16)
    token = Fernet(_key(passphrase, salt)).encrypt(buf.getvalue())
    out = Path(out_path)
    out.write_bytes(MAGIC + salt + token)
    return out


def decrypt_bundle(enc_path, out_root, passphrase: str) -> Path:
    data = Path(enc_path).read_bytes()
    if not data.startswith(MAGIC):
        raise ValueError("not a RecordWeb encrypted bundle (bad magic)")
    salt = data[len(MAGIC):len(MAGIC) + 16]
    token = data[len(MAGIC) + 16:]
    try:
        plain = Fernet(_key(passphrase, salt)).decrypt(token)
    except InvalidToken as e:
        raise ValueError("wrong passphrase or corrupted archive") from e
    dest_parent = Path(out_root)
    dest_parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(plain)) as z:
        for name in z.namelist():
            target = (dest_parent / name).resolve()
            if dest_parent.resolve() not in target.parents:
                raise ValueError(f"unsafe path in archive: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(name))
    tops = {n.split("/")[0] for n in z.namelist()}
    return dest_parent / next(iter(tops)) if len(tops) == 1 else dest_parent
