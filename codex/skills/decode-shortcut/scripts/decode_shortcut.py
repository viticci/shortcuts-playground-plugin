#!/usr/bin/env python3
"""Decode one Apple Shortcuts file into a new XML plist without running it."""

import argparse
from datetime import datetime
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile


class DecodeError(ValueError):
    """A diagnostic safe to show without revealing workflow contents."""


def _run(directory: Path | None, tool: str, *args: str, data: bytes = b"") -> bytes:
    # Keep filenames and workflow contents out of shell commands and diagnostics.
    try:
        return subprocess.check_output(
            [f"/usr/bin/{tool}", *args], cwd=directory, input=data,
            stderr=subprocess.DEVNULL, timeout=90,
        )
    except FileNotFoundError:
        raise DecodeError(f"Signed exports require macOS with /usr/bin/{tool}.") from None
    except subprocess.TimeoutExpired:
        raise DecodeError(f"{tool} timed out.") from None
    except subprocess.CalledProcessError:
        if tool == "aea":
            raise DecodeError("AEA signature verification or unpacking failed.") from None
        raise DecodeError(f"{tool} failed while reading the export.") from None


def _plist(data: bytes, name: str) -> dict:
    try:
        value = plistlib.loads(data)
    except Exception:
        raise DecodeError(f"Invalid {name} plist.") from None
    if not isinstance(value, dict):
        raise DecodeError(f"Expected a {name} plist dictionary.")
    return value


def _public_key(directory: Path, metadata: dict) -> bytes:
    if "SigningPublicKey" in metadata:
        point = metadata["SigningPublicKey"]
        if not isinstance(point, bytes) or len(point) != 65 or point[0] != 4:
            raise DecodeError("Invalid SigningPublicKey. Expected an uncompressed P-256 point.")
        # DER SubjectPublicKeyInfo header for id-ecPublicKey / prime256v1.
        spki = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200") + point
        return _run(directory, "openssl", "pkey", "-pubin", "-inform", "DER", "-pubout", data=spki)

    chain = metadata.get("SigningCertificateChain")
    if not isinstance(chain, list) or not chain or not isinstance(chain[0], bytes):
        raise DecodeError("Expected SigningPublicKey or a SigningCertificateChain.")
    return _run(directory, "openssl", "x509", "-inform", "DER", "-pubkey", "-noout", data=chain[0])


def _unpack(raw: bytes) -> bytes:
    if len(raw) < 12:
        raise DecodeError("Incomplete AEA1 header.")
    profile, size = struct.unpack_from("<II", raw, 4)
    if profile != 0:
        raise DecodeError(
            f"Unsupported AEA1 profile {profile}. This decoder handles signed profile 0 "
            "exports. Encrypted profiles need separate key material."
        )
    if not 0 < size < len(raw) - 12:
        raise DecodeError("Invalid AEA1 metadata length.")
    metadata = _plist(raw[12 : 12 + size], "AEA1 metadata")

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        # Use the same bytes for parsing and verification, even if the source changes.
        (work / "input.shortcut").write_bytes(raw)
        (work / "public.pem").write_bytes(_public_key(work, metadata))
        # Verify against the embedded key. This does not authenticate the author's identity.
        _run(work, "aea", "decrypt", "-i", "input.shortcut",
             "-o", "payload", "-sign-pub", "public.pem")
        payload = work / "payload"
        with payload.open("rb") as stream:
            if stream.read(4) != b"AA01":
                stream.seek(0)
                return stream.read()  # Some exports contain a plist directly.

        # -include-path matches prefixes. Select only the exact regular file instead.
        (work / "out").mkdir()
        _run(
            work, "aa", "extract", "-i", "payload", "-d", "out",
            "-include-regex", "^Shortcut[.]wflow$", "-include-type", "f",
            "-exclude-field", "acl,xat,flg,mod,uid,gid",
        )
        workflow = work / "out" / "Shortcut.wflow"
        if (not workflow.is_file() or workflow.is_symlink()
                or workflow.resolve().parent != work.resolve() / "out"):
            raise DecodeError("Expected a regular Shortcut.wflow in the Apple Archive.")
        return workflow.read_bytes()


def _xml_dates(value):
    """XML plists represent dates at whole-second precision."""
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    if isinstance(value, dict):
        return {key: _xml_dates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_xml_dates(item) for item in value]
    return value


def decode(raw: bytes) -> bytes:
    """Accept an ordinary workflow plist or a verified profile-0 envelope."""
    if raw.startswith(b"AEA1"):
        raw = _unpack(raw)
    workflow = _plist(raw, "workflow")
    if not isinstance(workflow.get("WFWorkflowActions"), list):
        raise DecodeError("Expected a WFWorkflowActions array.")
    if not raw.startswith(b"bplist00"):
        return raw  # Preserve XML formatting and comments.
    if sys.platform == "darwin":
        xml = _run(None, "plutil", "-convert", "xml1", "-o", "-", "--", "-", data=raw)
    else:
        try:
            xml = plistlib.dumps(workflow, sort_keys=False)
        except (TypeError, ValueError, OverflowError):
            raise DecodeError("Cannot convert this workflow to XML.") from None
    converted = _plist(xml, "converted workflow")
    if converted != workflow:
        if converted != _xml_dates(workflow):
            raise DecodeError("XML conversion changed workflow values.")
        print("Warning: XML plist dates omit fractional seconds.", file=sys.stderr)
    return xml


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="An exported .shortcut or unsigned workflow plist")
    parser.add_argument("-o", "--output", type=Path, help="New file (default: <source stem>.xml)")
    args = parser.parse_args()
    try:
        source = args.source.expanduser()
        target = args.output.expanduser() if args.output else source.with_suffix(".xml")
        if not source.is_file():
            raise DecodeError("Select a single readable shortcut file.")
        if target.suffix.lower() != ".xml":
            raise DecodeError("Choose a new .xml output path.")
        xml = decode(source.read_bytes())
        # Publish only the complete private XML. link() never overwrites a path.
        with tempfile.NamedTemporaryFile(dir=target.parent) as draft:
            draft.write(xml)
            draft.flush()
            os.link(draft.name, target)
    except FileExistsError:
        print("Output already exists. Use -o to choose a new .xml path.", file=sys.stderr)
        return 1
    except (DecodeError, OSError, RuntimeError) as exc:
        print(f"Cannot decode shortcut: {exc}", file=sys.stderr)
        return 1
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
