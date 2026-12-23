"""Look up Minecraft Java accounts at Mojang."""

import base64
import json
import re
import uuid
from urllib.parse import urlparse

import requests

from app.utils.logger import RankingLogger

logging = RankingLogger(__name__).get_logger()

NAME_PATTERN = re.compile(r"[A-Za-z0-9_]{3,16}")
PROFILE_URL = "https://api.mojang.com/users/profiles/minecraft/{}"
SESSION_URL = "https://sessionserver.mojang.com/session/minecraft/profile/{}"
TEXTURE_HOST = "textures.minecraft.net"
TIMEOUT_SECONDS = 5
# Skins are 64x64 PNGs of a few kB; the column holds 64 kB.
MAX_SKIN_BYTES = 24_000


class MinecraftLookupError(Exception):
    """Mojang could not be asked, so nothing is known about the name."""


def find_account(name):
    """Return {'uuid', 'name'} for a player name, or None if nobody has it."""
    try:
        response = requests.get(PROFILE_URL.format(name), timeout=TIMEOUT_SECONDS)
        if response.status_code in (204, 404):
            return None
        response.raise_for_status()
        account = response.json()
        return {"uuid": str(uuid.UUID(account["id"])), "name": str(account["name"])[:16]}
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        logging.error(f"Minecraft lookup failed: {error}")
        raise MinecraftLookupError from error


def fetch_skin(account_uuid):
    """The skin as a data URL, so visitors never load anything from Mojang.

    Only decoration: None when it is not available.
    """
    try:
        response = requests.get(SESSION_URL.format(account_uuid.replace("-", "")), timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        encoded = next(item["value"] for item in response.json()["properties"] if item["name"] == "textures")
        address = urlparse(json.loads(base64.b64decode(encoded))["textures"]["SKIN"]["url"])
        if address.hostname != TEXTURE_HOST:
            return None
        image = requests.get(
            f"https://{TEXTURE_HOST}{address.path}", timeout=TIMEOUT_SECONDS, allow_redirects=False,
        )
        image.raise_for_status()
        if not image.content.startswith(b"\x89PNG") or len(image.content) > MAX_SKIN_BYTES:
            return None
        return "data:image/png;base64," + base64.b64encode(image.content).decode()
    except (requests.RequestException, StopIteration, KeyError, TypeError, ValueError) as error:
        logging.warning(f"Minecraft skin not available: {error}")
        return None
