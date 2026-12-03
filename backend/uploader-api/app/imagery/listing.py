"""Paging for the Manage page: unpublished uploads first, then catalogue Items.

The two sources make one list, so a page takes rows from the uploads table
until it runs out, then carries on from the catalogue. Uploads that failed or were
abandoned never leave the uploads table, so the list shows only the latest; the
rest have their own.
"""

from dataclasses import dataclass
from math import ceil

from app.db.models import UploadStatus

# Enough to scan at a glance, few enough that the thumbnails load quickly.
PAGE_SIZE = 20
# Enough to notice what did not finish, few enough to keep published imagery in sight.
FAILURES_SHOWN = 3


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


@dataclass(frozen=True, slots=True)
class Step:
    """One stage of an upload as its dialog shows it: done, current or to do."""

    label: str
    state: str


# The pipeline reports more statuses than a contributor needs to tell apart:
# each step has a label for the dialog and a title for the list's status.
# Processing is set once the file is in and queued, so it starts the checks.
_STEPS = (
    ("Upload the file", "Uploading", {UploadStatus.INITIATED}),
    (
        "Check the imagery",
        "Checking",
        {
            UploadStatus.PROCESSING,
            UploadStatus.FETCHING,
            UploadStatus.DOWNLOADING,
            UploadStatus.VALIDATING,
        },
    ),
    ("Convert", "Converting", {UploadStatus.CONVERTING, UploadStatus.UPLOADING}),
    ("Publish", "Publishing", {UploadStatus.REGISTERING}),
)


def _step_index(status: str | None) -> int | None:
    return next(
        (i for i, (_, _, statuses) in enumerate(_STEPS) if status in statuses), None
    )


def status_title(status: str | None) -> str | None:
    """Name the step an upload is at, or return the status when it has none.

    "Uploading" is also what the pipeline calls storing the converted file,
    which a contributor knows as converting.
    """
    current = _step_index(status)
    return status if current is None else _STEPS[current][1]


def upload_steps(status: str | None) -> list[Step] | None:
    """Place an upload's status among the steps, or None when it has no place.

    A failure overwrites the status it failed in, so there is no step to mark.
    """
    if status == UploadStatus.SUCCEEDED:
        return [Step(label, "done") for label, _, _ in _STEPS]
    current = _step_index(status)
    if current is None:
        return None
    return [
        Step(label, "done" if i < current else "current" if i == current else "todo")
        for i, (label, _, _) in enumerate(_STEPS)
    ]
