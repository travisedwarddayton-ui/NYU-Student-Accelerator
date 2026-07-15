"""Unit tests for the Google Workspace ingestor's URL classifier.

The actual HTTP fetchers (_docs_get, _sheets_get, _slides_get,
_drive_file_get) call live Google APIs and need a real access_token —
they're covered by the integration test that hits a Workspace account
with a known doc. These tests pin the classifier so a regression in
URL parsing can't silently route a Google Doc to the LMS code path
again.
"""

from app.sync.google_workspace import (
    classify_google_url, is_google_workspace_url, GoogleKind,
)


def test_classifies_a_google_doc():
    k = classify_google_url("https://docs.google.com/document/d/1abc-DEF_123/edit")
    assert k == GoogleKind("doc", "1abc-DEF_123")


def test_classifies_a_google_doc_with_drivesdk_suffix():
    """ksm6079's actual URL shape: ?usp=drivesdk after the path."""
    k = classify_google_url("https://docs.google.com/document/d/1e-7duIJ9H6kcmm/edit?usp=drivesdk")
    assert k.kind == "doc"
    assert k.file_id == "1e-7duIJ9H6kcmm"


def test_classifies_a_spreadsheet():
    k = classify_google_url("https://docs.google.com/spreadsheets/d/1xyz/edit#gid=0")
    assert k == GoogleKind("sheet", "1xyz")


def test_classifies_slides():
    k = classify_google_url("https://docs.google.com/presentation/d/1pres/edit")
    assert k == GoogleKind("slides", "1pres")


def test_classifies_drive_file_link():
    k = classify_google_url("https://drive.google.com/file/d/1abc/view?usp=sharing")
    assert k == GoogleKind("drive_file", "1abc")


def test_classifies_drive_open_link():
    k = classify_google_url("https://drive.google.com/open?id=1abc")
    assert k == GoogleKind("drive_file", "1abc")


def test_classifies_a_form_as_form_not_doc():
    """ksm6079's Forms URL shape uses /forms/d/e/<id>/viewform — must not
    be mis-classified as a Doc just because it contains 'docs.google.com'."""
    k = classify_google_url(
        "https://docs.google.com/forms/d/e/1FAIpQLSfS3ullvkx1Fe5PUs6s4lqJBqqjk6Moz2fpAjt7IWM-ui7NDg/viewform?usp=drivesdk"
    )
    assert k.kind == "form"


def test_classifies_a_site():
    k = classify_google_url(
        "https://sites.google.com/nyu.edu/musicfundamentals/course-content/unit-3-major-keys/major-scale-degrees"
    )
    assert k.kind == "site"


def test_classifies_non_google_url_as_unknown():
    assert classify_google_url("https://brightspace.nyu.edu/foo.pdf").kind == "unknown"
    assert classify_google_url("https://www.nyu.edu/life/student-success.html").kind == "unknown"
    assert classify_google_url("").kind == "unknown"


def test_is_google_workspace_url_filter():
    """The router-side gate: only kinds the ingestor can ACTUALLY fetch
    return True. Sites + Forms return False because they need different
    paths (openclaw scrape / no-data) and we don't want them routed
    through the Workspace API."""
    assert is_google_workspace_url("https://docs.google.com/document/d/x/edit") is True
    assert is_google_workspace_url("https://docs.google.com/spreadsheets/d/x") is True
    assert is_google_workspace_url("https://docs.google.com/presentation/d/x") is True
    assert is_google_workspace_url("https://drive.google.com/file/d/x/view") is True
    # No public API for these:
    assert is_google_workspace_url("https://docs.google.com/forms/d/x/viewform") is False
    assert is_google_workspace_url("https://sites.google.com/foo") is False
    # Non-google:
    assert is_google_workspace_url("https://brightspace.nyu.edu/x.pdf") is False
    assert is_google_workspace_url("") is False
