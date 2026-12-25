"""Read-only Xbox Connected Storage downloads for Minecraft Legends."""
# SPDX-License-Identifier: MIT

import base64
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import quote

from . import auth
from . import config as C
from .saves import MAX_BLOB, PFN, SCID, _encode
from .util import LolError, info, progress, progress_done

MAX_JSON = 4 * 1024 * 1024
MAX_SAVE_SPACE = 256 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep the Xbox authorization header on the original origin.
        return None


class DownloadCancelled(Exception):
    """The user closed the import picker during download."""


def download_to(destination, *, cancel=None):
    """Stage a consistent snapshot of the linked user's cloud save containers."""
    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled()

    check_cancel()
    # Connected Storage rejects the title claim accepted by matchmaking.
    try:
        auth.preauth()
    except http.client.HTTPException as exc:
        check_cancel()
        raise LolError("Could not complete Xbox sign-in for the save download.") from exc
    check_cancel()
    payload = auth._read_preauth(C.PREAUTH)
    xuid = str(payload.get("xbl_xuid") or "")
    if not re.fullmatch(r"[0-9]+", xuid) or not payload.get("xbl_uhs") or not payload.get("xbl_token"):
        raise LolError("Xbox sign-in is incomplete. Sign in again before downloading saves.")
    url = f"https://titlestorage.xboxlive.com/connectedstorage/users/xuid({xuid})/scids/{SCID}/"
    opener = urllib.request.build_opener(_NoRedirect())
    cv = base64.b64encode(os.urandom(12)).decode("ascii")
    request_count = 0

    def get(path, limit, *, on_bytes=None):
        nonlocal request_count
        check_cancel()
        request_count += 1
        request = urllib.request.Request(url + path, headers={
            "Authorization": f"XBL3.0 x={payload['xbl_uhs']};{payload['xbl_token']}",
            "x-xbl-pfn": PFN,
            "x-xbl-contract-version": "1",
            "MS-CV": f"{cv}.{request_count}",
        })
        try:
            with opener.open(request, timeout=30) as response:
                data = bytearray()
                while len(data) <= limit:
                    check_cancel()
                    chunk = response.read1(min(512 * 1024, limit + 1 - len(data)))
                    if not chunk:
                        break
                    data.extend(chunk)
                    if on_bytes is not None:
                        on_bytes(len(data))
        except urllib.error.HTTPError as exc:
            check_cancel()
            raise LolError(f"Xbox Connected Storage returned HTTP {exc.code}.") from exc
        except (OSError, http.client.HTTPException) as exc:
            check_cancel()
            raise LolError("Could not complete the Xbox Connected Storage download.") from exc
        check_cancel()
        if len(data) > limit:
            raise LolError("Xbox returned more save data than expected.")
        return data

    def index():
        listing = json.loads(get("", MAX_JSON))
        if listing.get("pagingInfo", {}).get("continuationToken"):
            raise LolError("Xbox returned a paginated save list. A complete export is unavailable.")
        return sorted(listing["blobs"], key=lambda entry: entry["fileName"])

    try:
        info("Requesting the Xbox cloud save list …")
        listing = index()
        total = len(listing)
        expected_bytes = sum(max(0, int(entry.get("size") or 0)) for entry in listing)
        info(f"Found {total} Xbox save containers. Downloading their files …")
        used = 0
        containers = set()
        for number, entry in enumerate(listing, start=1):
            label = f"Xbox saves · container {number}/{total}"
            progress(label, used, expected_bytes)
            name, separator, kind = entry["fileName"].rpartition(",")
            if not separator or kind.lower() != "savedgame":
                raise LolError("Xbox returned an unsupported save container type.")
            encoded = _encode(name)
            if encoded.lower() in containers:
                raise LolError("Xbox returned duplicate save containers.")
            containers.add(encoded.lower())
            container = destination / encoded
            container.mkdir(mode=0o700)
            display = entry.get("displayName")
            if isinstance(display, str) and display:
                (container / "~displayname").write_text(display, encoding="utf-8")
            atoms = json.loads(get("savedgames/" + quote(name, safe=""), MAX_JSON))["atoms"]
            names = set()
            for atom in atoms:
                identifier = atom["atom"]
                size = int(atom["size"])
                blob = _encode(atom["name"])
                if (
                    blob.lower() in names
                    or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", identifier)
                    or not 0 <= size <= MAX_BLOB
                    or used + size > MAX_SAVE_SPACE
                ):
                    raise LolError("Xbox returned invalid save blob metadata.")
                names.add(blob.lower())
                def report_blob(done):
                    transferred = used + done
                    progress(label, transferred, max(expected_bytes, transferred))

                data = get(identifier + ",binary", size, on_bytes=report_blob)
                if len(data) != size:
                    raise LolError("An Xbox save blob arrived incomplete.")
                (container / blob).write_bytes(data)
                used += size
            if number % 5 == 0 or number == total:
                info(f"Downloaded {number}/{total} Xbox save containers.")
        info("Checking that the Xbox saves did not change during download …")
        if listing != index():
            raise LolError("Xbox saves changed during the download. Try again after closing the game.")
        return listing
    except (KeyError, AttributeError, TypeError, ValueError) as exc:
        raise LolError("Xbox returned unrecognized save metadata.") from exc
    finally:
        progress_done()
