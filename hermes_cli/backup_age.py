"""Standard age encryption for selected profile ZIP archives."""

from contextlib import contextmanager
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile


def _age() -> str:
    # Don't let Windows implicitly launch a binary from the current project directory.
    name = "age.exe" if os.name == "nt" else "age"
    for directory in os.get_exec_path():
        if Path(directory).is_absolute():
            executable = shutil.which(str(Path(directory) / name))
            if executable:
                return executable
    raise OSError("Install the age CLI and make it available on PATH to use encrypted backups.")


@contextmanager
def encrypting_stream(staged: Path, recipient: str):
    # Limit this interface to native X25519 public keys. age checks the Bech32 checksum.
    if not re.fullmatch(r"age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}", recipient):
        raise ValueError("Expected a native X25519 age public recipient key.")
    with staged.open("wb") as ciphertext:
        process = subprocess.Popen([_age(), "--encrypt", "--recipient", recipient],
                                   stdin=subprocess.PIPE, stdout=ciphertext)
        try:
            yield process.stdin
            process.stdin.close()
            if process.wait() != 0:
                raise OSError("age failed to encrypt the backup.")
        finally:
            if process.poll() is None:
                process.kill()
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            finally:
                process.wait()


@contextmanager
def decrypted_archive(source: Path, identity: Path):
    if not identity.is_file():
        raise OSError("The requested age identity file was not found.")
    # age authenticates the entire stream before this file is handed to the ZIP importer.
    with source.open("rb") as ciphertext, tempfile.TemporaryFile() as plaintext:
        result = subprocess.run([_age(), "--decrypt", "--identity", str(identity)],
                                stdin=ciphertext, stdout=plaintext)
        if result.returncode:
            raise OSError("age could not decrypt and authenticate the backup with this identity.")
        plaintext.seek(0)
        yield plaintext
