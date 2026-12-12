"""lacklib.skills: install brain skills where the harness looks for them.

Other agent sessions read the target directory while this runs, so a skill is
built in a hidden temp directory and swapped in with renames. Only directories
carrying the `.lack` marker are ever updated or removed.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from . import core

MARKER = ".lack"
STALE_TMP_SECONDS = 3600


def _is_regular(p: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(str(p)).st_mode)
    except OSError:
        return False


def _source_skills(brain: core.Brain, msgs: List[str]) -> Dict[str, Path]:
    """Skills to install: real directories under a real skills/ inside the brain. Never follows symlinks."""
    base = brain.root / "skills"
    out: Dict[str, Path] = {}
    try:
        if base.is_symlink() or os.path.realpath(str(base)) != os.path.join(str(brain.root), "skills"):
            if os.path.lexists(str(base)):
                msgs.append("skills: %s is a symlink or leaves the brain; no skills installed (lack never follows "
                            "symlinks). Tell the owner." % core.safe_text(base))
            return out
        for d in sorted(base.iterdir()):
            if d.name.startswith("."):
                continue
            if d.is_symlink():
                msgs.append("skill %s: skills/%s is a symlink, not installed (lack never follows symlinks). "
                            "Tell the owner." % (core.safe_text(d.name), core.safe_text(d.name)))
            elif d.is_dir() and _is_regular(d / "SKILL.md"):
                out[d.name] = d
    except OSError:
        pass
    return out


def _tree(root: Path) -> Tuple[Dict[str, bytes], List[str]]:
    """(regular files rel -> bytes, symlinks and other non-regular entries rel). Marker ignored."""
    files: Dict[str, bytes] = {}
    skipped: List[str] = []
    for dirpath, dirs, names in os.walk(str(root)):
        dirs.sort()
        for d in list(dirs):
            if os.path.islink(os.path.join(dirpath, d)):
                skipped.append((Path(dirpath) / d).relative_to(root).as_posix() + "/")
                dirs.remove(d)
        for fn in sorted(names):
            p = Path(dirpath) / fn
            rel = p.relative_to(root).as_posix()
            if rel == MARKER:
                continue
            if not _is_regular(p):
                skipped.append(rel)
                continue
            files[rel] = p.read_bytes()
    return files, skipped


def _same(src: Path, dst: Path) -> bool:
    try:
        sf, _ = _tree(src)
        df, dskipped = _tree(dst)
        return sf == df and not dskipped
    except OSError:
        return False


def _copy_tree(src: Path, dst: Path) -> None:
    """Copy regular files and directories only; symlinks and special files are left out."""
    os.makedirs(str(dst))
    for dirpath, dirs, names in os.walk(str(src)):
        rel = Path(dirpath).relative_to(src)
        for d in list(dirs):
            if os.path.islink(os.path.join(dirpath, d)):
                dirs.remove(d)
            else:
                os.makedirs(str(dst / rel / d), exist_ok=True)
        for fn in names:
            p = Path(dirpath) / fn
            if _is_regular(p):
                shutil.copy2(str(p), str(dst / rel / fn))


def _replace(src: Path, target: Path, name: str) -> None:
    pid = os.getpid()
    tmp = target / (".%s.tmp.%d" % (name, pid))
    old = target / (".%s.old.%d" % (name, pid))
    dst = target / name
    for leftover in (tmp, old):
        shutil.rmtree(str(leftover), ignore_errors=True)
    try:
        _copy_tree(src, tmp)
        with contextlib.suppress(OSError):
            os.remove(str(tmp / MARKER))
        (tmp / MARKER).write_text("installed by lack; edit skills/%s in the brain, not here\n" % name, encoding="utf-8")
        if dst.exists():
            os.rename(str(dst), str(old))
            try:
                os.rename(str(tmp), str(dst))
            except OSError:
                os.rename(str(old), str(dst))      # put the previous version back
                raise
            shutil.rmtree(str(old), ignore_errors=True)
        else:
            os.rename(str(tmp), str(dst))
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def _clean_stale_tmp(target: Path) -> None:
    now = time.time()
    try:
        for e in target.iterdir():
            if e.name.startswith(".") and (".tmp." in e.name or ".old." in e.name) and e.is_dir() \
                    and now - e.stat().st_mtime > STALE_TMP_SECONDS:
                shutil.rmtree(str(e), ignore_errors=True)
    except OSError:
        pass


def _install_copies(brain: core.Brain, target: Path, src: Dict[str, Path], msgs: List[str]) -> None:
    target.mkdir(parents=True, exist_ok=True)
    _clean_stale_tmp(target)
    leftout: List[str] = []
    for name, sdir in src.items():
        dst = target / name
        try:
            skipped = _tree(sdir)[1]
            leftout.extend("%s/%s" % (name, x) for x in skipped)
            if os.path.lexists(str(dst)):
                if dst.is_symlink() or not dst.is_dir() or not (dst / MARKER).is_file():
                    msgs.append("skill %s: %s exists and was not installed by lack, left untouched. "
                                "Remove it (or rename it) if lack should manage this skill." % (name, dst))
                    continue
                if _same(sdir, dst):
                    continue
            _replace(sdir, target, name)
        except OSError as e:
            msgs.append("skill %s: install into %s failed (%s). Check permissions, then run `lack skills`." % (name, target, e))
    if leftout:
        msgs.append("skills: left out symlinks or special files (lack never follows symlinks): %s%s. Tell the owner."
                    % (", ".join(core.safe_text(x) for x in leftout[:8]), " +%d more" % (len(leftout) - 8) if len(leftout) > 8 else ""))
    try:
        for e in sorted(target.iterdir()):
            if (e.name not in src and not e.name.startswith(".") and not e.is_symlink()
                    and e.is_dir() and (e / MARKER).is_file()):
                shutil.rmtree(str(e))
    except OSError as e:
        msgs.append("skills: cleanup in %s failed (%s)." % (target, e))


def _readlink(link) -> str:
    """os.readlink without the `\\\\?\\` prefix Windows adds to absolute targets (`\\\\?\\UNC\\` becomes `\\\\`),
    so the result compares equal to the path the link was created from."""
    t = os.readlink(str(link))
    if t.startswith("\\\\?\\UNC\\"):
        return "\\\\" + t[8:]
    if t.startswith("\\\\?\\"):
        return t[4:]
    return t


def _points_into_brain(brain: core.Brain, link: Path) -> bool:
    try:
        t = os.path.abspath(os.path.join(os.path.dirname(str(link)), _readlink(link)))
    except OSError:
        return False
    base = os.path.abspath(str(brain.root / "skills"))
    return t == base or t.startswith(base + os.sep)


def _install_links(brain: core.Brain, link_dir: Path, src: Dict[str, Path],
                   exclude: Iterable[str], msgs: List[str]) -> None:
    exclude = set(exclude)
    wanted = {n: p for n, p in src.items() if n not in exclude}
    try:
        link_dir.mkdir(parents=True, exist_ok=True)
        # Remove links into the brain that no longer have a wanted source (dangling, excluded or deleted).
        for e in sorted(link_dir.iterdir()):
            if e.is_symlink() and e.name not in wanted and _points_into_brain(brain, e):
                os.remove(str(e))
    except OSError as e:
        msgs.append("skills: cannot manage links in %s (%s)." % (link_dir, e))
        return
    for name, sdir in wanted.items():
        link = link_dir / name
        try:
            if link.is_symlink():
                if _readlink(link) == str(sdir):
                    continue
                if not _points_into_brain(brain, link):
                    msgs.append("skill %s: %s is a symlink to somewhere else, left untouched." % (name, link))
                    continue
                os.remove(str(link))
            elif os.path.lexists(str(link)):
                msgs.append("skill %s: %s exists and is not a lack symlink, left untouched." % (name, link))
                continue
            os.symlink(str(sdir), str(link), target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            msgs.append("skills: cannot create symlinks in %s on this platform (%s); skipped linking." % (link_dir, e))
            return


def install(brain: core.Brain, target: Path, link_dir: Optional[Path] = None,
            link_exclude: Iterable[str] = (),
            links: Iterable[Tuple[Path, Iterable[str]]] = ()) -> List[str]:
    """Mirror skills/<name>/ into target/<name>/ (marked copies) and optionally link them elsewhere: into
    `link_dir` (minus `link_exclude`) and into every (directory, exclude) pair in `links`, one per other harness.

    Returns messages; empty when everything is in order. Never raises.
    """
    msgs: List[str] = []
    try:
        src = _source_skills(brain, msgs)
        _install_copies(brain, Path(target), src, msgs)
        pairs = [(Path(link_dir), list(link_exclude))] if link_dir is not None else []
        pairs += [(Path(d), list(x)) for d, x in links]
        seen = set()
        for d, x in pairs:
            if str(d) in seen:
                continue
            seen.add(str(d))
            _install_links(brain, d, src, x, msgs)
    except Exception as e:
        msgs.append("skills install failed (%s: %s). Run `lack skills` again; if it persists, fix the engine." % (type(e).__name__, e))
    return msgs
