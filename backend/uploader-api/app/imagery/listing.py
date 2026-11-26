"""Paging for the Manage page: unpublished uploads first, then catalogue Items.

The two sources make one list, so a page takes rows from the uploads table
until it runs out, then carries on from the catalogue.
"""

from dataclasses import dataclass
from math import ceil

# Enough to scan at a glance, few enough that the thumbnails load quickly.
PAGE_SIZE = 20


@dataclass(frozen=True, slots=True)
class Window:
    """Which rows of each source one page shows."""

    page: int
    last: int
    total: int
    uploads_offset: int
    uploads_limit: int
    items_offset: int
    items_limit: int

    @property
    def first_row(self) -> int:
        """Number the page's first row from 1, or 0 when there are no rows."""
        return (self.page - 1) * PAGE_SIZE + 1 if self.total else 0

    @property
    def last_row(self) -> int:
        """Number the page's last row from 1."""
        return min(self.page * PAGE_SIZE, self.total)


def window(requested: str | None, uploads: int, items: int) -> Window:
    """Place the requested page over `uploads` rows followed by `items` rows.

    A page that is not a number, or is out of range, becomes the nearest one:
    a link copied before imagery moved should still land somewhere.
    """
    total = uploads + items
    last = max(1, ceil(total / PAGE_SIZE))
    try:
        page = int(requested or 1)
    except ValueError:
        page = 1
    page = min(max(page, 1), last)
    start = (page - 1) * PAGE_SIZE
    uploads_limit = max(0, min(PAGE_SIZE, uploads - start))
    return Window(
        page=page,
        last=last,
        total=total,
        uploads_offset=min(start, uploads),
        uploads_limit=uploads_limit,
        items_offset=max(0, start - uploads),
        items_limit=PAGE_SIZE - uploads_limit,
    )


def page_numbers(page: int, last: int) -> list[int | None]:
    """List the pages the pager links to: both ends and the neighbours.

    None marks a gap, shown as an ellipsis.
    """
    shown = sorted({1, last, *range(max(1, page - 1), min(last, page + 1) + 1)})
    numbers: list[int | None] = []
    previous = 0
    for number in shown:
        if number - previous > 1:
            numbers.append(None)
        numbers.append(number)
        previous = number
    return numbers
