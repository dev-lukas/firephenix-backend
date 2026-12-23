import base64
import json
import unittest
from unittest.mock import MagicMock, patch

import requests

from app.utils import minecraft

UUID = "1080bb8d-bb1b-4a67-a478-5acf28f8af01"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


def answer(status=200, body=None, content=b""):
    response = MagicMock(status_code=status, content=content)
    response.json.return_value = body
    response.raise_for_status.side_effect = None if status < 400 else requests.HTTPError(str(status))
    return response


def textures(url):
    value = base64.b64encode(json.dumps({"textures": {"SKIN": {"url": url}}}).encode()).decode()
    return answer(body={"properties": [{"name": "textures", "value": value}]})


class FindAccountTests(unittest.TestCase):
    def find(self, **kwargs):
        with patch("app.utils.minecraft.requests.get", **kwargs):
            return minecraft.find_account("alduin86")

    def test_known_name_uses_mojangs_spelling_and_dashed_uuid(self):
        body = {"id": UUID.replace("-", ""), "name": "Alduin86"}
        self.assertEqual(self.find(return_value=answer(body=body)), {"uuid": UUID, "name": "Alduin86"})

    def test_unknown_name(self):
        self.assertIsNone(self.find(return_value=answer(404)))
        self.assertIsNone(self.find(return_value=answer(204)))

    def test_mojang_trouble_is_not_an_unknown_name(self):
        for trouble in (
            {"return_value": answer(500)}, {"return_value": answer(429)}, {"side_effect": requests.Timeout()},
            {"return_value": answer(body=[])}, {"return_value": answer(body={"id": "x", "name": "y"})},
        ):
            with self.subTest(trouble=trouble), self.assertRaises(minecraft.MinecraftLookupError):
                self.find(**trouble)


class FetchSkinTests(unittest.TestCase):
    def fetch(self, *answers):
        with patch("app.utils.minecraft.requests.get", side_effect=answers) as get:
            return minecraft.fetch_skin(UUID), get

    def test_skin_becomes_a_data_url_over_https(self):
        skin, get = self.fetch(textures("http://textures.minecraft.net/texture/abc"), answer(content=PNG))
        self.assertTrue(skin.startswith("data:image/png;base64,"))
        self.assertEqual(get.call_args.args[0], "https://textures.minecraft.net/texture/abc")

    def test_other_hosts_are_not_contacted(self):
        for url in ("http://10.109.0.2/x", "http://textures.minecraft.net.evil.example/x", "http://a@evil.example/x"):
            with self.subTest(url=url):
                skin, get = self.fetch(textures(url))
                self.assertIsNone(skin)
                self.assertEqual(get.call_count, 1)

    def test_only_small_pngs(self):
        for content in (b"<svg/>", b"\x89PNG" + b"0" * minecraft.MAX_SKIN_BYTES):
            skin, _ = self.fetch(textures("http://textures.minecraft.net/texture/abc"), answer(content=content))
            self.assertIsNone(skin)

    def test_no_skin_is_not_an_error(self):
        self.assertIsNone(self.fetch(answer(500))[0])
        self.assertIsNone(self.fetch(answer(body={"properties": []}))[0])
