"""Unit tests for ``api/workflow/fixtures.py``.

The fixture store tees uploaded bytes to disk so workflow ZIPs can ship
original input examples. Three properties matter:

  - the path layout is sandboxed (path traversal in a filename must not
    write outside the configured root),
  - the size cap prevents disk exhaustion silently dropping the file,
  - re-using the same ``file_id`` with a different filename overwrites the
    previous fixture so ``find_fixture`` stays deterministic.

Tests use ``tmp_path`` and override the ``FIXTURE_ROOT`` env var so nothing
escapes into the project's real ``data/fixtures/``.
"""

import pytest

from api.workflow import fixtures as fx

pytestmark = pytest.mark.unit


@pytest.fixture
def fixture_root(tmp_path, monkeypatch):
    """Pin the fixture root to a fresh temp dir per test."""
    root = tmp_path / "fixtures"
    monkeypatch.setenv("FIXTURE_ROOT", str(root))
    return root


# ---------------------------------------------------------------------------
# save_fixture: happy path + size cap + I/O failure modes
# ---------------------------------------------------------------------------

def test_save_fixture_writes_bytes_under_file_id_directory(fixture_root):
    path = fx.save_fixture(42, "doc.pdf", b"hello-bytes")
    assert path is not None
    assert path.read_bytes() == b"hello-bytes"
    # File must live under ``<root>/<file_id>/`` so multiple uploads don't collide.
    assert path.parent == fixture_root / "42"


def test_save_fixture_returns_none_when_above_size_cap(fixture_root, monkeypatch):
    """Anything above the size cap is silently skipped — never raises so
    the user's upload flow keeps working when bytes are large."""
    monkeypatch.setattr(fx, "_MAX_FIXTURE_BYTES", 100)
    path = fx.save_fixture(7, "big.bin", b"x" * 200)
    assert path is None
    # And nothing was written to disk.
    assert not (fixture_root / "7").exists()


def test_save_fixture_refuses_non_bytes_content(fixture_root):
    """A misuse — passing a str instead of bytes — must fail soft, not raise."""
    path = fx.save_fixture(1, "doc.pdf", "not-bytes")  # type: ignore[arg-type]
    assert path is None


def test_save_fixture_sanitizes_path_traversal_in_filename(fixture_root):
    """A filename like ``../../etc/passwd`` must NOT escape the file_id dir.
    The sanitizer strips path separators via ``os.path.basename`` plus a
    regex pass — verify the bytes land inside the expected sandbox."""
    path = fx.save_fixture(99, "../../etc/passwd", b"ok")
    assert path is not None
    # The resolved path must remain a child of the file_id directory.
    assert path.parent == fixture_root / "99"
    # And the sanitized filename must not contain path separators.
    assert "/" not in path.name and "\\" not in path.name


def test_save_fixture_sanitizes_unsafe_characters_in_filename(fixture_root):
    """Spaces, accents, and special characters get collapsed to underscores."""
    path = fx.save_fixture(1, "weird name (déjà vu)!.pdf", b"x")
    assert path is not None
    # Sanitized name uses only the safe character set.
    import re
    assert re.fullmatch(r"[A-Za-z0-9._-]+", path.name), (
        "filename {!r} contains unsafe characters".format(path.name)
    )


def test_save_fixture_overwrites_prior_fixture_for_same_file_id(fixture_root):
    """Re-using a file_id with a *different* filename must drop the previous
    file so ``find_fixture`` stays deterministic. (Same id ⇒ exactly one file.)"""
    fx.save_fixture(50, "first.pdf", b"first")
    second = fx.save_fixture(50, "second.pdf", b"second")
    assert second is not None

    target_dir = fixture_root / "50"
    files = sorted(p.name for p in target_dir.iterdir())
    assert files == ["second.pdf"], (
        "expected exactly the latest fixture, got {}".format(files)
    )


# ---------------------------------------------------------------------------
# find_fixture
# ---------------------------------------------------------------------------

def test_find_fixture_returns_none_when_directory_missing(fixture_root):
    """``find_fixture`` must not raise on an unsaved id — the caller only
    cares whether a fixture is available."""
    assert fx.find_fixture(123) is None


def test_find_fixture_returns_path_when_saved(fixture_root):
    saved = fx.save_fixture(8, "doc.pdf", b"abc")
    found = fx.find_fixture(8)
    assert found == saved
    assert found.read_bytes() == b"abc"


def test_find_fixture_returns_none_for_empty_directory(fixture_root):
    """A residual empty directory (e.g. from a partial cleanup) must read
    as 'no fixture' rather than returning a phantom directory path."""
    target_dir = fixture_root / "55"
    target_dir.mkdir(parents=True)
    assert fx.find_fixture(55) is None
