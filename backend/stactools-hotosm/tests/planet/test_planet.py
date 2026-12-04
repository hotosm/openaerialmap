"""Tests for `stactools.hotosm.planet`."""

import datetime as dt
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import pystac
import pytest
import requests

from stactools.hotosm import opendata
from stactools.hotosm.planet.stac import CATALOG
from stactools.hotosm.planet.sync import new_stac_items

DATA = Path(__file__).parent.joinpath("data")

EVENT = "venezuela-earthquake-2026-06-24"
SCENE_ID = "20260626_123541_ssc5_u0001"
MOSAIC_ID = f"{EVENT}-quarterly-mosaic-2026Q1"
LICENSE_LINK_TITLES = ["CC-BY-NC-4.0", "OpenStreetMap waiver"]


@pytest.fixture
def items() -> Iterator[dict[str, pystac.Item]]:
    """Items synced from the fixture copy of Planet's catalog, by ID."""
    with patch(
        "stactools.hotosm.planet.sync.PLANET_CATALOG", str(DATA / "catalog.json")
    ):
        synced = new_stac_items(
            pystac.StacIO.default(), requests.Session(), dt.datetime.now(dt.UTC)
        )
        yield {item.id: item for item in synced}


def license_link_titles(stac_object: pystac.STACObject) -> list[str | None]:
    """Titles of an object's licence links, in order."""
    return [link.title for link in stac_object.get_links(pystac.RelType.LICENSE)]


def test_new_stac_items(items: dict[str, pystac.Item]):
    """Sync scenes and event-scoped mosaics, but not basemap tiles."""
    assert set(items) == {SCENE_ID, MOSAIC_ID}


def test_create_collection():
    """Use the configured licence, as Planet's root declares none."""
    root = pystac.Catalog.from_file(DATA / "catalog.json")
    collection = opendata.create_collection(CATALOG, root)

    assert collection.title == "Disaster Data Releases from Planet Labs PBC"
    assert collection.license == "CC-BY-NC-4.0"
    assert license_link_titles(collection) == LICENSE_LINK_TITLES
    collection.validate()


def test_create_item_scene(items: dict[str, pystac.Item]):
    """Give scenes an event title, a known sensor, licence links and absolute URLs."""
    oam_item = opendata.create_item(CATALOG, items[SCENE_ID])

    assert oam_item.properties["title"] == (
        "Venezuela Earthquake (2026) - Caracas — 2026-06-26 12:35 UTC"
    )
    assert oam_item.properties["sensor"] == "skysat"
    assert license_link_titles(oam_item) == LICENSE_LINK_TITLES

    visual_href = oam_item.assets["visual"].href
    assert visual_href.startswith(str(DATA))
    assert visual_href.endswith(f"/caracas/items/{SCENE_ID}/{SCENE_ID}_visual.tif")


def test_create_item_mosaic(items: dict[str, pystac.Item]):
    """Ensure a mosaic's COG becomes the visual asset."""
    oam_item = opendata.create_item(CATALOG, items[MOSAIC_ID])

    assert "mosaic" not in oam_item.assets
    assert oam_item.assets["visual"].href.endswith(
        "/quarterly-mosaic/quarterly-mosaic-2026Q1_display.tif"
    )
