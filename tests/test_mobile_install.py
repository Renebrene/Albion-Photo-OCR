"""Установка мобильного PWA: корень не должен перехватывать Android.

Android Chrome ставит только страницу с manifest. У десктопной SPA в корне
манифеста нет (`Page.getInstallabilityErrors` → `no-manifest`), поэтому
смартфон с `/` уходит на `/mobile/`. Эти тесты фиксируют контракт, из-за
которого установка раньше не предлагалась.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app.api.main import app

client = TestClient(app)

ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Mobile Safari/537.36"
)
DESKTOP_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

MOBILE_ROOT = Path(__file__).resolve().parents[1] / "mobile"


def test_android_root_redirects_to_installable_pwa():
    response = client.get(
        "/",
        headers={"user-agent": ANDROID_UA},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/mobile/"
    assert "User-Agent" in response.headers.get("vary", "")


def test_android_root_keeps_query_string():
    response = client.get(
        "/?utm_source=test",
        headers={"user-agent": ANDROID_UA},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/mobile/?utm_source=test"


def test_desktop_root_still_opens_desktop_spa():
    response = client.get(
        "/",
        headers={"user-agent": DESKTOP_UA},
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_desktop_escape_hatch_stays_on_desktop():
    response = client.get(
        "/?desktop=1",
        headers={"user-agent": ANDROID_UA},
        follow_redirects=False,
    )

    assert response.status_code == 200


def test_mobile_manifest_is_installable_shape():
    response = client.get("/mobile/manifest.json")

    assert response.status_code == 200

    manifest = response.json()
    assert manifest["name"]
    assert manifest["short_name"]
    assert manifest["start_url"] == "./"
    assert manifest["display"] == "standalone"
    assert manifest["scope"] == "./"

    icons = {icon["sizes"]: icon for icon in manifest["icons"]}
    assert "192x192" in icons
    assert "512x512" in icons

    for icon in manifest["icons"]:
        path = MOBILE_ROOT / icon["src"]
        assert path.is_file(), icon["src"]

        with Image.open(path) as image:
            assert f"{image.width}x{image.height}" == icon["sizes"]


def test_mobile_service_worker_is_served():
    response = client.get("/mobile/sw.js")

    assert response.status_code == 200
    assert "javascript" in response.headers.get("content-type", "")
    assert "fetch" in response.text


def test_mobile_manifest_is_linked_from_shell():
    response = client.get("/mobile/")

    assert response.status_code == 200
    assert 'rel="manifest"' in response.text
    assert "manifest.json" in response.text
