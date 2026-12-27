"""Transfer Legends XGameSave containers using xgamesaveutil XML."""
# SPDX-License-Identifier: MIT

import base64
import binascii
import ctypes
import json
import fcntl
import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from . import config as C
from . import prefix
from .util import LolError, info, ok, write_private

SCID = f"00000000-0000-0000-0000-{C.TITLE_ID:012x}"
PFN = "Microsoft.BadgerWin10_8wekyb3d8bbwe"
MAX_BLOB = 16 * 1024 * 1024
SAVE_QUOTA = 256 * 1024 * 1024
MAX_XML = 384 * 1024 * 1024
ENCODED = re.compile(r"(?:[A-Za-z0-9_-]|%[0-9A-F]{2})+")


def _encode(name):
    if not name or any(ord(char) < 32 for char in name):
        raise LolError("The save contains an empty name or a control character.")
    encoded = quote(name, safe="").replace(".", "%2E").replace("~", "%7E")
    if len(encoded) > 255 or re.fullmatch(
        r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", encoded, re.I
    ):
        raise LolError(f"WineGDK cannot store the save name {name!r}.")
    return encoded


def _entries(directory, *, directories):
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith("~") or "." in entry.name:
            continue
        right_type = entry.is_dir() if directories else entry.is_file()
        if entry.is_symlink() or not right_type or not ENCODED.fullmatch(entry.name):
            raise LolError(f"Unexpected entry in the WineGDK saves: {entry.name!r}.")
        yield entry


class _SaveXML(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise LolError("Save XML must not contain a document type declaration.")


def _read_windows(source, destination):
    if source.stat().st_size > MAX_XML:
        raise LolError("The save XML exceeds the supported size.")
    document = ET.parse(source, parser=ET.XMLParser(target=_SaveXML())).getroot()
    if document.tag != "XbConnectedStorageSpace":
        raise LolError("Expected an xgamesaveutil XML export.")
    title = document.find("./ContextDescription/Title")
    if title is not None and (
        title.get("scid", SCID).lower() != SCID or title.get("pfn", PFN).lower() != PFN.lower()
    ):
        raise LolError("This export belongs to a different Xbox title.")
    containers = document.find("./Data/Containers")
    if containers is None or not len(containers):
        raise LolError("The save XML contains no containers.")

    seen_containers = set()
    for container in containers:
        if container.tag != "Container" or container.find("Blobs") is None:
            raise LolError("Malformed save container.")
        name = _encode(container.get("name"))
        if name.lower() in seen_containers:
            raise LolError("The save XML contains duplicate container names.")
        seen_containers.add(name.lower())
        directory = destination / name
        directory.mkdir(mode=0o700)
        display = container.get("displayName") or _encoded_display_name(name)
        if display:
            (directory / "~displayname").write_text(display, encoding="utf-8")
        seen_blobs = set()
        for blob in container.find("Blobs"):
            if blob.tag != "Blob" or len(blob):
                raise LolError("Malformed save blob.")
            name = _encode(blob.get("name"))
            if name.lower() in seen_blobs:
                raise LolError("The save XML contains duplicate blob names.")
            seen_blobs.add(name.lower())
            data = base64.b64decode("".join((blob.text or "").split()), validate=True)
            if len(data) > MAX_BLOB:
                raise LolError("A save blob exceeds the XGameSave size limit.")
            (directory / name).write_bytes(data)
    return len(seen_containers)


def _world_id(display_name):
    parts = display_name.split("/")
    if len(parts) >= 3 and parts[0] == "minecraftWorlds":
        return parts[1] or None
    if len(parts) >= 4 and parts[0] == "rollingSaves" and parts[1].isdigit():
        return parts[2] or None
    return None


def _encoded_display_name(name):
    # Windows XML may omit display names. Legends encodes its relative paths
    # in the container names, including for older local imports.
    try:
        name = unquote(name)
        raw = base64.b64decode(name + "=" * (-len(name) % 4), altchars=b"-_", validate=True)
        path = raw.decode("utf-8")
    except (ValueError, UnicodeError):
        return ""
    if path.startswith(("minecraftWorlds/", "rollingSaves/", "minecraftpe/")):
        return path
    return ""


def _display_name(container):
    display = container / "~displayname"
    try:
        if not display.is_symlink():
            value = display.read_text(encoding="utf-8")
            if value:
                return value
    except (FileNotFoundError, UnicodeError):
        pass
    return _encoded_display_name(container.name)


def _save_inventory(root):
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise LolError("The WineGDK save directory is invalid.")
    if not root.exists():
        return set(), set()
    names = {item.name.casefold() for item in root.iterdir()}
    worlds = {
        world.casefold()
        for container in _entries(root, directories=True)
        if (world := _world_id(_display_name(container)))
    }
    return names, worlds


@dataclass
class XboxSave:
    world_id: str | None
    name: str
    modified: str
    containers: tuple[str, ...]
    conflicts: bool = False


def _xbox_save_choices(incoming, listing, local_root):
    local_names, local_worlds = _save_inventory(local_root)
    grouped = {}
    for entry in listing:
        encoded = _encode(entry["fileName"].rpartition(",")[0])
        display = _display_name(incoming / encoded)
        grouped.setdefault(_world_id(display), []).append((encoded, display, entry))

    choices = []
    for world_id, entries in grouped.items():
        name = "Other Xbox data" if world_id is None else "Unnamed campaign"
        if world_id is None:
            entries = [item for item in entries if item[0].casefold() not in local_names]
        else:
            # Prefer the current campaign name over a rolling backup's name.
            for encoded, display, _ in sorted(entries, key=lambda item: item[1]):
                if not display.endswith("/levelname.txt"):
                    continue
                blob = incoming / encoded / "blob_0"
                if blob.is_file() and blob.stat().st_size <= 4096:
                    title = blob.read_text(encoding="utf-8-sig", errors="replace").strip()
                    if title:
                        name = " ".join(title.split())
                        break
        modified = max((str(entry.get("clientFileTime") or "") for _, _, entry in entries), default="")
        containers = tuple(encoded for encoded, _, _ in entries)
        conflicts = not containers or (world_id or "").casefold() in local_worlds or any(
            encoded.casefold() in local_names for encoded in containers
        )
        choices.append(XboxSave(world_id, name, modified, containers, conflicts))
    return sorted(choices, key=lambda item: (item.world_id is None, item.name.casefold(), item.world_id or ""))


def prefix_ready():
    return (C.PFX / ".lol-ready").is_file()


def _require_ready_prefix():
    if not prefix_ready():
        raise LolError("Set up the Wine prefix before importing saves. Run: legends-on-linux setup")


def _rename_new(source, target):
    # Both directories are on the save filesystem. Publish a whole container
    # at once, with no possibility of replacing an existing directory.
    at_fdcwd, rename_noreplace = -100, 1
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise LolError("This system does not support publishing saves without replacing existing files.")
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace):
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno), str(target))


def _journal_path(root):
    return root.parent / ".legends-import-journal.json"


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _recover_import(root):
    journal = _journal_path(root)
    try:
        entries = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except ValueError as exc:
        raise LolError(f"Could not read the interrupted save import journal at {journal}.") from exc

    if not isinstance(entries, dict):
        raise LolError(f"Invalid save import journal at {journal}.")
    inodes = {}
    for name, inode in entries.items():
        # The first journal format also stored st_dev, which can change at reboot.
        if isinstance(inode, list) and len(inode) == 2:
            inode = inode[1]
        if not ENCODED.fullmatch(name) or type(inode) is not int or inode <= 0:
            raise LolError(f"Invalid save import journal at {journal}.")
        inodes[name] = inode
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise LolError("The WineGDK save directory is invalid.")

    for name, inode in inodes.items():
        directory = root / name
        try:
            status = directory.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(status.st_mode) and status.st_ino == inode:
            shutil.rmtree(directory)
    if root.exists():
        _sync_directory(root)
    journal.unlink()
    _sync_directory(root.parent)
    info("Recovered an interrupted save import.")


def _install_staged(root, incoming):
    prefix.require_prefix_idle(C.PFX, "import saves")
    names, worlds = _save_inventory(root)
    containers = list(incoming.iterdir())
    if any(
        container.name.casefold() in names
        or (_world_id(_display_name(container)) or "").casefold() in worlds
        for container in containers
    ):
        raise LolError("An incoming save is already on this PC. No saves were imported.")

    existing_bytes = sum(
        blob.stat().st_size
        for container in _entries(root, directories=True)
        for blob in _entries(container, directories=False)
    ) if root.exists() else 0
    incoming_bytes = sum(
        blob.stat().st_size
        for container in containers
        for blob in _entries(container, directories=False)
    )
    if existing_bytes + incoming_bytes > SAVE_QUOTA:
        raise LolError("Import would exceed the 256 MiB Legends save quota. No saves were imported.")

    backup = None
    if names:
        backup = Path(tempfile.mkdtemp(prefix="Legends-save-backup-", dir=root.parent))
        try:
            shutil.copytree(root, backup / root.name, symlinks=True)
        except BaseException:
            shutil.rmtree(backup)
            raise

    prefix.require_prefix_idle(C.PFX, "import saves")
    root.mkdir(mode=0o700, exist_ok=True)
    entries = {}
    for container in containers:
        for file in container.iterdir():
            with file.open("rb") as stream:
                os.fsync(stream.fileno())
        _sync_directory(container)
        entries[container.name] = container.stat().st_ino
    journal = _journal_path(root)
    write_private(journal, json.dumps(entries).encode("utf-8"))
    try:
        _sync_directory(root.parent)
        for container in containers:
            _rename_new(container, root / container.name)
        _sync_directory(root)
        journal.unlink()
        _sync_directory(root.parent)
    except BaseException:
        _recover_import(root)
        raise
    return backup


def import_windows(root, source):
    with tempfile.TemporaryDirectory(prefix=".legends-import-", dir=root.parent) as stage:
        incoming = Path(stage) / "incoming"
        incoming.mkdir(mode=0o700)
        count = _read_windows(source, incoming)
        _save_inventory(root)
        existing = {item.name.casefold(): item for item in _entries(root, directories=True)} if root.exists() else {}
        kept = 0
        for item in list(incoming.iterdir()):
            previous = existing.get(item.name.casefold())
            if previous is not None and not (
                _world_id(_display_name(item)) or _world_id(_display_name(previous))
            ):
                shutil.rmtree(item)
                kept += 1
        if kept:
            info(f"Kept {kept} existing shared save containers.")
        return count - kept, _install_staged(root, incoming) if count > kept else None


@contextmanager
def _transfer_directory():
    _require_ready_prefix()
    prefix.require_prefix_idle(C.PFX, "transfer saves")
    root = prefix.saves_dir() / SCID
    root.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(root.parent / ".transfer.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prefix.require_prefix_idle(C.PFX, "transfer saves")
        _recover_import(root)
        yield root


def recover_pending_import():
    root = prefix.saves_dir() / SCID
    if _journal_path(root).exists():
        with _transfer_directory():
            pass


def prepare_xbox_import(cancel=None):
    from . import cloud_saves

    with _transfer_directory() as root:
        pass
    temporary = tempfile.TemporaryDirectory(prefix=".legends-cloud-", dir=root.parent)
    try:
        incoming = Path(temporary.name) / "snapshot"
        incoming.mkdir(mode=0o700)
        listing = cloud_saves.download_to(incoming, cancel=cancel)
        info("Reading campaign names and grouping save files …")
        choices = _xbox_save_choices(incoming, listing, root)
        if cancel is not None and cancel.is_set():
            raise cloud_saves.DownloadCancelled()
        if not choices:
            raise LolError("There are no Xbox cloud saves to import.")
        info("Xbox saves are ready to select.")
        return temporary, choices
    except cloud_saves.DownloadCancelled:
        temporary.cleanup()
        return None
    except BaseException:
        temporary.cleanup()
        raise


def import_xbox_selection(temporary, selection):
    try:
        with temporary as directory, _transfer_directory() as root:
            snapshot = Path(directory) / "snapshot"
            incoming = Path(directory) / "selected"
            incoming.mkdir(mode=0o700)
            count = 0
            for choice in selection:
                for name in choice.containers:
                    (snapshot / name).rename(incoming / name)
                    count += 1
            return count, _install_staged(root, incoming)
    except OSError as exc:
        raise LolError(f"Xbox save import failed: {exc}") from exc


def run(args):
    path = Path(args.path).expanduser()
    try:
        with _transfer_directory() as root:
            count, backup = import_windows(root, path)
            ok(f"Imported {count} save containers")
            if backup is not None:
                ok(f"Previous saves backed up to {backup}")
    except (OSError, ET.ParseError, UnicodeError, binascii.Error) as exc:
        raise LolError(f"Save transfer failed: {exc}") from exc
