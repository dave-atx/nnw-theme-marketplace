from __future__ import annotations

import base64
import contextlib
import io
import json
import plistlib
import struct
import tempfile
import unittest
import zipfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from marketplace.catalog import (
    MAX_RELEASE_NOTES_CHARS,
    MAX_UNCOMPRESSED_BYTES,
    NO_THEME_FOLDER,
    SEVERAL_THEME_FOLDERS,
    TOO_LARGE_TO_INSTALL,
    CatalogAborted,
    CatalogError,
    CatalogNotFound,
    PastRelease,
    Theme,
    _release_notes,
    _screenshot,
    apply_download_history,
    build_catalog,
    index_curated_item,
    index_galleries,
    index_repository,
    load_cache,
    load_galleries,
    themes_in_asset,
)
from marketplace.manifest import GalleryTheme, Package

METADATA = {
    "ThemeIdentifier": "org.example.Reader",
    "Name": "Reader",
    "CreatorHomePage": "https://example.org/reader",
    "CreatorName": "Example",
    "Version": 3,
}


def theme_archive(prefix: str = "Reader.nnwtheme/", **files: bytes | str) -> bytes:
    contents: dict[str, bytes | str] = {
        "Info.plist": plistlib.dumps(METADATA),
        "template.html": "<article></article>",
        "stylesheet.css": "article {}",
    }
    contents.update(files)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in contents.items():
            archive.writestr(f"{prefix}{name}", data)
    return output.getvalue()


def plist_with(**overrides: Any) -> bytes:
    metadata = METADATA | overrides
    return plistlib.dumps(metadata)


class ThemeArchiveTests(unittest.TestCase):
    def test_reads_theme_package(self) -> None:
        self.assertEqual(themes_in_asset(theme_archive(), "Reader.nnwtheme.zip"), [METADATA])

    def test_reads_flat_archive_with_conventional_asset_name(self) -> None:
        self.assertEqual(
            themes_in_asset(theme_archive(prefix=""), "Reader.nnwtheme.zip"),
            [METADATA],
        )

    def test_rejects_parent_path(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("../Reader.nnwtheme/Info.plist", plistlib.dumps(METADATA))
        with self.assertRaisesRegex(CatalogError, "unsafe path"):
            themes_in_asset(output.getvalue(), "Reader.nnwtheme.zip")

    def test_rejects_absolute_path(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("/etc/passwd", "root")
        with self.assertRaisesRegex(CatalogError, "unsafe path"):
            themes_in_asset(output.getvalue(), "Reader.nnwtheme.zip")

    def test_rejects_symbolic_link(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            info = zipfile.ZipInfo("Reader.nnwtheme/stylesheet.css")
            info.create_system = 3
            info.external_attr = (0o120777 << 16) | 0o600
            archive.writestr(info, "/etc/passwd")
        with self.assertRaisesRegex(CatalogError, "symbolic link"):
            themes_in_asset(output.getvalue(), "Reader.nnwtheme.zip")

    def test_rejects_oversized_expansion(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("Reader.nnwtheme/stylesheet.css", b"\0" * (MAX_UNCOMPRESSED_BYTES + 1))
        with self.assertRaisesRegex(CatalogError, "50 MiB"):
            themes_in_asset(output.getvalue(), "Reader.nnwtheme.zip")

    def test_requires_exact_theme_files(self) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("Reader.nnwtheme/info.plist", plistlib.dumps(METADATA))
            archive.writestr("Reader.nnwtheme/template.html", "")
            archive.writestr("Reader.nnwtheme/stylesheet.css", "")
        self.assertEqual(themes_in_asset(output.getvalue(), "Reader.nnwtheme.zip"), [])

    def test_rejects_corrupt_zip(self) -> None:
        with self.assertRaisesRegex(CatalogError, "invalid theme archive"):
            themes_in_asset(b"not a zip file", "Reader.nnwtheme.zip")


class PlistValidationTests(unittest.TestCase):
    """Every rejection here has to be a CatalogError so one bad repository is skipped."""

    def parse(self, plist: bytes) -> list[dict[str, Any]]:
        return themes_in_asset(theme_archive(**{"Info.plist": plist}), "Reader.nnwtheme.zip")

    def test_rejects_malformed_xml(self) -> None:
        with self.assertRaisesRegex(CatalogError, "could not be parsed"):
            self.parse(b"<?xml version='1.0'?><plist><dict><key>a</key>")

    def test_rejects_non_dictionary_root(self) -> None:
        with self.assertRaisesRegex(CatalogError, "must be a dictionary"):
            self.parse(b"<?xml version='1.0'?><plist version='1.0'><array/></plist>")

    def test_rejects_truncated_binary_plist(self) -> None:
        with self.assertRaises(CatalogError):
            self.parse(b"bplist00" + struct.pack(">Q", 2**63))

    def test_rejects_unparseable_bytes(self) -> None:
        with self.assertRaises(CatalogError):
            self.parse(b"hello world")

    def test_rejects_missing_field(self) -> None:
        metadata = {key: value for key, value in METADATA.items() if key != "CreatorName"}
        with self.assertRaisesRegex(CatalogError, "invalid CreatorName"):
            self.parse(plistlib.dumps(metadata))

    def test_rejects_blank_string_field(self) -> None:
        with self.assertRaisesRegex(CatalogError, "invalid Name"):
            self.parse(plist_with(Name="   "))

    def test_rejects_wrong_type_field(self) -> None:
        with self.assertRaisesRegex(CatalogError, "invalid Version"):
            self.parse(plist_with(Version="3"))

    def test_rejects_boolean_version(self) -> None:
        """bool is a subclass of int, so it needs an explicit guard."""
        with self.assertRaisesRegex(CatalogError, "Version must be an integer"):
            self.parse(plist_with(Version=True))

    def test_grayscale_icon_must_be_a_boolean(self) -> None:
        """NetNewsWire can't load a theme whose grayscaleIcon is any other type."""
        for value in (True, False):
            self.assertEqual(self.parse(plist_with(grayscaleIcon=value))[0]["grayscaleIcon"], value)
        for value in ("true", 1, 1.0):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(CatalogError, "grayscaleIcon must be true or false"),
            ):
                self.parse(plist_with(grayscaleIcon=value))


class UnreachableGitHub:
    """Stands in for GitHub when every request fails."""

    def json(self, path: str) -> Any:
        raise CatalogError(f"could not reach {path}")


class ScreenshotTests(unittest.TestCase):
    def test_missing_tree_and_readme_costs_only_the_screenshot(self) -> None:
        repository = {"full_name": "example/reader", "default_branch": "main"}
        self.assertIsNone(_screenshot(UnreachableGitHub(), repository))


class ReleaseGitHub:
    """Serves one repository whose latest release carries the given notes."""

    def __init__(
        self, body: Any, package_repository: str = "example/reader", **repository: Any
    ) -> None:
        self.repository = REPOSITORY | {"archived": False, "fork": False} | repository
        self.release = {
            "tag_name": "v2",
            "published_at": "2026-09-01T00:00:00Z",
            "draft": False,
            "body": body,
            "assets": [
                {
                    "id": 7,
                    "name": "Reader.nnwtheme.zip",
                    "state": "uploaded",
                    "browser_download_url": f"https://github.com/{package_repository}/r.zip",
                    "download_count": 5,
                }
            ],
        }

    def json(self, path: str) -> Any:
        if path.endswith("/releases/latest") or "/releases/tags/" in path:
            return self.release
        if "/releases?" in path:
            return [self.release]
        if path == "/repos/example/reader":
            return self.repository
        raise CatalogNotFound(f"no fixture for {path}")

    def bytes(self, url: str) -> bytes:
        return theme_archive()


REPOSITORY = {
    "full_name": "example/reader",
    "html_url": "https://github.com/example/reader",
    "owner": {"html_url": "https://github.com/example"},
    "stargazers_count": 1,
    "default_branch": "main",
}


class ReleaseNotesTests(unittest.TestCase):
    def test_normalizes_line_endings_and_whitespace(self) -> None:
        notes = _release_notes({"body": "\r\n## What's Changed\r\n* Fix\r\n\r\n"})
        self.assertEqual(notes, "## What's Changed\n* Fix")

    def test_missing_or_blank_notes_are_none(self) -> None:
        for body in (None, "", "  \r\n ", 42):
            with self.subTest(body=body):
                self.assertIsNone(_release_notes({"body": body}))
        self.assertIsNone(_release_notes({}))

    def test_truncates_long_notes_on_a_line_boundary(self) -> None:
        line = "- " + "x" * 98
        notes = _release_notes({"body": "\n".join([line] * 500)})
        assert notes is not None
        self.assertLessEqual(len(notes), MAX_RELEASE_NOTES_CHARS + 3)
        self.assertTrue(notes.endswith(line + "\n\n…"))

    def test_discovered_theme_carries_latest_release_notes(self) -> None:
        themes, errors = index_repository(ReleaseGitHub("### Fixes\n- Wider"), REPOSITORY, {})
        self.assertEqual(errors, [])
        self.assertEqual([theme.release_notes for theme in themes], ["### Fixes\n- Wider"])

    def test_curated_theme_from_its_own_repository_carries_notes(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        themes, _ = index_curated_item(ReleaseGitHub("- Fix"), item)
        self.assertEqual([theme.release_notes for theme in themes], ["- Fix"])

    def test_curated_theme_from_a_mirror_omits_collection_notes(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip", repository="example/collection"),
        )
        github = ReleaseGitHub("Adds twelve themes", package_repository="example/collection")
        themes, _ = index_curated_item(github, item)
        self.assertEqual([theme.release_notes for theme in themes], [None])


def release(tag: str, published_at: str, body: str | None, asset_id: int, **extra: Any) -> dict:
    return {
        "tag_name": tag,
        "published_at": published_at,
        "draft": False,
        "prerelease": False,
        "body": body,
        "assets": [
            {
                "id": asset_id,
                "name": "Reader.nnwtheme.zip",
                "state": "uploaded",
                "browser_download_url": f"https://github.com/example/reader/{tag}.zip",
                "download_count": 1,
            }
        ],
    } | extra


class HistoryGitHub:
    """Serves a repository with several releases, newest first, as GitHub does."""

    def __init__(self, releases: list[dict[str, Any]], archives: dict[str, bytes]) -> None:
        self.releases = releases
        self.archives = archives

    def json(self, path: str) -> Any:
        if path.endswith("/releases/latest"):
            return next(r for r in self.releases if not r["draft"] and not r["prerelease"])
        if "/releases/tags/" in path:
            tag = path.rsplit("/", 1)[-1]
            return next(r for r in self.releases if r["tag_name"] == tag)
        if "/releases?" in path:
            return self.releases
        if "/commits/" in path:
            return {"commit": {"committer": {"date": "2026-08-31T00:00:00Z"}}}
        if path == "/repos/example/reader":
            return REPOSITORY | {"archived": False, "fork": False}
        raise CatalogNotFound(f"no fixture for {path}")

    def bytes(self, url: str) -> bytes:
        return self.archives.get(url, theme_archive())


class ReleaseHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.releases = [
            release("v4", "2026-09-04T00:00:00Z", "Beta", 4, prerelease=True),
            release("v3", "2026-09-03T00:00:00Z", "- Latest", 3),
            release("v2", "2026-09-02T00:00:00Z", "- Second", 2),
            release("draft", "2026-09-02T12:00:00Z", "Unpublished", 9, draft=True),
            release("v1", "2026-09-01T00:00:00Z", None, 1),
            release("v0", "2026-08-01T00:00:00Z", "- Other theme", 0),
        ]
        other = plistlib.dumps(METADATA | {"ThemeIdentifier": "org.example.Other"})
        self.archives = {
            "https://github.com/example/reader/v0.zip": theme_archive(**{"Info.plist": other})
        }

    def test_discovered_theme_keeps_earlier_releases_newest_first(self) -> None:
        github = HistoryGitHub(self.releases, self.archives)
        themes, errors = index_repository(github, REPOSITORY, {})
        self.assertEqual(errors, [])
        [theme] = themes
        self.assertEqual(theme.release, "v3")
        self.assertEqual(
            [(past.release, past.release_notes) for past in theme.release_history],
            [("v2", "- Second"), ("v1", None)],
        )
        self.assertEqual(
            theme.release_history[0].asset_url, "https://github.com/example/reader/v2.zip"
        )

    def test_curated_release_asset_keeps_earlier_releases(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        themes, _ = index_curated_item(HistoryGitHub(self.releases, self.archives), item)
        self.assertEqual([past.release for past in themes[0].release_history], ["v1"])

    def test_curated_tag_archive_uses_its_release_notes_and_history(self) -> None:
        item = GalleryTheme(id="org.example.Reader", source="example/reader", package=Package("v2"))
        themes, _ = index_curated_item(HistoryGitHub(self.releases, self.archives), item)
        [theme] = themes
        self.assertEqual(theme.release_notes, "- Second")
        self.assertEqual(
            [(past.release, past.asset_url) for past in theme.release_history],
            [
                ("v1", "https://github.com/example/reader/archive/refs/tags/v1.zip"),
                ("v0", "https://github.com/example/reader/archive/refs/tags/v0.zip"),
            ],
        )

    def test_curated_mirror_has_no_history(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip", repository="example/collection"),
        )
        themes, _ = index_curated_item(HistoryGitHub(self.releases, self.archives), item)
        self.assertEqual(themes[0].release_history, ())


class CacheTests(unittest.TestCase):
    def test_missing_file_starts_cold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = load_cache(Path(directory) / "absent.json")
        self.assertEqual(cache, {"snapshots": [], "assets": {}})

    def test_corrupt_file_starts_cold_instead_of_failing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            path.write_text("{ not json")
            cache = load_cache(path)
        self.assertEqual(cache, {"snapshots": [], "assets": {}})

    def test_reads_snapshots_and_assets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            path.write_text(json.dumps({"snapshots": [{"captured_at": "x"}], "assets": {"1": []}}))
            cache = load_cache(path)
        self.assertEqual(cache["snapshots"], [{"captured_at": "x"}])
        self.assertEqual(cache["assets"], {"1": []})


class InstallSizeTests(unittest.TestCase):
    """NetNewsWire refuses large downloads, so an Install button for one can't work."""

    LATEST = "https://github.com/example/reader/v2.zip"

    def setUp(self) -> None:
        self.releases = [
            release("v2", "2026-09-02T00:00:00Z", None, 2),
            release("v1", "2026-09-01T00:00:00Z", None, 1),
        ]
        self.limit = len(theme_archive())
        self.large = theme_archive(**{"LICENSE": "x"})
        patcher = mock.patch("marketplace.catalog.MAX_INSTALL_BYTES", self.limit)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_lists_a_package_exactly_at_the_limit(self) -> None:
        themes, errors = index_repository(HistoryGitHub(self.releases, {}), REPOSITORY, {})
        self.assertEqual(([theme.id for theme in themes], errors), (["org.example.Reader"], []))

    def test_skips_a_package_netnewswire_would_refuse(self) -> None:
        github = HistoryGitHub(self.releases, {self.LATEST: self.large})
        themes, errors = index_repository(github, REPOSITORY, {})
        self.assertEqual(themes, [])
        self.assertEqual(errors, [f"Reader.nnwtheme.zip: {TOO_LARGE_TO_INSTALL}"])

    def test_skipped_release_still_counts_once_a_smaller_one_ships(self) -> None:
        archives = {self.LATEST: self.large}
        asset_themes: dict[str, list[str]] = {}
        index_repository(HistoryGitHub(self.releases, archives), REPOSITORY, asset_themes)
        fixed = [release("v3", "2026-09-03T00:00:00Z", None, 3), *self.releases]
        themes, errors = index_repository(HistoryGitHub(fixed, archives), REPOSITORY, asset_themes)
        self.assertEqual(errors, [])
        self.assertEqual([(theme.release, theme.downloads) for theme in themes], [("v3", 3)])

    def test_skips_a_curated_package_netnewswire_would_refuse(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        github = HistoryGitHub(self.releases, {self.LATEST: self.large})
        self.assertEqual(
            index_curated_item(github, item),
            ([], [f"Reader.nnwtheme.zip: {TOO_LARGE_TO_INSTALL}"]),
        )

    def test_unusable_package_is_reported_once_and_not_cached(self) -> None:
        """A download that fails today must stay retryable on the next build."""
        asset_themes: dict[str, list[str]] = {}
        github = HistoryGitHub(self.releases, {self.LATEST: b"not a zip"})
        themes, errors = index_repository(github, REPOSITORY, asset_themes)
        self.assertEqual(themes, [])
        self.assertEqual(len(errors), 1)
        self.assertIn("invalid theme archive", errors[0])
        self.assertNotIn("2", asset_themes)


class InstallFolderTests(unittest.TestCase):
    """NetNewsWire installs the first .nnwtheme folder in a ZIP, and only that one."""

    def index(self, archive: bytes) -> tuple[list[str], list[str], dict[str, list[str]]]:
        releases = [release("v1", "2026-09-01T00:00:00Z", None, 1)]
        archives = {"https://github.com/example/reader/v1.zip": archive}
        asset_themes: dict[str, list[str]] = {}
        themes, errors = index_repository(
            HistoryGitHub(releases, archives), REPOSITORY, asset_themes
        )
        return [theme.id for theme in themes], errors, asset_themes

    def test_skips_a_zip_without_a_theme_folder(self) -> None:
        for prefix in ("", "Reader.NNWTheme/"):
            with self.subTest(prefix=prefix):
                themes, errors, asset_themes = self.index(theme_archive(prefix))
                self.assertEqual(themes, [])
                self.assertEqual(errors, [f"Reader.nnwtheme.zip: {NO_THEME_FOLDER}"])
                self.assertEqual(asset_themes, {"1": ["org.example.Reader"]}, "still counted")

    def test_skips_a_zip_with_several_theme_folders(self) -> None:
        output = io.BytesIO(theme_archive())
        with zipfile.ZipFile(output, "a") as archive:
            archive.writestr("Other.nnwtheme/Info.plist", "")
        themes, errors, _ = self.index(output.getvalue())
        self.assertEqual(themes, [])
        self.assertEqual(errors, [f"Reader.nnwtheme.zip: {SEVERAL_THEME_FOLDERS}"])

    def test_allows_a_nested_folder_and_macos_metadata(self) -> None:
        output = io.BytesIO(theme_archive("reader-1.0/Reader.nnwtheme/"))
        with zipfile.ZipFile(output, "a") as archive:
            archive.writestr("__MACOSX/Reader.nnwtheme/._Info.plist", "")
        themes, errors, _ = self.index(output.getvalue())
        self.assertEqual((themes, errors), (["org.example.Reader"], []))


class ShrinkGuardTests(unittest.TestCase):
    """A partial outage must not replace a complete catalog with an empty one."""

    def build(
        self,
        directory: str,
        published: int,
        *,
        generated_at: str = "2026-09-01T00:00:00+00:00",
        snapshots: tuple[dict[str, Any], ...] = (),
        **kwargs: Any,
    ) -> dict[str, Any]:
        output = Path(directory) / "themes.json"
        output.write_text(
            json.dumps(
                {
                    "generated_at": generated_at,
                    "themes": [{"id": str(n)} for n in range(published)],
                }
            )
        )
        (Path(directory) / "cache.json").write_text(json.dumps({"snapshots": snapshots}))
        with (
            mock.patch("marketplace.catalog._github_token", return_value=None),
            mock.patch("marketplace.catalog.discover_repositories", return_value=[]),
            mock.patch("marketplace.catalog.index_galleries", return_value=([], [])),
        ):
            return build_catalog(
                output,
                Path(directory) / "galleries",
                Path(directory) / "cache.json",
                **kwargs,
            )

    def test_refuses_to_publish_a_collapsed_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(CatalogAborted, "refusing to publish"):
                self.build(directory, published=17)
            published = json.loads((Path(directory) / "themes.json").read_text())
        self.assertEqual(len(published["themes"]), 17, "the existing catalog must survive")

    def test_allow_shrink_overrides_the_guard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            payload = self.build(directory, published=17, allow_shrink=True)
        self.assertEqual(payload["themes"], [])

    def test_first_ever_build_has_no_floor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            payload = self.build(directory, published=0)
        self.assertEqual(payload["themes"], [])

    def test_measures_against_a_snapshot_newer_than_the_committed_catalog(self) -> None:
        snapshots = (
            {"captured_at": "2026-12-01T00:00:00+00:00", "themes": 38},
            {"captured_at": "2026-12-02T00:00:00+00:00", "themes": 40},
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(CatalogAborted, "0 themes after 40"),
        ):
            self.build(directory, published=0, snapshots=snapshots)

    def test_committing_a_newer_catalog_accepts_a_real_drop(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            payload = self.build(
                directory,
                published=0,
                generated_at="2026-12-03T00:00:00+00:00",
                snapshots=({"captured_at": "2026-12-02T00:00:00+00:00", "themes": 40},),
            )
        self.assertEqual(payload["themes"], [])

    def test_ignores_snapshots_from_before_counts_were_recorded(self) -> None:
        snapshots = ({"captured_at": "2026-12-02T00:00:00+00:00", "downloads": {}},)
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(CatalogAborted, "0 themes after 17"),
        ):
            self.build(directory, published=17, snapshots=snapshots)


def sample_theme(downloads: int | None, identifier: str = "org.example.Reader") -> Theme:
    return Theme(
        id=identifier,
        name="Reader",
        creator_name="Example",
        creator_url="https://example.org",
        author_github_url="https://github.com/example",
        repository="example/reader",
        repository_url="https://github.com/example/reader",
        description="Example theme",
        stars=1,
        release="v1",
        released_at="2026-01-01T00:00:00+00:00",
        asset_name="Reader.nnwtheme.zip",
        asset_url="https://example.org/Reader.nnwtheme.zip",
        downloads=downloads,
        downloads_last_7_days=None,
        install_url="netnewswire://theme/add?url=example",
        screenshot_url=None,
    )


class DownloadHistoryTests(unittest.TestCase):
    def theme(self, downloads: int | None, identifier: str = "org.example.Reader") -> Theme:
        return sample_theme(downloads, identifier)

    def test_calculates_downloads_from_seven_day_baseline(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        initial = apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        current = apply_download_history([self.theme(127)], cache, datetime(2026, 1, 8, tzinfo=UTC))

        self.assertIsNone(initial[0].downloads_last_7_days)
        self.assertEqual(current[0].downloads_last_7_days, 27)

    def test_records_one_snapshot_per_day(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, 1, tzinfo=UTC))
        apply_download_history([self.theme(120)], cache, datetime(2026, 1, 1, 23, tzinfo=UTC))
        self.assertEqual(len(cache["snapshots"]), 1)
        self.assertEqual(cache["snapshots"][0]["downloads"]["org.example.Reader"], 100)
        self.assertEqual(cache["snapshots"][0]["themes"], 1)

    def test_clamps_negative_deltas(self) -> None:
        """A deleted release can lower a lifetime total; never report a negative trend."""
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        current = apply_download_history([self.theme(40)], cache, datetime(2026, 1, 8, tzinfo=UTC))
        self.assertEqual(current[0].downloads_last_7_days, 0)

    def test_ignores_baseline_younger_than_seven_days(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        current = apply_download_history([self.theme(127)], cache, datetime(2026, 1, 5, tzinfo=UTC))
        self.assertIsNone(current[0].downloads_last_7_days)

    def test_leaves_untracked_downloads_unmeasured(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(None)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        current = apply_download_history(
            [self.theme(None)], cache, datetime(2026, 1, 8, tzinfo=UTC)
        )
        self.assertIsNone(current[0].downloads_last_7_days)
        self.assertEqual(cache["snapshots"][0]["downloads"], {})

    def test_reports_nothing_for_an_older_theme_absent_from_the_baseline(self) -> None:
        """A theme that only recently joined the catalog may have years of downloads."""
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        current = apply_download_history(
            [self.theme(50, "org.example.Newcomer")], cache, datetime(2026, 1, 8, tzinfo=UTC)
        )
        self.assertIsNone(current[0].downloads_last_7_days)

    def test_counts_every_download_of_a_theme_first_released_after_the_baseline(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        newcomer = replace(
            self.theme(50, "org.example.Newcomer"),
            release="v2",
            released_at="2026-01-05T00:00:00Z",
            release_history=(
                PastRelease(
                    release="v1",
                    released_at="2026-01-02T00:00:00Z",
                    asset_name="Newcomer.nnwtheme.zip",
                    asset_url="https://example.org/Newcomer.nnwtheme.zip",
                    release_notes=None,
                ),
            ),
        )
        current = apply_download_history([newcomer], cache, datetime(2026, 1, 8, tzinfo=UTC))
        self.assertEqual(current[0].downloads_last_7_days, 50)

    def test_reports_nothing_when_an_earlier_release_predates_the_baseline(self) -> None:
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        apply_download_history([self.theme(100)], cache, datetime(2026, 1, 1, tzinfo=UTC))
        returning = replace(
            self.theme(50, "org.example.Returning"),
            released_at="2026-01-05T00:00:00Z",
            release_history=(
                PastRelease(
                    release="v0",
                    released_at="2025-06-01T00:00:00Z",
                    asset_name="Returning.nnwtheme.zip",
                    asset_url="https://example.org/Returning.nnwtheme.zip",
                    release_notes=None,
                ),
            ),
        )
        current = apply_download_history([returning], cache, datetime(2026, 1, 8, tzinfo=UTC))
        self.assertIsNone(current[0].downloads_last_7_days)

    def test_discards_snapshots_older_than_retention(self) -> None:
        start = datetime(2026, 1, 1, tzinfo=UTC)
        cache: dict[str, Any] = {"snapshots": [], "assets": {}}
        for day in range(0, 40, 5):
            apply_download_history([self.theme(100 + day)], cache, start + timedelta(days=day))
        oldest = datetime.fromisoformat(cache["snapshots"][0]["captured_at"])
        self.assertGreaterEqual(oldest, start + timedelta(days=35) - timedelta(days=15))
        self.assertEqual(
            cache["snapshots"], sorted(cache["snapshots"], key=lambda item: item["captured_at"])
        )

    def test_tolerates_naive_timestamps_from_an_older_cache(self) -> None:
        cache: dict[str, Any] = {
            "snapshots": [
                {"captured_at": "2026-01-01T00:00:00", "downloads": {"org.example.Reader": 100}}
            ],
            "assets": {},
        }
        current = apply_download_history([self.theme(127)], cache, datetime(2026, 1, 8, tzinfo=UTC))
        self.assertEqual(current[0].downloads_last_7_days, 27)


if __name__ == "__main__":
    unittest.main()


def manifest_payload(text: str, kind: str = "file") -> dict[str, Any]:
    return {"type": kind, "content": base64.b64encode(text.encode()).decode()}


LANTERN_MANIFEST = """
[[theme]]
id = "org.example.lantern"
description = "The serif one."
screenshot = "screenshots/lantern.png"

[[theme]]
id = "org.example.lantern-sans"
name = "Lantern Sans (Beta)"
description = "The sans one."
screenshot = "screenshots/lantern-sans.png"
"""


class ManifestGitHub:
    """Serves a repository whose latest release ships two themes in two ZIPs."""

    def __init__(
        self,
        manifest: Any = None,
        tree: dict[str, int] | None = None,
        failures: dict[str, CatalogError] | None = None,
    ) -> None:
        self.manifest = manifest
        self.tree = (
            {"screenshots/lantern.png": 10, "screenshots/lantern-sans.png": 10}
            if tree is None
            else tree
        )
        self.failures = failures or {}
        self.requests: list[str] = []
        self.release = {
            "tag_name": "v1",
            "published_at": "2026-09-01T00:00:00Z",
            "draft": False,
            "prerelease": False,
            "body": None,
            "assets": [
                self.asset(1, "Lantern.nnwtheme.zip"),
                self.asset(2, "Lantern.Sans.nnwtheme.zip"),
            ],
        }

    @staticmethod
    def asset(asset_id: int, name: str) -> dict[str, Any]:
        return {
            "id": asset_id,
            "name": name,
            "state": "uploaded",
            "browser_download_url": f"https://github.com/example/lantern/{name}",
            "download_count": asset_id,
        }

    def json(self, path: str) -> Any:
        self.requests.append(path)
        if path in self.failures:
            raise self.failures[path]
        if path.endswith("/releases/latest"):
            return self.release
        if "/releases?" in path:
            return [self.release]
        if path == "/repos/example/lantern/contents/nnw-marketplace.toml?ref=v1":
            if self.manifest is None:
                raise CatalogNotFound(path)
            return self.manifest
        if path == "/repos/example/lantern/git/trees/v1?recursive=1":
            return {
                "tree": [{"path": p, "type": "blob", "size": size} for p, size in self.tree.items()]
            }
        if path == "/repos/example/lantern/git/trees/main?recursive=1":
            return {"tree": [{"path": "docs/screenshot.png", "type": "blob", "size": 10}]}
        raise CatalogNotFound(path)

    def bytes(self, url: str) -> bytes:
        if url.endswith("Sans.nnwtheme.zip"):
            plist = plist_with(ThemeIdentifier="org.example.lantern-sans", Name="Lantern Sans")
            return theme_archive("Lantern Sans.nnwtheme/", **{"Info.plist": plist})
        plist = plist_with(ThemeIdentifier="org.example.lantern", Name="Lantern")
        return theme_archive("Lantern.nnwtheme/", **{"Info.plist": plist})


LANTERN = REPOSITORY | {
    "full_name": "example/lantern",
    "html_url": "https://github.com/example/lantern",
    "description": "Two editorial themes.",
}
RAW = "https://raw.githubusercontent.com/example/lantern"


class HostedGalleryIndexTests(unittest.TestCase):
    def index(self, github: ManifestGitHub) -> tuple[dict[str, Theme], list[str]]:
        themes, errors = index_repository(github, LANTERN, {})
        return {theme.id: theme for theme in themes}, errors

    def test_gives_each_theme_its_own_card_copy(self) -> None:
        github = ManifestGitHub(manifest_payload(LANTERN_MANIFEST))
        themes, errors = self.index(github)
        self.assertEqual(errors, [])
        self.assertEqual(
            [(t.name, t.description, t.screenshot_url) for t in themes.values()],
            [
                ("Lantern", "The serif one.", f"{RAW}/refs/tags/v1/screenshots/lantern.png"),
                (
                    "Lantern Sans (Beta)",
                    "The sans one.",
                    f"{RAW}/refs/tags/v1/screenshots/lantern-sans.png",
                ),
            ],
        )
        self.assertEqual(themes["org.example.lantern-sans"].downloads, 2)
        self.assertNotIn("/repos/example/lantern/git/trees/main?recursive=1", github.requests)

    def test_without_a_manifest_themes_share_repository_defaults(self) -> None:
        themes, errors = self.index(ManifestGitHub())
        self.assertEqual(errors, [])
        self.assertEqual(
            {(t.name, t.description, t.screenshot_url) for t in themes.values()},
            {
                (name, "Two editorial themes.", f"{RAW}/main/docs/screenshot.png")
                for name in ("Lantern", "Lantern Sans")
            },
        )

    def test_unmentioned_theme_keeps_repository_defaults(self) -> None:
        manifest = '[[theme]]\nid = "org.example.lantern"\ndescription = "Serif."'
        themes, errors = self.index(ManifestGitHub(manifest_payload(manifest)))
        self.assertEqual(errors, [])
        self.assertEqual(themes["org.example.lantern"].description, "Serif.")
        self.assertEqual(themes["org.example.lantern-sans"].description, "Two editorial themes.")
        self.assertEqual(
            themes["org.example.lantern"].screenshot_url, f"{RAW}/main/docs/screenshot.png"
        )

    def test_invalid_manifest_falls_back_to_defaults(self) -> None:
        for manifest in (
            manifest_payload("[[theme]]\nid = 'org.example.lantern'\nsource = 'x/y'"),
            manifest_payload("not toml ="),
            manifest_payload(LANTERN_MANIFEST, kind="symlink"),
            [manifest_payload(LANTERN_MANIFEST)],
            {"type": "file"},
        ):
            with self.subTest(manifest=manifest):
                themes, errors = self.index(ManifestGitHub(manifest))
                self.assertEqual(len(themes), 2)
                self.assertEqual(
                    {t.description for t in themes.values()}, {"Two editorial themes."}
                )
                [error] = errors
                self.assertTrue(error.startswith("nnw-marketplace.toml: "), error)

    def test_cannot_add_a_theme_the_release_does_not_ship(self) -> None:
        manifest = LANTERN_MANIFEST + '\n[[theme]]\nid = "org.example.other"\ndescription = "x"\n'
        themes, errors = self.index(ManifestGitHub(manifest_payload(manifest)))
        self.assertEqual(sorted(themes), ["org.example.lantern", "org.example.lantern-sans"])
        self.assertEqual(errors, ["nnw-marketplace.toml: org.example.other is not in release v1"])

    def test_missing_screenshot_falls_back_to_repository_image(self) -> None:
        github = ManifestGitHub(
            manifest_payload(LANTERN_MANIFEST), tree={"screenshots/lantern.png": 10}
        )
        themes, errors = self.index(github)
        self.assertEqual(
            errors,
            ["nnw-marketplace.toml: screenshot screenshots/lantern-sans.png is not in release v1"],
        )
        self.assertEqual(
            themes["org.example.lantern-sans"].screenshot_url, f"{RAW}/main/docs/screenshot.png"
        )
        self.assertEqual(themes["org.example.lantern-sans"].description, "The sans one.")

    def test_unreachable_manifest_falls_back_to_defaults(self) -> None:
        path = "/repos/example/lantern/contents/nnw-marketplace.toml?ref=v1"
        github = ManifestGitHub(failures={path: CatalogError("GitHub returned 502")})
        themes, errors = self.index(github)
        self.assertEqual(len(themes), 2)
        self.assertEqual(errors, ["nnw-marketplace.toml: GitHub returned 502"])

    def test_unreadable_release_tree_falls_back_to_repository_image(self) -> None:
        path = "/repos/example/lantern/git/trees/v1?recursive=1"
        github = ManifestGitHub(
            manifest_payload(LANTERN_MANIFEST), failures={path: CatalogError("GitHub returned 502")}
        )
        themes, errors = self.index(github)
        self.assertEqual(
            errors, ["nnw-marketplace.toml: could not check screenshots: GitHub returned 502"]
        )
        self.assertEqual(
            {t.screenshot_url for t in themes.values()}, {f"{RAW}/main/docs/screenshot.png"}
        )
        self.assertEqual(themes["org.example.lantern"].description, "The serif one.")

    def test_oversized_screenshot_falls_back_to_repository_image(self) -> None:
        tree = {"screenshots/lantern.png": 10, "screenshots/lantern-sans.png": 5 * 1024 * 1024 + 1}
        themes, errors = self.index(ManifestGitHub(manifest_payload(LANTERN_MANIFEST), tree=tree))
        self.assertEqual(
            errors,
            ["nnw-marketplace.toml: screenshot screenshots/lantern-sans.png is larger than 5 MiB"],
        )
        self.assertEqual(
            themes["org.example.lantern-sans"].screenshot_url, f"{RAW}/main/docs/screenshot.png"
        )

    def test_screenshot_path_must_be_a_file(self) -> None:
        github = ManifestGitHub(manifest_payload(LANTERN_MANIFEST))
        github.tree = {}
        original = github.json

        def json_with_directory(path: str) -> Any:
            if path.endswith("/git/trees/v1?recursive=1"):
                return {
                    "tree": [
                        {"path": "screenshots/lantern.png", "type": "tree"},
                        {"path": "screenshots/lantern-sans.png", "type": "blob", "size": 10},
                    ]
                }
            return original(path)

        github.json = json_with_directory  # type: ignore[method-assign]
        themes, errors = self.index(github)
        self.assertEqual(
            errors,
            ["nnw-marketplace.toml: screenshot screenshots/lantern.png is not in release v1"],
        )


class CuratedGalleryTests(unittest.TestCase):
    def write(self, directory: str, name: str, identifier: str = "org.example.reader") -> None:
        (Path(directory) / name).write_text(
            f'[[theme]]\nid = "{identifier}"\nsource = "example/reader"\n'
            '[theme.package]\ntag = "v1"\n'
        )

    def test_repository_galleries_are_valid(self) -> None:
        galleries = load_galleries(Path(__file__).parents[1] / "catalog" / "galleries")
        self.assertGreater(len(galleries), 0)
        for path, themes in galleries:
            with self.subTest(path=path.name):
                self.assertTrue(themes)

    def test_rejects_an_identifier_listed_by_two_galleries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.write(directory, "a.toml")
            self.write(directory, "b.toml")
            with self.assertRaisesRegex(CatalogAborted, "already listed"):
                load_galleries(Path(directory))

    def test_invalid_gallery_stops_the_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "broken.toml").write_text('[[theme]]\nid = "a"\n')
            with self.assertRaisesRegex(CatalogAborted, "broken.toml"):
                load_galleries(Path(directory))

    def test_missing_directory_has_no_galleries(self) -> None:
        self.assertEqual(load_galleries(Path("/nonexistent/galleries")), [])

    def test_curated_entry_needs_its_identifier_in_the_package(self) -> None:
        item = GalleryTheme(
            id="org.example.Missing",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        themes, errors = index_curated_item(ReleaseGitHub(None), item)
        self.assertEqual(themes, [])
        self.assertEqual(
            errors,
            ["Reader.nnwtheme.zip: no valid .nnwtheme package with identifier org.example.Missing"],
        )

    def test_curated_display_overrides_package_metadata(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            name="Reader Deluxe",
            description="Curated copy.",
            screenshot="https://example.org/reader.png",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        [theme], _ = index_curated_item(ReleaseGitHub(None), item)
        self.assertEqual(
            (theme.name, theme.description, theme.screenshot_url),
            ("Reader Deluxe", "Curated copy.", "https://example.org/reader.png"),
        )

    def test_curated_entry_skips_unusable_sources_and_releases(self) -> None:
        item = GalleryTheme(
            id="org.example.Reader",
            source="example/reader",
            package=Package(tag="v2", asset="Reader.nnwtheme.zip"),
        )
        archived = ReleaseGitHub(None, archived=True)
        fork = ReleaseGitHub(None, fork=True)
        draft = ReleaseGitHub(None)
        draft.release["draft"] = True
        missing = ReleaseGitHub(None)
        missing.release["assets"] = []
        for github, message in (
            (archived, "source repository is archived"),
            (fork, "source repository is a fork"),
            (draft, "configured release is a draft"),
            (missing, "release v2 has no Reader.nnwtheme.zip asset"),
        ):
            with self.subTest(message=message):
                self.assertEqual(index_curated_item(github, item), ([], [message]))


class IndexGalleriesTests(unittest.TestCase):
    def test_indexes_every_entry_and_records_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "example.toml").write_text(
                '[[theme]]\nid = "org.example.Reader"\nsource = "example/reader"\n'
                'screenshot = "https://example.org/reader.png"\n'
                '[theme.package]\ntag = "v2"\nasset = "Reader.nnwtheme.zip"\n'
                '[[theme]]\nid = "org.example.Gone"\nsource = "example/gone"\n'
                '[theme.package]\ntag = "v1"\n'
            )
            themes, diagnostics = index_galleries(ReleaseGitHub(None), Path(directory))
        self.assertEqual([theme.id for theme in themes], ["org.example.Reader"])
        self.assertEqual(
            [(entry["repository"], entry["themes"]) for entry in diagnostics],
            [
                ("example: example/reader (org.example.Reader)", 1),
                ("example: example/gone (org.example.Gone)", 0),
            ],
        )
        self.assertEqual(diagnostics[0]["errors"], [])
        self.assertIn("no fixture for /repos/example/gone", diagnostics[1]["errors"][0])

    def test_build_reads_galleries_after_discovery_and_keeps_the_first_duplicate(self) -> None:
        discovered = sample_theme(5)
        curated = replace(discovered, repository="example/mirror")
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch("marketplace.catalog._github_token", return_value=None),
            mock.patch(
                "marketplace.catalog.discover_repositories",
                return_value=[REPOSITORY | {"archived": False, "fork": False}],
            ),
            mock.patch(
                "marketplace.catalog.index_repository",
                return_value=([discovered], []),
            ),
            mock.patch(
                "marketplace.catalog.index_galleries", return_value=([curated], [])
            ) as index_galleries_mock,
        ):
            galleries = Path(directory) / "galleries"
            with contextlib.redirect_stdout(io.StringIO()) as log:
                payload = build_catalog(
                    Path(directory) / "themes.json", galleries, Path(directory) / "cache.json"
                )
        self.assertEqual(index_galleries_mock.call_args.args[1], galleries)
        self.assertEqual([theme["repository"] for theme in payload["themes"]], ["example/reader"])
        self.assertIn(
            "  example/mirror: Reader isn't listed: Reader from example/reader already uses "
            "its ThemeIdentifier, org.example.Reader\n",
            log.getvalue(),
        )
