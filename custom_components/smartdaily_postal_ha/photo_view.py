"""Login-protected HTTP view for archived package photos.

Home Assistant checks the login before calling get(): a bearer token, or a
signed path (`auth/sign_path`) for <img> tags in the dashboard.
"""

import asyncio
import os

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from .photo_archive import PD_ID_RE, PHOTO_DIR

PHOTO_URL_PREFIX = "/api/smartdaily_postal_ha/photo/"


def photo_url(pd_id: str) -> str:
    """Return the dashboard path of a package photo."""
    return f"{PHOTO_URL_PREFIX}{pd_id}.jpg"


class PackagePhotoView(HomeAssistantView):
    """Serve /api/smartdaily_postal_ha/photo/<pd_id>.jpg to logged-in users only."""

    url = PHOTO_URL_PREFIX + "{pd_id}.jpg"
    name = "api:smartdaily_postal_ha:photo"
    requires_auth = True

    def __init__(self, photo_dir: str = PHOTO_DIR) -> None:
        self._photo_dir = photo_dir

    async def get(self, request, pd_id: str):
        """Return the archived JPEG, or 404 for anything else."""
        if not PD_ID_RE.fullmatch(pd_id):
            return web.Response(status=404)
        path = os.path.join(self._photo_dir, f"{pd_id}.jpg")
        exists = await asyncio.get_running_loop().run_in_executor(None, os.path.isfile, path)
        if not exists:
            return web.Response(status=404)
        return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})
