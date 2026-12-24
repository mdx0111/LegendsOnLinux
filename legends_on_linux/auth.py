"""legends_on_linux.auth — the Xbox Live sign-in the game itself uses.

Two Microsoft sign-ins exist side by side, as in BedrockOnLinux:

* the Store sign-in (xodus-cli login, see store.py) proves ownership and
  decrypts the game;
* this one gives WineGDK's XUser an Xbox Live user. It is a device-code OAuth
  sign-in with the MSA application ID WineGDK refreshes tokens with, after
  which the whole Xbox Live chain (device, user, XSTS/SISU tokens) is minted
  here, from the host's TLS stack, and handed to WineGDK as a "preauth" file:
  Azure resets those connections when Wine's TLS makes them.

The token chain is ported from BedrockOnLinux's bol/auth.py (MIT), trimmed to
the audiences Minecraft Legends asks for.
"""
# SPDX-License-Identifier: MIT

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import config as C
from .util import LolError, http_post_form, info, ok, warn, write_private

TOKEN_FILE = C.ACCOUNT / "msa-token.json"
DEVICE_KEY = C.ACCOUNT / "device-key.pem"
DEVICE_ID = C.ACCOUNT / "device-id.txt"

# Keep the cached chain when it is still good for a whole play session.
REUSE_MARGIN = 1800
TITLE_REUSE_MARGIN = 2 * 60 * 60
TITLE_ATTEMPT_TIMEOUT = 15
TITLE_FAILURE_COOLDOWN = 5 * 60
TITLE_AUDIENCES = (
    ("achievements_token", "achievements_uhs", "achievements_expiry"),
    ("sisu_token", "sisu_uhs", "sisu_expiry"),
    ("lic_token", "lic_uhs", "lic_expiry"),
)

# ISO "NotAfter" fields and the decimal epoch copies WineGDK actually parses.
EPOCH_FIELDS = {
    "user_token_expiry": "user_token_expiry_epoch",
    "xbl_token_expiry": "xbl_token_expiry_epoch",
    "achievements_expiry": "achievements_expiry_epoch",
    "sisu_expiry": "sisu_expiry_epoch",
    "lic_expiry": "lic_expiry_epoch",
}
REQUIRED = ("device_token", "user_token", "xbl_token", "xbl_xuid")


# ---------------------------------------------------------------- MSA account

def signed_in():
    return _load_token() is not None


def _load_token():
    try:
        token = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return token if token.get("refresh_token") else None


def _write_account(path, data, mode=0o600):
    """Write a file of the account folder, which only we may enter."""
    C.ACCOUNT.mkdir(mode=0o700, parents=True, exist_ok=True)
    C.ACCOUNT.chmod(0o700)
    write_private(path, data, mode)


def _save_token(refresh_token):
    _write_account(TOKEN_FILE, json.dumps(
        {"refresh_token": refresh_token, "obtained": int(time.time())}).encode())


def login(on_code=None, cancel=None):
    """Device-code sign-in: the user opens a URL and types a short code.

    ``cancel`` is an optional threading.Event that stops the wait.
    """
    started = http_post_form(C.MSA_CONNECT, {
        "client_id": C.MSA_CLIENT_ID, "scope": C.MSA_SCOPE,
        "response_type": "device_code"})
    if "device_code" not in started:
        raise LolError("Microsoft did not start the sign-in: "
                       + str(started.get("error_description") or started.get("error") or started))
    url = started.get("verification_uri") or "https://www.microsoft.com/link"
    code = started.get("user_code")
    if on_code:
        on_code(url, code)
    else:
        info(f"Open {url} and enter the code  {code}")
    interval = max(int(started.get("interval") or 5), 1)
    deadline = time.time() + int(started.get("expires_in") or 900)
    while time.time() < deadline:
        if cancel is not None:
            if cancel.wait(interval):
                raise LolError("The Xbox Live sign-in was cancelled.")
        else:
            time.sleep(interval)
        answer = http_post_form(C.MSA_TOKEN, {
            "client_id": C.MSA_CLIENT_ID, "grant_type": "device_code",
            "device_code": started["device_code"]})
        error = answer.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        if error:
            raise LolError("Microsoft sign-in failed: "
                           + str(answer.get("error_description") or error))
        if answer.get("refresh_token"):
            _save_token(answer["refresh_token"])
            _forget_preauth()
            ok("Xbox Live account linked")
            return True
    raise LolError("The Microsoft sign-in timed out. Run the login again.")


def logout():
    TOKEN_FILE.unlink(missing_ok=True)
    _forget_preauth()
    # The game reads the token from the prefix's registry; remove that copy too.
    if (C.PFX / "system.reg").is_file():
        from .prefix import write_registry
        try:
            write_registry(None)
        except LolError as exc:
            warn(f"The game's copy of the sign-in stays in the Wine prefix until the "
                 f"next start: {exc}")
    ok("Xbox Live account unlinked")


def _forget_preauth():
    C.PREAUTH.unlink(missing_ok=True)
    clear_title_preauth()


def clear_title_preauth():
    C.TITLE_PREAUTH.unlink(missing_ok=True)
    C.TITLE_PREAUTH_FAILURE.unlink(missing_ok=True)


def refresh():
    """Trade the stored refresh token for fresh tokens; returns the access token.

    Microsoft rotates refresh tokens, so the new one replaces the old.
    Returns (access_token, refresh_token) or raises LolError.
    """
    token = _load_token()
    if not token:
        raise LolError("No Xbox Live account is linked. Run:  legends-on-linux login")
    answer = http_post_form(C.MSA_TOKEN, {
        "client_id": C.MSA_CLIENT_ID, "scope": C.MSA_SCOPE,
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"]})
    if not answer.get("refresh_token") or not answer.get("access_token"):
        raise LolError("Microsoft refused the stored sign-in ("
                       + str(answer.get("error_description") or answer.get("error") or "no token")
                       + "). Run:  legends-on-linux login")
    _save_token(answer["refresh_token"])
    return answer["access_token"], answer["refresh_token"]


# ---------------------------------------------------------------- Xbox Live chain

def _parse_expiry(raw):
    # Xbox sends 7 fractional digits; Python wants at most 6.
    text = re.sub(r"(\.\d{6})\d+", r"\1", raw.strip())
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    stamp = datetime.fromisoformat(text)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _with_epochs(payload):
    for iso, epoch in EPOCH_FIELDS.items():
        raw = payload.get(iso)
        try:
            payload[epoch] = str(int(_parse_expiry(raw).timestamp()))
        except (TypeError, ValueError, AttributeError):
            payload.pop(epoch, None)
    return payload


def _problems(payload, min_ttl=60):
    """Why a payload cannot be handed to WineGDK (empty list when it can)."""
    problems = [f for f in REQUIRED if not payload.get(f)]
    now = time.time()
    for iso in ("user_token_expiry", "xbl_token_expiry"):
        try:
            if _parse_expiry(payload[iso]).timestamp() <= now + min_ttl:
                problems.append(iso)
        except (KeyError, TypeError, ValueError, AttributeError):
            problems.append(iso)
    return problems


def _load_device_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        key = serialization.load_pem_private_key(DEVICE_KEY.read_bytes(), password=None)
        device_id = DEVICE_ID.read_text().strip()
        if device_id:
            return key, device_id
    except (OSError, ValueError):
        pass
    # Xbox Live expects one stable device identity across launches.
    key = ec.generate_private_key(ec.SECP256R1())
    device_id = "{" + str(uuid.uuid4()) + "}"
    _write_account(DEVICE_KEY, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    _write_account(DEVICE_ID, device_id.encode(), 0o644)
    return key, device_id


class _Signer:
    """Signs Xbox Live requests with the device's proof key."""

    def __init__(self, key):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        self._key, self._hashes, self._ec, self._decode = key, hashes, ec, decode_dss_signature
        numbers = key.public_key().public_numbers()
        self.x, self.y, self.d = numbers.x, numbers.y, key.private_numbers().private_value
        self.proof_key = {
            "alg": "ES256", "crv": "P-256", "kty": "EC", "use": "sig",
            "x": base64.b64encode(self.x.to_bytes(32, "big")).decode(),
            "y": base64.b64encode(self.y.to_bytes(32, "big")).decode()}

    def signature(self, method, path, body):
        # version(4) || ts(8) || r||s(64); the signed input separates every
        # field with a NUL (matches WineGDK's DeviceAuth_SignRequest).
        version = (1).to_bytes(4, "big")
        stamp = int((time.time() + 11644473600) * 1e7).to_bytes(8, "big")
        signed = (version + b"\0" + stamp + b"\0" + method.encode() + b"\0"
                  + path.encode() + b"\0" + b"\0" + body + b"\0")
        r, s = self._decode(self._key.sign(signed, self._ec.ECDSA(self._hashes.SHA256())))
        return base64.b64encode(version + stamp + r.to_bytes(32, "big")
                                + s.to_bytes(32, "big")).decode()

    def bcrypt_blob(self):
        # BCRYPT_ECCPRIVATE_BLOB for BCryptImportKeyPair in xgameruntime.dll.
        return ((0x32534345).to_bytes(4, "little") + (32).to_bytes(4, "little")
                + self.x.to_bytes(32, "big") + self.y.to_bytes(32, "big")
                + self.d.to_bytes(32, "big"))

    def post(self, url, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "User-Agent": "XAL Xbox Live Game (Windows; SDK; 1.0.0.0)",
            "Content-Type": "application/json",
            "x-xbl-contract-version": "1",
            "Signature": self.signature("POST", urlparse(url).path, data)})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, {"XErr": exc.headers.get("x-err"), "body": exc.read()[:200]}
        except (OSError, ValueError) as exc:
            return 0, {"error": str(exc)}


def _claims(auth):
    try:
        return auth["DisplayClaims"]["xui"][0]
    except (KeyError, IndexError, TypeError):
        return {}


def preauth(force=False):
    """Refresh the account and mint the Xbox Live chain into C.PREAUTH.

    Returns the Wine path of the file, or raises LolError.
    """
    cached = _read_preauth(C.PREAUTH)
    if not force and cached and not _problems(cached, REUSE_MARGIN):
        info("Xbox Live: reusing the cached sign-in")
        return wine_path(C.PREAUTH)

    access_token, _refresh = refresh()
    _write_account(C.PREAUTH, json.dumps(_mint_preauth(access_token)).encode())
    return wine_path(C.PREAUTH)


def _read_preauth(path):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _title_ready(payload, fallback):
    if (
        payload.get("xbl_xuid") != fallback.get("xbl_xuid")
        or not payload.get("xbl_uhs")
        or _problems(payload, TITLE_REUSE_MARGIN)
    ):
        return False
    deadline = time.time() + TITLE_REUSE_MARGIN
    for token, user_hash, expiry in TITLE_AUDIENCES:
        if not (fallback.get(token) or payload.get(token)):
            continue
        if not payload.get(token) or not payload.get(user_hash):
            return False
        try:
            if _parse_expiry(payload[expiry]).timestamp() <= deadline:
                return False
        except (KeyError, TypeError, ValueError, AttributeError):
            return False
    return True


def _mint_title_in_worker(xuid):
    # A socket timeout alone cannot bound the entire series of requests.
    environment = os.environ.copy()
    python_path = [str(Path(__file__).resolve().parent.parent)]
    if environment.get("PYTHONPATH"):
        python_path.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(python_path)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "legends_on_linux.auth"],
            input=json.dumps(xuid), text=True, capture_output=True,
            timeout=TITLE_ATTEMPT_TIMEOUT, env=environment, check=True,
            cwd=python_path[0],  # -m puts the current folder first on sys.path
        )
    except subprocess.TimeoutExpired as exc:
        raise LolError("Legends Xbox title sign-in timed out.") from exc
    except subprocess.CalledProcessError as exc:
        # The last traceback line can quote a reply; name only the exception.
        lines = (exc.stderr or "").strip().splitlines()
        kind = re.match(r"[A-Za-z_][\w.]*(?=:|$)", lines[-1]) if lines else None
        raise LolError("The Legends Xbox title sign-in helper stopped unexpectedly ("
                       + (kind.group() if kind else f"exit {exc.returncode}") + ").") from exc
    if not result.stdout.strip():
        raise LolError("The Legends Xbox title sign-in helper returned nothing.")
    reply = json.loads(result.stdout)
    if "error" in reply:
        raise LolError(reply["error"])
    return reply["payload"]


def _title_worker():
    from . import store

    try:
        access_token, device_rps = store.xbox_tickets()
        payload = _mint_preauth(access_token, device_rps=device_rps, expected_xuid=json.load(sys.stdin))
    except LolError as exc:
        print(json.dumps({"error": str(exc)}))
    else:
        print(json.dumps({"payload": payload}))


def game_preauth():
    """Prefer title-scoped Xbox credentials for the linked Xbox player."""
    from . import store

    fallback_path = preauth()
    try:
        fallback = _read_preauth(C.PREAUTH)
        if not fallback.get("xbl_xuid") or not store.signed_in():
            return fallback_path

        if _title_ready(_read_preauth(C.TITLE_PREAUTH), fallback):
            return wine_path(C.TITLE_PREAUTH)

        try:
            last_failure = C.TITLE_PREAUTH_FAILURE.stat().st_mtime
        except FileNotFoundError:
            last_failure = 0
        elapsed = time.time() - last_failure
        if 0 <= elapsed < TITLE_FAILURE_COOLDOWN:
            minutes = max(1, round((TITLE_FAILURE_COOLDOWN - elapsed) / 60))
            warn("Using the linked Xbox sign-in after a recent title sign-in failure. "
                 "Online multiplayer may be unavailable. The launcher tries again in about "
                 f"{minutes} minute{'' if minutes == 1 else 's'}, or right away after a new sign-in.")
            return fallback_path

        payload = _mint_title_in_worker(fallback["xbl_xuid"])
        if not _title_ready(payload, fallback):
            raise LolError("Legends Xbox title credentials were incomplete or expire too soon.")
        _write_account(C.TITLE_PREAUTH, json.dumps(payload).encode())
        C.TITLE_PREAUTH_FAILURE.unlink(missing_ok=True)
        return wine_path(C.TITLE_PREAUTH)
    except Exception as exc:
        # Title authorization is optional. Keep launching with the ordinary
        # sign-in even for malformed responses or interrupted HTTP reads.
        try:
            _write_account(C.TITLE_PREAUTH_FAILURE, b"")
        except OSError:
            pass
        detail = str(exc) if isinstance(exc, LolError) else "Xbox title sign-in could not be completed."
        warn(f"{detail} Using the linked Xbox sign-in. Online multiplayer may be unavailable.")
        return fallback_path


def _mint_preauth(access_token, *, device_rps=None, expected_xuid=None):
    key, device_id = _load_device_key()
    signer = _Signer(key)
    client_id = C.TITLE_MSA_CLIENT_ID if device_rps else C.MSA_CLIENT_ID
    device_properties = {"AuthMethod": "ProofOfPossession", "Id": device_id}
    if device_rps:
        device_properties = {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
                             "RpsTicket": "d=" + device_rps}

    status, device = signer.post("https://device.auth.xboxlive.com/device/authenticate", {
        "RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT",
        "Properties": {**device_properties,
                       "DeviceType": "Win32", "Version": "10.0.22631",
                       "ProofKey": signer.proof_key}})
    if status != 200 or not device.get("Token"):
        raise LolError(f"Xbox Live device sign-in failed (HTTP {status}).")

    status, user = signer.post("https://user.auth.xboxlive.com/user/authenticate", {
        "RelyingParty": "http://auth.xboxlive.com", "TokenType": "JWT",
        "Properties": {"AuthMethod": "RPS", "SiteName": "user.auth.xboxlive.com",
                       "RpsTicket": "t=" + access_token}})
    if status != 200 or not user.get("Token"):
        raise LolError(f"Xbox Live user sign-in failed (HTTP {status}).")

    def xsts(rp, device_bound=False):
        props = {"SandboxId": "RETAIL", "UserTokens": [user["Token"]]}
        if device_bound:
            props.update(DeviceToken=device["Token"], ProofKey=signer.proof_key)
        code, answer = signer.post("https://xsts.auth.xboxlive.com/xsts/authorize",
                                   {"RelyingParty": rp, "TokenType": "JWT", "Properties": props})
        return answer if code == 200 and answer.get("Token") else None

    def sisu(rp, require_title=False):
        code, answer = signer.post("https://sisu.xboxlive.com/authorize", {
            "AccessToken": "t=" + access_token, "AppId": client_id,
            "deviceToken": device["Token"], "Sandbox": "RETAIL",
            "UseModernGamertag": True, "SiteName": "user.auth.xboxlive.com",
            "RelyingParty": rp, "OfferTermsAcceptance": True, "AcceptOffers": True,
            "ProofKey": signer.proof_key})
        token = answer.get("AuthorizationToken") if code == 200 else None
        if require_title:
            title = answer.get("TitleToken")
            if not isinstance(title, dict) or not title.get("Token"):
                return None
        return token if isinstance(token, dict) and token.get("Token") else None

    def authorize(rp):
        # SISU is what a GDK title uses; XSTS covers the accounts it refuses.
        return sisu(rp) or xsts(rp, True) or xsts(rp) or {}

    achievements = xsts(C.RP_XBOXLIVE) or {}
    profile = sisu(C.RP_XBOXLIVE, require_title=True) if device_rps else authorize(C.RP_XBOXLIVE)
    if device_rps and not profile:
        raise LolError("Xbox Live did not authorize the Legends title for this account.")
    claims = _claims(profile)
    if expected_xuid and claims.get("xid") != expected_xuid:
        raise LolError("The Microsoft Store and Xbox Live accounts differ.")
    playfab = authorize(C.RP_PLAYFAB)
    licensing = authorize(C.RP_LICENSING)

    out = {
        "device_id": device_id,
        "ecc_private_blob_b64": base64.b64encode(signer.bcrypt_blob()).decode(),
        "device_token": device["Token"],
        "device_token_expiry": device.get("NotAfter", ""),
        "user_token": user["Token"],
        "user_token_expiry": user.get("NotAfter", ""),
        "xbl_token": profile.get("Token"),
        "xbl_token_expiry": profile.get("NotAfter", ""),
        "xbl_xuid": claims.get("xid"),
        "xbl_gamertag": claims.get("gtg"),
        "xbl_age_group": claims.get("agg"),
        "xbl_uhs": claims.get("uhs"),
        "obtained": int(time.time()),
    }
    for claim, field in (("mgt", "xbl_modern_gamertag"), ("mgs", "xbl_modern_gamertag_suffix"),
                         ("umg", "xbl_unique_modern_gamertag")):
        if isinstance(claims.get(claim), str):
            out[field] = claims[claim]
    if "prv" in claims:
        privileges = sorted({int(p) for p in re.split(r"[\s,]+", str(claims["prv"]).strip())
                             if p.isdigit() and len(p) <= 10})
        out["xbl_privileges"] = " ".join(map(str, privileges))
    if achievements.get("Token") and _claims(achievements).get("uhs"):
        out.update(achievements_token=achievements["Token"],
                   achievements_uhs=str(int(_claims(achievements)["uhs"])),
                   achievements_expiry=achievements.get("NotAfter", ""))
    if playfab.get("Token"):
        out.update(sisu_rp=C.RP_PLAYFAB, sisu_token=playfab["Token"],
                   sisu_uhs=_claims(playfab).get("uhs"), sisu_expiry=playfab.get("NotAfter", ""))
    if licensing.get("Token"):
        out.update(lic_rp=C.RP_LICENSING, lic_token=licensing["Token"],
                   lic_uhs=_claims(licensing).get("uhs"), lic_expiry=licensing.get("NotAfter", ""))
    _with_epochs(out)

    problems = _problems(out)
    if problems:
        raise LolError("Xbox Live sign-in is incomplete (" + ", ".join(problems) + ").")
    got = ["device", "user", "profile"] + [n for n, a in (("PlayFab", playfab),
                                                         ("licensing", licensing)) if a.get("Token")]
    ok(f"Xbox Live: signed in as {out.get('xbl_gamertag') or out['xbl_xuid']} ({', '.join(got)})")
    if not playfab.get("Token"):
        warn("Xbox Live: no PlayFab token; the game will try to get one itself.")
    return out


def gamertag():
    """The gamertag of the last successful Xbox Live sign-in, if known."""
    try:
        cached = json.loads(C.PREAUTH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cached.get("xbl_gamertag") or None


def current_refresh_token():
    token = _load_token()
    return token["refresh_token"] if token else None


def wine_path(path):
    return "Z:" + str(path).replace("/", "\\")


if __name__ == "__main__":
    _title_worker()
