"""Create STAC records for HOT OSM from Planet's disaster data catalog."""

from pystac import Catalog, Item, Link, MediaType, Provider, ProviderRole, RelType

from stactools.hotosm import opendata
from stactools.hotosm.planet.sync import MOSAIC_ASSET, PLANET_CATALOG, new_stac_items

COLLECTION_ID = "planet-opendata"
COLLECTION_DESCRIPTION = (
    "Planet Disaster Data, formatted for Humanitarian OpenStreetMap "
    "Team's OpenAerialMap project. Licensed CC-BY-NC-4.0, with a waiver from "
    "Planet allowing tracing and vector extraction for OpenStreetMap."
)
EVENT_TITLE_PREFIX = "Planet Crisis Response — "


def event_catalog(item: Item) -> Catalog:
    """Return the event Catalog, the ancestor just below the root Catalog."""
    ancestors = []
    node = item.get_parent()
    while node is not None:
        ancestors.append(node)
        node = node.get_parent()
    return ancestors[-2]


def prepare_item(oam_item: Item, item: Item) -> None:
    """Apply Planet-specific Item changes."""
    oam_item.make_asset_hrefs_absolute()

    if MOSAIC_ASSET in oam_item.assets:
        oam_item.assets["visual"] = oam_item.assets.pop(MOSAIC_ASSET)

    event_title = event_catalog(item).title or ""
    title_suffix = item.properties.get("title", item.id)
    oam_item.properties["title"] = (
        f"{event_title.removeprefix(EVENT_TITLE_PREFIX)} - {title_suffix}"
    )

    # Platform is a satellite serial such as "255e", meaningless to mappers.
    if constellation := item.properties.get("constellation"):
        oam_item.properties.setdefault("sensor", constellation)


CATALOG = opendata.OpenDataCatalog(
    key="Planet",
    collection_id=COLLECTION_ID,
    collection_description=COLLECTION_DESCRIPTION,
    catalog_url=PLANET_CATALOG,
    producer_name="Planet Labs PBC",
    platform_type="satellite",
    # Planet gives the licence only as a link, not a `license` field.
    license="CC-BY-NC-4.0",
    license_links=[
        Link(
            rel=RelType.LICENSE,
            target="https://creativecommons.org/licenses/by-nc/4.0/",
            media_type=MediaType.HTML,
            title="CC-BY-NC-4.0",
        ),
        Link(
            rel=RelType.LICENSE,
            target="https://source.coop/planet/disasterdata#openstreetmap-waiver",
            media_type=MediaType.HTML,
            title="OpenStreetMap waiver",
        ),
    ],
    providers=[
        Provider(
            name="Planet Labs PBC",
            url="https://source.coop/planet/disasterdata",
            roles=[ProviderRole.LICENSOR, ProviderRole.PRODUCER],
        ),
        Provider(
            name="Source Cooperative",
            url="https://source.coop",
            roles=[ProviderRole.HOST],
        ),
    ],
    prepare_item=prepare_item,
    new_stac_items=new_stac_items,
)
