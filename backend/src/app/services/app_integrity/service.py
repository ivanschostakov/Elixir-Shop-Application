import logging
import math
import re
import secrets
import time
import cbor2
import google.auth
import httpx

from datetime import timedelta
from typing import Any
from urllib.parse import quote
from anyio import to_thread
from fastapi import Depends, HTTPException, Request
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request as GoogleAuthRequest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from config import ufa_now
from src.app.modules.auth.dependencies import get_current_user
from src.app.services.auth.service import verify_telegram_init_data_for_user
from src.database import get_db
from src.database.models import AppAttestKey, AppIntegrityChallenge, User

from .captcha import NATIVE_PLATFORMS, captcha_verified, native_platform
from .common import csv_values, is_truthy_verdict, sha256
from .constants import (
    APP_INTEGRITY_ACTION_HEADER,
    APP_INTEGRITY_ANDROID_ALLOWED_DEVICE_VERDICTS,
    APP_INTEGRITY_ANDROID_CERT_SHA256_DIGESTS,
    APP_INTEGRITY_ANDROID_PACKAGE_NAME,
    APP_INTEGRITY_CHALLENGE_TTL_SECONDS,
    APP_INTEGRITY_EXEMPT_USER_IDS,
    APP_INTEGRITY_IOS_BUNDLE_ID,
    APP_INTEGRITY_IOS_TEAM_ID,
    APP_INTEGRITY_KEY_ID_HEADER,
    APP_INTEGRITY_PLATFORM_HEADER,
    APP_INTEGRITY_REQUEST_HASH_HEADER,
    APP_INTEGRITY_TOKEN_HEADER,
    APP_INTEGRITY_TOKEN_MAX_AGE_SECONDS,
    APP_INTEGRITY_VERIFIER_TIMEOUT_SECONDS,
    APP_INTEGRITY_VERIFIER_URL,
    PLAY_INTEGRITY_SCOPE,
)
from .ios_verifier import verify_ios_assertion_signature, verify_ios_attestation_object
from .types import AppIntegrityVerifierUnavailable

log = logging.getLogger(__name__)

_google_credentials: Any | None = None
_google_quota_until = 0.0
IOS_ASSERTION_GRANT_PREFIX = "ios-grant:"


def _android_unavailable(reason: str, retry_after: int = 30) -> HTTPException:
    log.warning("Android Play verification unavailable: %s", reason)
    return HTTPException(503, {"code": "android_verifier_unavailable",
        "message": "Google Play verification is temporarily unavailable. Please try again later.",
        "retry_after_seconds": retry_after}, headers={"Retry-After": str(retry_after)})


def app_integrity_exempt_for_user(user: User | None) -> bool:
    return (
        user is not None
        and getattr(user, "is_active", False) is True
        and str(user.id) in APP_INTEGRITY_EXEMPT_USER_IDS
    )


def _ios_grant_purpose(key_id: str) -> str:
    """Bind permits to a key within the existing 32-character purpose column."""
    return sha256(("ios_verified:" + key_id).encode()).hex()[:32]


def _google_access_token_sync() -> str:
    global _google_credentials
    if _google_credentials is None: _google_credentials, _ = google.auth.default(scopes=[PLAY_INTEGRITY_SCOPE])
    if not _google_credentials.valid or _google_credentials.expired or not _google_credentials.token: _google_credentials.refresh(GoogleAuthRequest())
    return _google_credentials.token


async def _get_google_access_token() -> str:
    try: return await to_thread.run_sync(_google_access_token_sync)
    except GoogleAuthError as exc: raise AppIntegrityVerifierUnavailable("google credentials unavailable") from exc


async def _decode_android_integrity_token(token: str) -> dict[str, Any]:
    global _google_quota_until
    if not APP_INTEGRITY_ANDROID_PACKAGE_NAME: raise AppIntegrityVerifierUnavailable("android package not configured")
    remaining = math.ceil(_google_quota_until - time.monotonic())
    if remaining > 0:
        raise _android_unavailable("quota cooldown", remaining)
    access_token = await _get_google_access_token()
    package_name = quote(APP_INTEGRITY_ANDROID_PACKAGE_NAME, safe="")
    url = f"https://playintegrity.googleapis.com/v1/{package_name}:decodeIntegrityToken"

    try:
        async with httpx.AsyncClient(timeout=APP_INTEGRITY_VERIFIER_TIMEOUT_SECONDS) as client: response = await client.post(url, headers={"Authorization": f"Bearer {access_token}"}, json={"integrity_token": token})
    except httpx.HTTPError as exc: raise AppIntegrityVerifierUnavailable("google play integrity request failed") from exc

    if response.status_code == 429:
        delay = response.headers.get("Retry-After", "")
        seconds = int(delay) if delay.isascii() and delay.isdigit() and len(delay) <= 7 else 60
        seconds = max(5, min(seconds, 86400))
        _google_quota_until = max(_google_quota_until, time.monotonic() + seconds)
        raise _android_unavailable("google HTTP 429", seconds)
    if response.status_code in {401, 403, 404, 408} or response.status_code >= 500:
        raise _android_unavailable(f"google HTTP {response.status_code}")
    if response.status_code >= 400:
        log.warning("Google Play Integrity rejected token status=%s", response.status_code)
        raise HTTPException(403, {"code": "android_proof_invalid", "message": "App verification failed."})

    try:
        result = response.json()
    except ValueError as exc:
        raise _android_unavailable("invalid Google response") from exc
    if not isinstance(result, dict) or not isinstance(result.get("tokenPayloadExternal"), dict):
        raise _android_unavailable("missing Google payload")
    return result


def _is_android_payload_fresh(timestamp_millis: Any) -> bool:
    try: token_timestamp = int(timestamp_millis) / 1000
    except (TypeError, ValueError): return False
    age_seconds = time.time() - token_timestamp
    return -30 <= age_seconds <= APP_INTEGRITY_TOKEN_MAX_AGE_SECONDS


async def _verify_android_play_integrity(token: str, request_hash: str) -> tuple[bool, str | None]:
    if not APP_INTEGRITY_ANDROID_PACKAGE_NAME: return False, "android package not configured"
    payload = (await _decode_android_integrity_token(token)).get("tokenPayloadExternal")
    if not isinstance(payload, dict): return False, "empty google verdict"

    request_details = payload.get("requestDetails") if isinstance(payload.get("requestDetails"), dict) else {}
    app_integrity = payload.get("appIntegrity") if isinstance(payload.get("appIntegrity"), dict) else {}
    device_integrity = payload.get("deviceIntegrity") if isinstance(payload.get("deviceIntegrity"), dict) else {}

    if request_details.get("requestPackageName") != APP_INTEGRITY_ANDROID_PACKAGE_NAME: return False, "android request package mismatch"
    if request_details.get("requestHash") != request_hash: return False, "android request hash mismatch"
    if not _is_android_payload_fresh(request_details.get("timestampMillis")): return False, "android token expired"

    recognition = app_integrity.get("appRecognitionVerdict")
    if recognition == "UNRECOGNIZED_VERSION":
        version = str(app_integrity.get("versionCode", ""))
        log.info("Google Play did not recognize Android build version_code=%s",
                 version if re.fullmatch(r"[0-9]{1,10}", version) else "unknown")
        return False, "android app unrecognized version"
    if recognition != "PLAY_RECOGNIZED": return False, "android app not evaluated"
    if app_integrity.get("packageName") != APP_INTEGRITY_ANDROID_PACKAGE_NAME: return False, "android app package mismatch"

    allowed_cert_digests = csv_values(APP_INTEGRITY_ANDROID_CERT_SHA256_DIGESTS)
    digests = app_integrity.get("certificateSha256Digest")
    def fingerprints(values):
        return {d[:43] for d in values if isinstance(d, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}=?", d)}
    allowed = fingerprints(allowed_cert_digests)
    if not allowed:
        raise _android_unavailable("missing or malformed Android signing fingerprint")
    if not isinstance(digests, list) or allowed.isdisjoint(fingerprints(digests)):
        return False, "android cert digest mismatch"

    allowed_device_verdicts = csv_values(APP_INTEGRITY_ANDROID_ALLOWED_DEVICE_VERDICTS)
    labels = device_integrity.get("deviceRecognitionVerdict")
    verdict_device_labels = {v for v in labels if isinstance(v, str)} if isinstance(labels, list) else set()
    if allowed_device_verdicts and not allowed_device_verdicts.intersection(verdict_device_labels): return False, "android device integrity failed"

    return True, None


async def create_app_integrity_challenge(db: AsyncSession, *, user_id: int, platform: str, purpose: str, action: str | None = None) -> AppIntegrityChallenge:
    challenge = AppIntegrityChallenge(user_id=user_id, challenge=secrets.token_urlsafe(32), platform=platform, purpose=purpose, action=action, expires_at=ufa_now() + timedelta(seconds=APP_INTEGRITY_CHALLENGE_TTL_SECONDS))
    db.add(challenge)
    await db.commit()
    await db.refresh(challenge)
    return challenge


async def _consume_app_integrity_challenge(db: AsyncSession, *, user_id: int, platform: str, purpose: str, challenge: str, action: str | None = None) -> AppIntegrityChallenge | None:
    stmt = (select(AppIntegrityChallenge).where(AppIntegrityChallenge.user_id == user_id, AppIntegrityChallenge.platform == platform, AppIntegrityChallenge.purpose == purpose, AppIntegrityChallenge.challenge == challenge, AppIntegrityChallenge.consumed_at.is_(None), AppIntegrityChallenge.expires_at > ufa_now()).with_for_update())
    if action is None: stmt = stmt.where(AppIntegrityChallenge.action.is_(None))
    else: stmt = stmt.where(AppIntegrityChallenge.action == action)

    challenge_record = (await db.execute(stmt)).scalar_one_or_none()
    if challenge_record is None: return None

    challenge_record.consumed_at = ufa_now()
    return challenge_record


async def register_ios_app_attest_key(db: AsyncSession, *, user_id: int, key_id: str, challenge: str, attestation_object: str) -> AppAttestKey:
    challenge_record = await _consume_app_integrity_challenge(db, user_id=user_id, platform="ios", purpose="attestation", challenge=challenge)
    if challenge_record is None: raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid App Attest challenge")

    await db.commit()

    try: verification = verify_ios_attestation_object(key_id=key_id, challenge=challenge, attestation_object_b64=attestation_object)
    except (ValueError, cbor2.CBORDecodeError) as exc:
        log.warning("iOS App Attest registration rejected user_id=%s reason=%s", user_id, exc)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="App Attest verification failed") from exc

    existing_key = (await db.execute(select(AppAttestKey).where(AppAttestKey.key_id == key_id).with_for_update())).scalar_one_or_none()
    if existing_key is not None and existing_key.user_id != user_id: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="App Attest key is already registered")

    if existing_key is None:
        app_attest_key = AppAttestKey(user_id=user_id, key_id=key_id, public_key_pem=verification.public_key_pem, receipt_b64=verification.receipt_b64, environment=verification.environment, counter=0, is_active=True)
        db.add(app_attest_key)

    else:
        app_attest_key = existing_key
        app_attest_key.public_key_pem = verification.public_key_pem
        app_attest_key.receipt_b64 = verification.receipt_b64
        app_attest_key.environment = verification.environment
        app_attest_key.counter = 0
        app_attest_key.is_active = True

    await db.commit()
    await db.refresh(app_attest_key)
    return app_attest_key


async def _verify_ios_app_attest_assertion(db: AsyncSession, *, user_id: int, key_id: str | None, assertion: str, challenge: str, action: str) -> tuple[bool, str | None]:
    if not key_id: return False, "missing iOS key id"

    preverified = assertion.startswith(IOS_ASSERTION_GRANT_PREFIX)
    if preverified and assertion != IOS_ASSERTION_GRANT_PREFIX + challenge:
        return False, "invalid iOS assertion grant"
    purpose = _ios_grant_purpose(key_id) if preverified else "assertion"
    challenge_record = await _consume_app_integrity_challenge(db, user_id=user_id, platform="ios", purpose=purpose, challenge=challenge, action=action)
    if challenge_record is None: return False, "invalid iOS challenge"

    await db.commit()
    app_attest_key = (await db.execute(select(AppAttestKey).where(AppAttestKey.user_id == user_id, AppAttestKey.key_id == key_id,AppAttestKey.is_active.is_(True)).with_for_update())).scalar_one_or_none()
    if app_attest_key is None: return False, "unregistered iOS key"

    if preverified:
        # This single-use, user/action/key-bound permit already passed the strict
        # signature and counter checks before the client started its slow upload.
        await db.commit()
        return True, None

    try: assertion_counter = verify_ios_assertion_signature( public_key_pem=app_attest_key.public_key_pem, challenge=challenge, assertion_b64=assertion, key_id=key_id)
    except ValueError as exc:
        log.warning("iOS App Attest assertion rejected user_id=%s reason=%s", user_id, exc)
        return False, "invalid iOS assertion"

    except cbor2.CBORDecodeError as exc:
        log.warning("iOS App Attest assertion rejected user_id=%s reason=invalid cbor: %s", user_id, exc)
        return False, "invalid iOS assertion"

    if assertion_counter <= app_attest_key.counter: return False, "stale iOS assertion counter"
    app_attest_key.counter = assertion_counter
    await db.commit()
    return True, None


async def preverify_ios_app_attest_assertion(db: AsyncSession, *, user_id: int, key_id: str, assertion: str, challenge: str, action: str) -> AppIntegrityChallenge:
    if assertion.startswith(IOS_ASSERTION_GRANT_PREFIX):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A raw App Attest assertion is required")
    verified, reason = await _verify_ios_app_attest_assertion(db, user_id=user_id, key_id=key_id, assertion=assertion, challenge=challenge, action=action)
    if not verified:
        log.warning("iOS App Attest preverification rejected user_id=%s action=%s reason=%s", user_id, action, reason)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="App integrity check failed")
    return await create_app_integrity_challenge(db, user_id=user_id, platform="ios", purpose=_ios_grant_purpose(key_id), action=action)


async def _verify_with_remote_service(request: Request, *, action: str, token: str, platform: str, request_hash: str) -> bool:
    if not APP_INTEGRITY_VERIFIER_URL: return False
    body = {
        "token": token,
        "platform": platform,
        "action": action,
        "request_hash": request_hash,
        "key_id": request.headers.get(APP_INTEGRITY_KEY_ID_HEADER),
        "path": request.url.path,
        "method": request.method,
    }
    async with httpx.AsyncClient(timeout=APP_INTEGRITY_VERIFIER_TIMEOUT_SECONDS) as client:
        response = await client.post(APP_INTEGRITY_VERIFIER_URL, json=body)
        response.raise_for_status()
        return is_truthy_verdict(response.json())


async def verify_app_integrity_request(request: Request, *, action: str, db: AsyncSession | None = None, current_user: User | None = None) -> None:
    if app_integrity_exempt_for_user(current_user):
        log.info("App integrity exception user_id=%s action=%s", current_user.id, action)
        return
    token = (request.headers.get(APP_INTEGRITY_TOKEN_HEADER) or "").strip()
    platform = (request.headers.get(APP_INTEGRITY_PLATFORM_HEADER) or "").strip().lower()
    header_action = (request.headers.get(APP_INTEGRITY_ACTION_HEADER) or "").strip()
    request_hash = (request.headers.get(APP_INTEGRITY_REQUEST_HASH_HEADER) or "").strip()
    key_id = (request.headers.get(APP_INTEGRITY_KEY_ID_HEADER) or "").strip()

    if request.headers.get("x-app-integrity-captcha") == "1" and platform in NATIVE_PLATFORMS and platform == native_platform(request):
        session = getattr(request.state, "user_session", None)
        if db is not None and current_user is not None and session is not None and await captcha_verified(db, session, platform):
            return
        raise HTTPException(403, {"code": "app_captcha_required", "message": "Complete the app verification quiz"})

    reason: str | None = None
    verified = False

    if not token: reason = "missing token"
    elif platform not in {"ios", "android", "telegram"}: reason = "unsupported platform"
    elif header_action != action: reason = "action mismatch"
    elif platform == "telegram":
        if current_user is None: reason = "missing telegram user context"
        else: verified, reason = verify_telegram_init_data_for_user(token, current_user)
    elif not request_hash: reason = "missing request hash"
    else:
        try:
            if platform == "android" and APP_INTEGRITY_ANDROID_PACKAGE_NAME: verified, reason = await _verify_android_play_integrity(token, request_hash)
            elif platform == "ios" and APP_INTEGRITY_IOS_TEAM_ID and APP_INTEGRITY_IOS_BUNDLE_ID:
                if db is None or current_user is None: reason = "missing iOS verifier context"
                else: verified, reason = await _verify_ios_app_attest_assertion( db, user_id=current_user.id, key_id=key_id, assertion=token, challenge=request_hash, action=action)

            else:
                verified = await _verify_with_remote_service(request, action=action, token=token, platform=platform, request_hash=request_hash)
                if not verified and reason is None: reason = "verifier rejected token"

        except (AppIntegrityVerifierUnavailable, httpx.HTTPError) as exc:
            if platform == "android":
                raise _android_unavailable(type(exc).__name__) from exc
            log.exception("App integrity verifier unavailable action=%s path=%s", action, request.url.path)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="App integrity verifier is unavailable")

    if verified: return
    log.warning("App integrity check failed action=%s path=%s platform=%s reason=%s", action, request.url.path, platform or None, reason)
    if platform == "android":
        code, message = {
            "android app unrecognized version": ("android_app_unrecognized", "Update the app from Google Play."),
            "android app not evaluated": ("android_app_unevaluated", "Google Play could not evaluate this app."),
            "android device integrity failed": ("android_device_unverified", "Google Play could not verify this device."),
            "android cert digest mismatch": ("android_signing_mismatch", "The app signing certificate could not be verified. Contact support."),
        }.get(reason, ("android_proof_invalid", "App verification failed."))
        raise HTTPException(403, {"code": code, "message": message})
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="App integrity check failed")


def require_app_integrity(action: str):
    async def dependency(request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)) -> None: await verify_app_integrity_request(request, action=action, db=db, current_user=current_user)
    return dependency
