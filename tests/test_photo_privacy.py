"""Package photos must not be downloadable without a Home Assistant login.

Before 0.9.0 the archive lived in /config/www/packages, which Home Assistant
serves to anyone at /local/packages/<pd_id>.jpg. Once HA is reachable from the
internet (Tailscale Funnel), that meant parcel labels were public.
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest
from aiohttp import web

from custom_components.smartdaily_postal_ha import DOMAIN, async_setup_entry
from custom_components.smartdaily_postal_ha import photo_archive
from custom_components.smartdaily_postal_ha.photo_view import PackagePhotoView, photo_url
from custom_components.smartdaily_postal_ha.sensor import PackageHistorySensor

PD_ID = "260811328168df0"


class FakeLinks:
    """Records symlink calls: Windows test hosts may not create real symlinks."""

    def __init__(self):
        self.links = {}

    def symlink(self, target, path, target_is_directory=False):
        assert target_is_directory is True
        self.links[os.path.normpath(path)] = target

    def islink(self, path):
        return os.path.normpath(path) in self.links


def make_config(tmp_path, photos=(PD_ID,)):
    config = tmp_path / "config"
    legacy = config / "www" / "packages"
    legacy.mkdir(parents=True)
    for pd_id in photos:
        (legacy / f"{pd_id}.jpg").write_bytes(pd_id.encode())
    return config


def test_archive_is_not_under_the_public_www_folder():
    assert "www" not in Path(photo_archive.PHOTO_DIR).parts
    assert Path(photo_archive.PHOTO_DIR).name == photo_archive.PRIVATE_DIR_NAME


def test_migration_moves_every_photo_out_of_www_and_links_the_old_path(tmp_path):
    config = make_config(tmp_path, photos=(PD_ID, "26092474112uvpp"))
    links = FakeLinks()

    result = photo_archive.migrate_public_archive(
        str(config), symlink=links.symlink, islink=links.islink
    )

    private = config / photo_archive.PRIVATE_DIR_NAME
    assert sorted(p.name for p in private.iterdir()) == [f"{PD_ID}.jpg", "26092474112uvpp.jpg"]
    assert (private / f"{PD_ID}.jpg").read_bytes() == PD_ID.encode()
    assert result == {"moved": 2, "kept": [], "linked": True}
    # The LINE photo proxy add-on still reads /config/www/packages: keep that path
    # alive as a relative link. HA's /local refuses files that resolve outside www.
    legacy = config / "www" / "packages"
    assert links.links == {os.path.normpath(str(legacy)): os.path.join("..", photo_archive.PRIVATE_DIR_NAME)}
    assert not legacy.exists()


def test_migration_is_idempotent_once_linked(tmp_path):
    config = make_config(tmp_path)
    links = FakeLinks()
    photo_archive.migrate_public_archive(str(config), symlink=links.symlink, islink=links.islink)

    again = photo_archive.migrate_public_archive(
        str(config), symlink=links.symlink, islink=links.islink
    )

    assert again == {"moved": 0, "kept": [], "linked": False}
    assert len(links.links) == 1


def test_migration_never_overwrites_a_private_photo_and_keeps_the_public_copy(tmp_path):
    config = make_config(tmp_path, photos=(PD_ID, "26092474112uvpp"))
    private = config / photo_archive.PRIVATE_DIR_NAME
    private.mkdir()
    (private / f"{PD_ID}.jpg").write_bytes(b"already-private")
    links = FakeLinks()

    result = photo_archive.migrate_public_archive(
        str(config), symlink=links.symlink, islink=links.islink
    )

    assert (private / f"{PD_ID}.jpg").read_bytes() == b"already-private"
    assert (config / "www" / "packages" / f"{PD_ID}.jpg").read_bytes() == PD_ID.encode()
    assert result == {"moved": 1, "kept": [f"{PD_ID}.jpg"], "linked": False}
    assert links.links == {}


def test_migration_links_the_old_path_when_no_archive_exists_yet(tmp_path):
    config = tmp_path / "config"
    (config / "www").mkdir(parents=True)
    links = FakeLinks()

    result = photo_archive.migrate_public_archive(
        str(config), symlink=links.symlink, islink=links.islink
    )

    assert result == {"moved": 0, "kept": [], "linked": True}
    assert (config / photo_archive.PRIVATE_DIR_NAME).is_dir()


def test_migration_survives_a_host_that_cannot_create_links(tmp_path):
    config = make_config(tmp_path)

    def refuse(*_args, **_kwargs):
        raise OSError("symlinks not permitted")

    result = photo_archive.migrate_public_archive(str(config), symlink=refuse)

    assert result == {"moved": 1, "kept": [], "linked": False}
    assert (config / photo_archive.PRIVATE_DIR_NAME / f"{PD_ID}.jpg").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="real symlinks need a POSIX host")
def test_real_link_reads_through_for_the_proxy_add_on(tmp_path):
    config = make_config(tmp_path)

    photo_archive.migrate_public_archive(str(config))

    legacy_file = config / "www" / "packages" / f"{PD_ID}.jpg"
    assert legacy_file.read_bytes() == PD_ID.encode()
    assert os.path.realpath(legacy_file) == str(config / photo_archive.PRIVATE_DIR_NAME / f"{PD_ID}.jpg")


def test_history_sensor_points_photos_at_the_login_protected_view():
    entry = {"package": {"pd_id": PD_ID, "p_status": 1}, "parsed_time": None}

    assert PackageHistorySensor._enrich(entry)["photo_local"] == f"/api/smartdaily_postal_ha/photo/{PD_ID}.jpg"
    assert photo_url(PD_ID) == f"/api/smartdaily_postal_ha/photo/{PD_ID}.jpg"
    assert PackageHistorySensor._enrich({"package": {}, "parsed_time": None})["photo_local"] is None


def test_photo_view_requires_login_and_serves_only_archived_ids(tmp_path):
    (tmp_path / f"{PD_ID}.jpg").write_bytes(b"jpeg")
    view = PackagePhotoView(str(tmp_path))

    assert view.requires_auth is True
    assert view.url == "/api/smartdaily_postal_ha/photo/{pd_id}.jpg"

    ok = asyncio.run(view.get(object(), PD_ID))
    assert isinstance(ok, web.FileResponse)
    assert Path(ok._path) == tmp_path / f"{PD_ID}.jpg"
    assert "private" in ok.headers["Cache-Control"]

    assert asyncio.run(view.get(object(), "26092474112uvpp")).status == 404
    assert asyncio.run(view.get(object(), "../../secrets")).status == 404


def test_setup_registers_the_view_once_and_migrates_first(tmp_path):
    calls = []

    class Http:
        def register_view(self, view):
            calls.append(("view", type(view).__name__))

    class ConfigEntries:
        async def async_forward_entry_setups(self, entry, platforms):
            calls.append(("forward", tuple(platforms)))

    class Services:
        def has_service(self, domain, service):
            return True

    class Config:
        config_dir = str(tmp_path)

    class Hass:
        def __init__(self):
            self.data = {}
            self.http = Http()
            self.config_entries = ConfigEntries()
            self.services = Services()
            self.config = Config()

        async def async_add_executor_job(self, func, *args):
            calls.append(("executor", func.__name__))
            return func(*args)

    hass = Hass()
    asyncio.run(async_setup_entry(hass, object()))
    asyncio.run(async_setup_entry(hass, object()))

    assert calls.count(("view", "PackagePhotoView")) == 1
    assert calls.count(("executor", "migrate_public_archive")) == 1
    assert calls.index(("executor", "migrate_public_archive")) < calls.index(("forward", ("sensor", "camera")))
    assert hass.data[DOMAIN]["photo_view_registered"] is True
