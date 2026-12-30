"""Inspect a ThinkRelay wheel in memory, without importing or installing its contents."""

from base64 import urlsafe_b64encode
from hashlib import sha256
import re
import stat
from struct import Struct, error as StructError
import zlib


_LIMIT = 8 * 1024 * 1024
_MAX_FILES = 256
_END = Struct("<4s4H2IH")
_CENTRAL = Struct("<4s6H3I5H2I")
_LOCAL = Struct("<4s5H3I2H")
_ATTRS = {(stat.S_IFREG | mode) << 16 for mode in (0o600, 0o644, 0o664)}
_MODULE = re.compile(r"thinkrelay/[A-Za-z_][A-Za-z_0-9]*\.py")
_NUMBER = r"(?:0|[1-9][0-9]*)"
_VERSION = rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:(?:\.dev|b){_NUMBER})?"
_INFO = re.compile(rf"thinkrelay-({_VERSION})\.dist-info/(METADATA|WHEEL|entry_points\.txt|"
                   r"top_level\.txt|RECORD|licenses/LICENSE)")
# Exact Apache-2.0 text shipped in the release, never an arbitrary nested file.
_APACHE = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
_REQUIRED = {"thinkrelay/__init__.py", "thinkrelay/__main__.py", "thinkrelay/cli.py"}


def _require(condition):
    if not condition:
        raise ValueError


def _inflate(payload, method, size, crc):
    if method == 8:
        stream = zlib.decompressobj(-zlib.MAX_WBITS)
        # Bound actual decompression even when the advertised size is too small.
        payload = stream.decompress(payload, size + 1)
        _require(stream.eof and not stream.unused_data and not stream.unconsumed_tail)
    _require(len(payload) == size and zlib.crc32(payload) == crc)
    return payload


def _unpack(data):
    # Only the single-volume ZIP32 layout produced by the project build is supported.
    # Both the local records and the directory must exactly cover their byte ranges.
    end = len(data) - _END.size
    magic, disk, first, here, count, length, start, comment = _END.unpack_from(data, end)
    _require(magic == b"PK\x05\x06" and disk == first == comment == 0
             and here == count and 0 < count <= _MAX_FILES and start + length == end)
    offset = total = 0
    cursor = start
    files = {}
    names = set()
    version = None
    for _ in range(count):
        central = _CENTRAL.unpack_from(data, cursor)
        (magic, made_by, required, flags, method, _, _, crc, compressed, size,
         name_len, extra, comment, disk, internal, attrs, location) = central
        _require(magic == b"PK\x01\x02" and made_by == 0x0314 and required == 20
                 and method in (0, 8) and 0 < name_len <= 255 and attrs in _ATTRS
                 and flags == extra == comment == disk == internal == 0 and location == offset)
        cursor += _CENTRAL.size
        name = data[cursor:cursor + name_len]
        cursor += name_len
        local = _LOCAL.unpack_from(data, offset)
        _require(local[0] == b"PK\x03\x04" and local[1:-1] == central[2:11] and local[-1] == 0)
        offset += _LOCAL.size
        _require(data[offset:offset + name_len] == name)
        offset += name_len
        total += size
        _require(offset + compressed <= start and cursor <= end and total <= _LIMIT)
        path = name.decode("ascii")
        _require(path.lower() not in names)
        names.add(path.lower())
        if not _MODULE.fullmatch(path):
            match = _INFO.fullmatch(path)
            _require(match and version in (None, match[1]))
            version = match[1]
        content = _inflate(data[offset:offset + compressed], method, size, crc)
        _require(b"\x00" not in content)
        content.decode("utf-8")
        files[path] = content
        offset += compressed
    _require(offset == start and cursor == end and version and _REQUIRED <= files.keys())
    return version, files


def _lines(raw):
    text = raw.decode("utf-8").replace("\r\n", "\n")
    _require("\r" not in text)
    return text


def _headers(raw, required, optional, *, description=False, dynamic_license=False):
    header, _, body = _lines(raw).partition("\n\n")
    _require(len(header) <= 65536 and (description or not body))
    seen = {}
    for line in header.removesuffix("\n").split("\n"):
        name, sep, value = line.partition(": ")
        _require(sep and value and value.isprintable() and value == value.strip())
        _require(name not in seen or (name == "Classifier" and value not in seen[name]))
        _require(name in optional or value in required.get(name, ())
                 or (dynamic_license and name == "Dynamic" and value == "license-file"))
        seen.setdefault(name, set()).add(value)
    _require(required.keys() <= seen.keys())


def _metadata(version, files, prefix):
    # Positive allowlists also exclude dependency headers, folded lines and aliases.
    required = {
        "Metadata-Version": ("2.1", "2.2", "2.3", "2.4"),
        "Name": ("thinkrelay",), "Version": (version,), "Requires-Python": (">=3.12",),
    }
    license_text = files.get(prefix + "licenses/LICENSE")
    if license_text is not None or "b" in version:
        _require(license_text is not None and sha256(license_text).hexdigest() == _APACHE)
        required.update({"Metadata-Version": ("2.4",), "License-Expression": ("Apache-2.0",),
                         "License-File": ("LICENSE",)})
    _headers(files[prefix + "METADATA"], required, {"Summary", "Classifier", "Description-Content-Type"},
             description=True, dynamic_license=license_text is not None)
    _headers(files[prefix + "WHEEL"], {
        "Wheel-Version": ("1.0",), "Root-Is-Purelib": ("true",), "Tag": ("py3-none-any",),
    }, {"Generator"})
    entry = _lines(files[prefix + "entry_points.txt"])
    _require(re.fullmatch(r"\[console_scripts\]\nthinkrelay *= *thinkrelay\.cli:main\n?", entry))
    top = prefix + "top_level.txt"
    if top in files:
        _require(_lines(files[top]).removesuffix("\n") == "thinkrelay")


def _record(files, record):
    # Permitted paths contain no CSV metacharacters. Match each complete row exactly.
    expected = {record + ",,"}
    for path, content in files.items():
        if path != record:
            digest = urlsafe_b64encode(sha256(content).digest()).decode("ascii").rstrip("=")
            expected.add(f"{path},sha256={digest},{len(content)}")
    _require(len(files[record]) <= _MAX_FILES * 320)
    rows = _lines(files[record]).removesuffix("\n").split("\n")
    _require(len(rows) == len(files) and set(rows) == expected)


def inspect_wheel(data: bytes) -> tuple[str, dict[str, bytes]]:
    """Return the distribution version and all verified install files, including RECORD.

    Integrity against a trusted whole-wheel digest and runtime checks belong to the caller.
    """
    try:
        _require(type(data) is bytes and _END.size <= len(data) <= _LIMIT)
        version, files = _unpack(data)
        prefix = f"thinkrelay-{version}.dist-info/"
        _metadata(version, files, prefix)
        _record(files, prefix + "RECORD")
        return version, files
    except (KeyError, ValueError, StructError, zlib.error):
        raise ValueError("invalid_wheel") from None
