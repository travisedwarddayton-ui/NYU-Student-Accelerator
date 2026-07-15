"""Pins the contract of _encode_lms_url so the `#`-in-filename
regression that wiped ~5% of one student's Brightspace PDFs can't
silently come back."""

from app.sync.material_extractor import _encode_lms_url


def test_encodes_hash_in_filename():
    """Brightspace embeds `#` as a literal filename char — httpx parses
    it as a URL fragment and only requests up to the `#`, returning the
    directory listing. We must re-encode it."""
    raw = "https://brightspace.nyu.edu/content/enforced/493367-FA25_MPAVP-UE_1152_1_001/#Vocal Health & Hygiene.pdf"
    out = _encode_lms_url(raw)
    # No bare # left after the path begins.
    assert out.count("#") == 0
    # %23 is the canonical encoded form.
    assert "%23Vocal" in out


def test_preserves_already_encoded_urls():
    """Re-running the encoder must be a no-op on already-encoded URLs
    (the recovery script + new crawler both call it; idempotency is
    load-bearing)."""
    raw = "https://brightspace.nyu.edu/content/enforced/x/%23foo.pdf"
    assert _encode_lms_url(raw) == raw


def test_passes_through_clean_urls():
    """No-op on URLs with no special chars."""
    raw = "https://brightspace.nyu.edu/content/enforced/x/foo.pdf"
    assert _encode_lms_url(raw) == raw


def test_preserves_query_string():
    """Query strings carry auth tokens / cache busters; never touch them."""
    raw = "https://docs.google.com/document/d/abc/edit?usp=drivesdk"
    assert _encode_lms_url(raw) == raw


def test_encodes_spaces_in_path():
    """Bonus: also normalises spaces (some D2L URLs have raw spaces)."""
    raw = "https://brightspace.nyu.edu/content/enforced/x/SZYMKO It Takes a Village.pdf"
    out = _encode_lms_url(raw)
    # Spaces become %20.
    assert " " not in out.split("?")[0]
    assert "%20" in out


def test_does_not_double_encode():
    raw = "https://brightspace.nyu.edu/content/enforced/x/SZYMKO%20It%20Takes.pdf"
    assert _encode_lms_url(raw) == raw  # %20 stays as %20, not %2520


def test_handles_url_with_port_and_userinfo():
    """Sanity: doesn't mangle the netloc."""
    raw = "https://brightspace.nyu.edu:443/content/enforced/x/#foo.pdf"
    out = _encode_lms_url(raw)
    assert "brightspace.nyu.edu:443" in out
    assert "%23foo.pdf" in out
