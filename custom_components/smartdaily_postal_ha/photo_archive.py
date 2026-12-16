"""Download package photos to a private folder for permanent archival.

The upstream Smartdaily API returns Google Cloud Storage signed URLs that expire
after ~15 minutes. Once a package is removed from the API list, its photo is lost.
This module saves a local copy on first sight so historical photos remain viewable.

Photos (parcel labels: names, addresses) live in /config/smartdaily_package_photos,
outside /config/www, so Home Assistant never serves them without a login. The
dashboard reads them through the login-protected view in photo_view.py.
"""

import asyncio
import io
import logging
import os
import re
import tempfile
from typing import List, Set

import aiohttp
from PIL import Image

_LOGGER = logging.getLogger(__name__)

PRIVATE_DIR_NAME = "smartdaily_package_photos"
PHOTO_DIR = os.path.join("/config", PRIVATE_DIR_NAME)
# Before 0.9.0 photos lived here, served to anyone at /local/packages/<pd_id>.jpg.
LEGACY_PUBLIC_DIR = os.path.join("www", "packages")
DOWNLOAD_TIMEOUT = 15  # seconds per photo
# Smartdaily IDs are opaque. Restrict only path-unsafe or implausibly short/long
# values; the service has already used both hexadecimal and base-36 suffixes.
PD_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")


async def archive_photos(hass, all_packages: List[dict]) -> Set[str]:
    """Download any package photos that aren't already on disk.

    Best-effort: individual failures do not raise. Safe to call repeatedly;
    files already present are skipped without re-downloading. Returns the set of
    pd_ids that have a local file after the archival attempt.
    """
    try:
        await hass.async_add_executor_job(_ensure_dir)
    except Exception as exc:
        _LOGGER.warning("Could not create photo dir %s: %s", PHOTO_DIR, exc)
        return set()

    archived: Set[str] = set()
    timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for entry in all_packages:
            pkg = entry.get("package") or {}
            pd_id = pkg.get("pd_id")
            url = pkg.get("postal_img")
            if not (pd_id and url):
                continue
            if not PD_ID_RE.fullmatch(str(pd_id)):
                _LOGGER.warning("Ignoring package photo with invalid pd_id %r", pd_id)
                continue
            path = os.path.join(PHOTO_DIR, f"{pd_id}.jpg")
            if await hass.async_add_executor_job(_photo_is_decodable, path):
                archived.add(pd_id)
                continue
            if await _download_one(session, url, path, pd_id):
                archived.add(pd_id)
    return archived


async def _download_one(session: aiohttp.ClientSession, url: str, path: str, pd_id: str) -> bool:
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                _LOGGER.debug("Photo %s HTTP %s", pd_id, resp.status)
                return False
            data = await resp.read()
    except Exception as exc:
        _LOGGER.debug("Photo %s fetch failed: %s", pd_id, exc)
        return False

    try:
        await asyncio.to_thread(_atomic_commit_photo, path, data)
        _LOGGER.info("Archived package photo %s (%d bytes)", pd_id, len(data))
        return True
    except Exception as exc:
        _LOGGER.warning("Photo %s write failed: %s", pd_id, exc)
        return False


def _ensure_dir() -> None:
    os.makedirs(PHOTO_DIR, exist_ok=True)


def migrate_public_archive(config_dir: str, symlink=os.symlink, islink=os.path.islink) -> dict:
    """Move photos out of www/packages, then leave a link there for older readers.

    Runs in the executor at setup. Files are moved (never deleted) with os.replace
    on the same filesystem; a file that already exists privately is left where it
    is. Only when www/packages is empty does it become a relative symlink to the
    private folder, so path-based readers (the LINE photo proxy add-on) keep
    working while Home Assistant's /local route refuses files that resolve outside
    www. Idempotent; a host that cannot create links still gets the move.
    """
    private = os.path.join(config_dir, PRIVATE_DIR_NAME)
    legacy = os.path.join(config_dir, LEGACY_PUBLIC_DIR)
    result = {"moved": 0, "kept": [], "linked": False}
    os.makedirs(private, exist_ok=True)
    if islink(legacy):
        return result
    if os.path.isdir(legacy):
        for name in sorted(os.listdir(legacy)):
            source = os.path.join(legacy, name)
            target = os.path.join(private, name)
            if not os.path.isfile(source) or os.path.lexists(target):
                result["kept"].append(name)
                continue
            os.replace(source, target)
            result["moved"] += 1
        if result["kept"]:
            _LOGGER.warning(
                "Left %d item(s) in %s (already present privately or not a file): %s",
                len(result["kept"]), legacy, ", ".join(result["kept"]),
            )
            return result
        os.rmdir(legacy)
    elif os.path.lexists(legacy) or not os.path.isdir(os.path.dirname(legacy)):
        return result
    try:
        symlink(os.path.join("..", PRIVATE_DIR_NAME), legacy, target_is_directory=True)
        result["linked"] = True
    except OSError as exc:
        _LOGGER.warning("Could not link %s to the private photo folder: %s", legacy, exc)
    return result


def _verify_image_bytes(data: bytes) -> None:
    """Fully decode an upstream image before it can become the live archive."""
    if not data:
        raise ValueError("empty photo response")
    with Image.open(io.BytesIO(data)) as image:
        image.load()


def _photo_is_decodable(path: str) -> bool:
    """Reject partial/corrupt archives so a later poll can repair them."""
    try:
        with Image.open(path) as image:
            image.load()
        return True
    except Exception:  # Pillow has several format-specific decode exceptions.
        return False


def _atomic_commit_photo(path: str, data: bytes) -> None:
    """Validate and fsync a temporary file before atomically publishing it."""
    _verify_image_bytes(data)
    directory = os.path.dirname(path)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=directory,
            prefix=f".{os.path.basename(path)}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            temp_file.write(data)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, path)
        temp_path = None
        if hasattr(os, "O_DIRECTORY"):
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
