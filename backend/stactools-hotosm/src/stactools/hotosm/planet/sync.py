"""Utilities for syncing Planet STAC Items."""

import datetime as dt
from typing import Iterator

import pystac
import requests

PLANET_CATALOG = "https://data.source.coop/planet/disasterdata/catalog.json"
MOSAIC_ASSET = "mosaic"


def new_stac_items(
    stac_io: pystac.StacIO, _session: requests.Session, _after: dt.datetime
) -> Iterator[pystac.Item]:
    """Yield Planet's scenes and merged mosaics, skipping basemap tiles.

    Walks the whole catalog: Planet's `published` date is from its own API,
    not this catalog, so it can't be used to find new Items.
    """
    root = pystac.Catalog.from_file(PLANET_CATALOG, stac_io=stac_io)
    for event in root.get_children():
        for item in event.get_items(recursive=True):
            if "pl:item_type" in item.properties:
                yield item
            elif MOSAIC_ASSET in item.assets:
                # Mosaic IDs repeat across events. Set here, not in
                # prepare_item, so the sync's existing-ID check sees it.
                item.id = f"{event.id}-{item.id}"
                yield item
