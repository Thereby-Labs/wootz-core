"""Reproduce the Wootz Core source release from the reviewed file list."""

from hashlib import sha256
import io
import tarfile


def checksums(files):
    return "".join(f"{sha256(data).hexdigest()}  {name}\n"
                   for name, data in sorted(files.items())).encode("ascii")


def archive_from(files, expected):
    if "SHA256SUMS" in files or checksums(files) != expected:
        raise ValueError("unexpected source files or SHA256SUMS")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as stream:
        for name, data in sorted({**files, "SHA256SUMS": expected}.items()):
            item = tarfile.TarInfo(name)
            item.size = len(data)
            stream.addfile(item, io.BytesIO(data))
    return buffer.getvalue()
