"""Map image download: one shared helper, atomic write."""

from unittest.mock import patch

from src.extraction import map_common, openserp_maps
from src.utils import file_lock


def test_atomic_write_bytes_keeps_old_file_on_failure(tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(b"old")
    with patch("os.replace", side_effect=OSError("boom")):
        try:
            file_lock.atomic_write_bytes(f, b"new")
        except OSError:
            pass
    assert f.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["a.png"]


def test_download_writes_atomically(tmp_path):
    with patch("src.extraction.images.fetch_image_bytes", return_value=(b"IMG", "png")):
        path, ext = map_common.download_map_image("https://x/y", "M1", tmp_path)
    assert ext == "png" and (tmp_path / "M1.png").read_bytes() == b"IMG"
    assert path == str(tmp_path / "M1.png")


def test_download_write_failure_is_alerted_not_raised(tmp_path):
    with (
        patch("src.extraction.images.fetch_image_bytes", return_value=(b"IMG", "png")),
        patch("src.utils.file_lock.atomic_write_bytes", side_effect=OSError("full")),
        patch("src.extraction.map_common.observe_warn") as w,
    ):
        assert map_common.download_map_image("https://x/y", "M1", tmp_path) == (
            None,
            None,
        )
    assert w.call_args.args[1] == "download_write_failed"


def test_allowed_exts_falls_back_to_jpg(tmp_path):
    with patch("src.extraction.images.fetch_image_bytes", return_value=(b"I", "pdf")):
        _, ext = map_common.download_map_image(
            "https://x/y", "M2", tmp_path, allowed_exts=("jpg", "png")
        )
    assert ext == "jpg"


def test_openserp_uses_shared_helper(tmp_path):
    with patch("src.extraction.images.fetch_image_bytes", return_value=(b"I", "tiff")):
        ok, path = openserp_maps._download_map_image(
            "https://p", "M3", str(tmp_path), 5, 5, approved_image_url="https://x/i"
        )
    assert ok and path == str(tmp_path / "M3.tiff")


def test_openserp_blocked_download_returns_false(tmp_path):
    with patch("src.extraction.images.fetch_image_bytes", return_value=(None, None)):
        assert openserp_maps._download_map_image(
            "https://p", "M3", str(tmp_path), 5, 5, approved_image_url="https://x/i"
        ) == (False, None)


def test_atomic_write_bytes_keeps_the_file_mode(tmp_path):
    import os

    from src.utils import file_lock

    new = tmp_path / "new.bin"
    file_lock.atomic_write_bytes(new, b"x")
    assert os.stat(new).st_mode & 0o777 == 0o644
    os.chmod(new, 0o640)
    file_lock.atomic_write_bytes(new, b"y")
    assert os.stat(new).st_mode & 0o777 == 0o640 and new.read_bytes() == b"y"
