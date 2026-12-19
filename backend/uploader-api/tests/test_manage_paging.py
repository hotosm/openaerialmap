"""Paging the Manage list, which takes uploads first and then catalogue Items."""

import pytest

from app.db.models import TERMINAL_STATUSES, UploadStatus
from app.imagery.listing import (
    PAGE_SIZE,
    page_numbers,
    status_title,
    upload_steps,
    window,
)


def test_uploads_come_first_and_items_fill_the_page():
    w = window("1", uploads=3, items=50)

    assert (w.uploads_offset, w.uploads_limit) == (0, 3)
    assert (w.items_offset, w.items_limit) == (0, PAGE_SIZE - 3)


def test_the_next_page_continues_the_items_where_the_first_stopped():
    w = window("2", uploads=3, items=50)

    assert w.uploads_limit == 0
    assert (w.items_offset, w.items_limit) == (PAGE_SIZE - 3, PAGE_SIZE)


def test_uploads_that_fill_a_page_spill_onto_the_next():
    first = window("1", uploads=25, items=50)
    second = window("2", uploads=25, items=50)
    third = window("3", uploads=25, items=50)

    assert (first.uploads_limit, first.items_limit) == (PAGE_SIZE, 0)
    assert (second.uploads_offset, second.uploads_limit) == (PAGE_SIZE, 5)
    assert (second.items_offset, second.items_limit) == (0, PAGE_SIZE - 5)
    assert (third.uploads_limit, third.items_offset) == (0, PAGE_SIZE - 5)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("0", 1), ("-1", 1), ("x", 1), ("1.5", 1), ("", 1), (None, 1), ("999", 3)],
)
def test_a_page_out_of_range_lands_on_the_nearest(requested, expected):
    assert window(requested, uploads=0, items=45).page == expected


def test_an_empty_list_is_one_empty_page():
    w = window("4", uploads=0, items=0)

    assert (w.page, w.last, w.first_row, w.last_row) == (1, 1, 0, 0)


def test_the_rows_shown_are_counted_across_both_sources():
    w = window("3", uploads=5, items=40)

    assert (w.first_row, w.last_row, w.total) == (41, 45, 45)


@pytest.mark.parametrize(
    ("page", "last", "expected"),
    [
        (1, 1, [1]),
        (1, 3, [1, 2, 3]),
        (1, 50, [1, 2, None, 50]),
        (3, 50, [1, 2, 3, 4, None, 50]),
        (7, 50, [1, None, 6, 7, 8, None, 50]),
        (50, 50, [1, None, 49, 50]),
    ],
)
def test_the_pager_links_the_ends_and_the_neighbours(page, last, expected):
    assert page_numbers(page, last) == expected


@pytest.mark.parametrize(
    ("status", "current"),
    [
        ("Initiated", "Upload the file"),
        ("Processing", "Check the imagery"),
        ("Fetching", "Check the imagery"),
        ("Downloading", "Check the imagery"),
        ("Validating", "Check the imagery"),
        ("Converting", "Convert"),
        ("Uploading", "Convert"),
        ("Registering", "Publish"),
    ],
)
def test_each_processing_status_marks_its_step(status, current):
    steps = upload_steps(status)

    assert [step.label for step in steps if step.state == "current"] == [current]


def test_steps_before_the_current_one_are_done_and_after_it_to_do():
    states = [step.state for step in upload_steps("Converting")]

    assert states == ["done", "done", "current", "todo"]


def test_published_imagery_has_every_step_done():
    assert {step.state for step in upload_steps("Succeeded")} == {"done"}


@pytest.mark.parametrize("status", ["Failed", "Error", "Aborted", "Uploaded", None])
def test_an_upload_that_stopped_has_no_step_to_mark(status):
    # A failure overwrites the status it failed in.
    assert upload_steps(status) is None


def test_every_status_still_processing_has_a_step():
    """A status the workflow starts reporting must not leave the dialog blank."""
    for status in UploadStatus:
        if status not in TERMINAL_STATUSES:
            assert upload_steps(status) is not None, status


@pytest.mark.parametrize(
    ("status", "title"),
    [
        ("Initiated", "Uploading"),
        ("Downloading", "Checking"),
        ("Validating", "Checking"),
        # The pipeline storing the converted file, not the contributor uploading.
        ("Uploading", "Converting"),
        ("Registering", "Publishing"),
    ],
)
def test_the_list_names_the_step_rather_than_the_status(status, title):
    assert status_title(status) == title


@pytest.mark.parametrize("status", ["Failed", "Error", "Aborted", "Uploaded", None])
def test_a_status_with_no_step_is_shown_as_it_is(status):
    assert status_title(status) == status
