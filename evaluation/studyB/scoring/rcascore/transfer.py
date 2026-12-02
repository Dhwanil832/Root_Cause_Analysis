"""Evidence custody and transfer (EVAL v2.1 A9). Server side: `bundle`. Evaluator side: `verify`.

A bundle is one tar.gz plus a manifest {relative path, sha256, bytes} (the manifest is hashed separately, not listed in
itself). The archive digest is communicated over a SEPARATE trusted channel. `verify` recomputes everything, rejects
unsafe members (absolute, '..', links, devices), unexpected or missing entries, size/hash mismatches, and refuses to
extract into an existing directory. Checksums prove byte integrity only, not authenticity or semantic validity.
"""
from __future__ import annotations

import json
import os
import tarfile
from pathlib import Path

from .util import atomic_write, sha256_bytes, sha256_file, utc_now


def make_manifest(root: Path, rels):
    return [{"path": r, "sha256": sha256_file(root / r), "bytes": (root / r).stat().st_size} for r in sorted(rels)]


def bundle(root: Path, rels, out_tar: Path, kind: str, version_ids: dict):
    root, out_tar = Path(root), Path(out_tar)
    if out_tar.exists():
        raise FileExistsError(f"{out_tar} exists; refusing to overwrite")
    for r in rels:
        pr = Path(r)
        if pr.is_absolute() or ".." in pr.parts or (root / r).is_symlink() or not (root / r).is_file():
            raise ValueError(f"unsafe or missing bundle entry {r}")
    man = {"kind": kind, "created": utc_now(), "version_ids": version_ids, "files": make_manifest(root, rels)}
    mbytes = json.dumps(man, indent=1, sort_keys=True).encode()
    mpath = out_tar.with_suffix(".manifest.json")
    atomic_write(mpath, mbytes)
    with tarfile.open(out_tar, "w:gz") as tf:
        tf.add(mpath, arcname="MANIFEST.json")
        for r in sorted(rels):
            tf.add(root / r, arcname=r, recursive=False)
    os.chmod(out_tar, 0o600)
    return {"archive": str(out_tar), "archive_sha256": sha256_file(out_tar), "archive_bytes": out_tar.stat().st_size,
            "manifest_sha256": sha256_bytes(mbytes), "files": len(rels)}


def verify(archive: Path, expected_archive_sha256: str, extract_to: Path, receipt_path: Path, sender: str, receiver: str,
           expected_manifest_sha256: str | None = None):
    archive, extract_to = Path(archive), Path(extract_to)
    problems = []
    got = sha256_file(archive)
    if got != expected_archive_sha256:
        problems.append(f"archive sha256 mismatch: got {got}")
    receipt = {"verified_at": utc_now(), "sender": sender, "receiver": receiver, "archive": str(archive), "archive_sha256_computed": got,
               "archive_sha256_expected": expected_archive_sha256, "extracted_to": str(extract_to), "problems": problems}
    if problems:
        atomic_write(receipt_path, json.dumps(receipt, indent=1))
        return receipt
    if extract_to.exists():
        raise FileExistsError(f"{extract_to} exists; extraction never overwrites")
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            p = Path(m.name)
            if p.is_absolute() or ".." in p.parts or not m.isfile():
                problems.append(f"unsafe member {m.name!r} (type {m.type!r})")
        names = {m.name for m in members}
        if "MANIFEST.json" not in names:
            problems.append("no MANIFEST.json")
        if problems:
            receipt["problems"] = problems
            atomic_write(receipt_path, json.dumps(receipt, indent=1))
            return receipt
        mb = tf.extractfile("MANIFEST.json").read()
        if expected_manifest_sha256 and sha256_bytes(mb) != expected_manifest_sha256:
            problems.append("manifest sha256 mismatch")
        man = json.loads(mb)
        listed = {f["path"]: f for f in man["files"]}
        if (names - {"MANIFEST.json"}) != set(listed):
            problems.append(f"entry set differs: unexpected={sorted(names - set(listed) - {'MANIFEST.json'})[:5]} missing={sorted(set(listed) - names)[:5]}")
        if problems:
            receipt["problems"] = problems
            atomic_write(receipt_path, json.dumps(receipt, indent=1))
            return receipt
        extract_to.mkdir(parents=True, mode=0o700)
        for m in members:
            data = tf.extractfile(m).read()
            if m.name != "MANIFEST.json":
                f = listed[m.name]
                if len(data) != f["bytes"] or sha256_bytes(data) != f["sha256"]:
                    problems.append(f"content mismatch {m.name}")
            dest = extract_to / m.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            os.chmod(dest, 0o600)
    receipt.update(problems=problems, manifest_sha256=sha256_bytes(mb), version_ids=man.get("version_ids"), kind=man.get("kind"),
                   files_verified=len(listed) - sum(p.startswith("content mismatch") for p in problems),
                   note="byte integrity only; not authenticity or semantic validity")
    atomic_write(receipt_path, json.dumps(receipt, indent=1))
    return receipt
