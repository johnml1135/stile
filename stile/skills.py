"""The agent skills stile ships (the `skills/` folder of this repo) and where `stile install` puts them.

Each skill is a folder with a SKILL.md. Install copies it into every Claude skills folder as
`<skills>/<name>/` plus a marker file, `.stile-skill`, holding a digest of the shipped files. The marker says "stile owns
this folder": a folder of the same name without it is somebody's own skill and is skipped with a warning, never
overwritten. A folder with the marker but another digest is outdated and is rewritten.
"""
from __future__ import annotations

import hashlib
import os

MARKER = ".stile-skill"


def source_dir() -> str:
    """`skills/` beside the package: the repo checkout, or the app copy the install scripts make."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills")


def shipped(root: str | None = None) -> dict[str, dict[str, bytes]]:
    """{skill name: {relative path with "/": bytes}} for every folder under `root` that holds a SKILL.md."""
    root = root or source_dir()
    out: dict[str, dict[str, bytes]] = {}
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        base = os.path.join(root, name)
        if not os.path.isfile(os.path.join(base, "SKILL.md")):
            continue
        files: dict[str, bytes] = {}
        for here, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for n in names:
                rel = os.path.relpath(os.path.join(here, n), base).replace(os.sep, "/")
                with open(os.path.join(here, n), "rb") as f:
                    files[rel] = f.read().replace(b"\r\n", b"\n")  # a Windows checkout has CRLF; the digest must not
        out[name] = files
    return out


def digest(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files):
        h.update(rel.encode() + b"\0" + files[rel] + b"\0")
    return h.hexdigest()[:16]


def marker_text(files: dict[str, bytes]) -> str:
    return f"installed by stile install; owned by stile; digest {digest(files)}\n"


def state(files: dict[str, bytes], read, exists: bool) -> str:
    """missing | current | outdated | foreign. `read(rel)` returns a file of the installed folder or None. Foreign: a
    folder without the marker. Outdated: the marker or any shipped file differs from what is shipped."""
    if not exists:
        return "missing"
    marker = read(MARKER)
    if marker is None:
        return "foreign"
    if marker.decode("utf-8", "replace") != marker_text(files):
        return "outdated"
    return "current" if all(read(rel) == data for rel, data in files.items()) else "outdated"
