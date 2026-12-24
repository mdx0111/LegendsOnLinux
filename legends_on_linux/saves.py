"""Transfer Legends XGameSave containers using xgamesaveutil XML."""
# SPDX-License-Identifier: MIT

import base64
import binascii
import fcntl
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote
from xml.sax.saxutils import quoteattr

from . import config as C
from . import prefix
from .util import LolError, info, ok

SCID = f"00000000-0000-0000-0000-{C.TITLE_ID:012x}"
PFN = "Microsoft.BadgerWin10_8wekyb3d8bbwe"
MAX_BLOB = 16 * 1024 * 1024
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


def _is_within(path, directory):
    return path.resolve().is_relative_to(directory.resolve())


def export_windows(root, output, account, *, live=True):
    if not root.is_dir() or root.is_symlink():
        raise LolError("No local Minecraft Legends save container directory exists.")
    if account is not None and (not account or any(ord(char) < 32 for char in account)):
        raise LolError("Enter the Microsoft account email used for the Windows save.")
    if _is_within(output, root):
        raise LolError("Choose an export path outside the live save directory.")

    # Publish only a complete export and never overwrite an existing file.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent) as xml:
        xml.write('<?xml version="1.0" encoding="UTF-8"?>\n<XbConnectedStorageSpace>\n')
        xml.write("<ContextDescription>")
        if account is not None:
            xml.write(f'<Account msa={quoteattr(account)}/>')
        xml.write(f'<Title pfn="{PFN}" scid="{SCID}"/></ContextDescription>\n')
        xml.write("<Data><Containers>\n")
        count = 0
        for container in _entries(root, directories=True):
            count += 1
            name = quoteattr(unquote(container.name, errors="strict"))
            metadata = ""
            display = container / "~displayname"
            if not live and display.is_file():
                metadata = f" displayName={quoteattr(display.read_text(encoding='utf-8'))}"
            xml.write(f"<Container name={name}{metadata}><Blobs>\n")
            for blob in _entries(container, directories=False):
                with blob.open("rb") as stream:
                    data = stream.read(MAX_BLOB + 1)
                if len(data) > MAX_BLOB:
                    raise LolError("A local save blob exceeds the XGameSave size limit.")
                name = quoteattr(unquote(blob.name, errors="strict"))
                encoded = base64.b64encode(data).decode("ascii")
                xml.write(f"<Blob name={name}><![CDATA[{encoded}]]></Blob>\n")
            xml.write("</Blobs></Container>\n")
        if not count:
            raise LolError("There are no local save containers to export.")
        xml.write("</Containers></Data></XbConnectedStorageSpace>\n")
        xml.flush()
        if live:
            prefix.require_prefix_idle(C.PFX, "export saves")
        os.link(xml.name, output)
    return count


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
        if world_id is not None:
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
        conflicts = (world_id or "").casefold() in local_worlds or any(
            encoded.casefold() in local_names for encoded in containers
        )
        choices.append(XboxSave(world_id, name, modified, containers, conflicts))
    return sorted(choices, key=lambda item: (item.world_id is None, item.name.casefold(), item.world_id or ""))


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

    backup = None
    if names:
        backup = Path(tempfile.mkdtemp(prefix="Legends-save-backup-", dir=root.parent))
        try:
            shutil.copytree(root, backup / root.name, symlinks=True)
        except OSError:
            shutil.rmtree(backup)
            raise

    prefix.require_prefix_idle(C.PFX, "import saves")
    root.mkdir(mode=0o700, exist_ok=True)
    added = []
    try:
        for container in containers:
            destination = root / container.name
            # Creating the directory exclusively also rejects a save that
            # appeared after the preflight check.
            destination.mkdir(mode=0o700)
            added.append(destination)
            for blob in container.iterdir():
                os.link(blob, destination / blob.name)
    except OSError:
        for destination in reversed(added):
            shutil.rmtree(destination)
        raise
    return backup


def import_windows(root, source):
    with tempfile.TemporaryDirectory(prefix=".legends-import-", dir=root.parent) as stage:
        incoming = Path(stage) / "incoming"
        incoming.mkdir(mode=0o700)
        count = _read_windows(source, incoming)
        return count, _install_staged(root, incoming)


@contextmanager
def _transfer_directory():
    prefix.require_prefix_idle(C.PFX, "transfer saves")
    root = prefix.saves_dir() / SCID
    root.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(root.parent / ".transfer.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prefix.require_prefix_idle(C.PFX, "transfer saves")
        yield root


def prepare_xbox_import():
    from . import cloud_saves

    prefix.require_prefix_idle(C.PFX, "import Xbox saves")
    root = prefix.saves_dir() / SCID
    root.parent.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix=".legends-cloud-", dir=root.parent)
    try:
        incoming = Path(temporary.name) / "snapshot"
        incoming.mkdir(mode=0o700)
        listing = cloud_saves.download_to(incoming)
        info("Reading campaign names and grouping save files …")
        choices = _xbox_save_choices(incoming, listing, root)
        if not choices:
            raise LolError("There are no Xbox cloud saves to import.")
        info("Xbox saves are ready to select.")
        return temporary, choices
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


def download(args):
    from . import cloud_saves

    output = Path(args.path).expanduser()
    try:
        root = prefix.saves_dir() / SCID
        if output.exists() or _is_within(output, root):
            raise LolError("Choose a new XML path outside the live save directory.")
        with tempfile.TemporaryDirectory(prefix="legends-cloud-") as temporary:
            staged = Path(temporary)
            cloud_saves.download_to(staged)
            count = export_windows(staged, output, args.account, live=False)
    except OSError as exc:
        raise LolError(f"Cloud save export failed: {exc}") from exc
    ok(f"Downloaded {count} Xbox save containers to {output}")


def run(args):
    path = Path(args.path).expanduser()
    try:
        with _transfer_directory() as root:
            if args.save_action == "export":
                count = export_windows(root, path, args.account)
                ok(f"Exported {count} save containers to {path}")
            else:
                count, backup = import_windows(root, path)
                ok(f"Imported {count} save containers")
                if backup is not None:
                    ok(f"Previous saves backed up to {backup}")
    except (OSError, ET.ParseError, UnicodeError, binascii.Error) as exc:
        raise LolError(f"Save transfer failed: {exc}") from exc
