"""Tests for release versioning, README notes, packaging, and publication retries."""

# unittest assertions keep release tests independent of integration dependencies.
# ruff: noqa: PT009, PT027

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts.release import (
    MANIFEST,
    _git,
    build_archive,
    prepare_release,
    publish_release,
    release_is_enabled,
    roll_changelog,
)

CHANGELOG = """# HA Geist

## Changelog

### Unreleased

- New behavior.

### 0.1.1

- Previous behavior.

## Development

### Unreleased

Unrelated documentation.
"""


class TestRelease(unittest.TestCase):
    """Validate releases without Home Assistant or external GitHub operations."""

    def test_skip_release_checks_the_pr_title_and_exact_merge_header(self) -> None:
        """Skip marked merges even when newer unmarked commits are on main."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _git(root, "init", "--initial-branch=main")
            _git(root, "config", "user.name", "Release test")
            _git(root, "config", "user.email", "test@example.invalid")
            for title, subject, expected in (
                ("Update dependencies", "[skip release] Merge pull request #13", False),
                ("Update dependencies", "[SKIP RELEASE] Squashed update", False),
                ("Update dependencies", "Merge update [Skip Release]", False),
                ("[skip release] Update dependencies", "Merge update", False),
                ("[SKIP RELEASE] Update dependencies", "Merge update", False),
                ("Update dependencies", "Merge update", True),
            ):
                with self.subTest(title=title, subject=subject):
                    _git(
                        root,
                        "commit",
                        "--allow-empty",
                        "-m",
                        subject,
                        "-m",
                        "Co-authored-by: Copilot "
                        "<223556219+Copilot@users.noreply.github.com>",
                    )
                    merge_commit = _git(root, "rev-parse", "HEAD")
                    _git(
                        root,
                        "commit",
                        "--allow-empty",
                        "-m",
                        "Later unmarked merge",
                        "-m",
                        "Co-authored-by: Copilot "
                        "<223556219+Copilot@users.noreply.github.com>",
                    )
                    self.assertEqual(
                        release_is_enabled(root, title, merge_commit), expected
                    )

    def test_changelog_rollover_preserves_history_and_other_sections(self) -> None:
        """Move only the changelog's Unreleased notes and retain newline style."""
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                source = CHANGELOG.replace("\n", newline)
                result = roll_changelog(source, "0.1.2")
                self.assertIn(
                    f"### Unreleased{newline}{newline}### 0.1.2{newline}"
                    f"{newline}- New behavior.",
                    result,
                )
                self.assertTrue(result.endswith(source[source.index("### 0.1.1") :]))

    def test_empty_notes_are_explicit_and_invalid_sections_fail(self) -> None:
        """Empty notes produce a notice; missing or duplicate sections are errors."""
        self.assertIn(
            "- No changelog entries were provided.",
            roll_changelog(CHANGELOG.replace("- New behavior.", ""), "0.1.2"),
        )
        for source in (
            CHANGELOG.replace("## Changelog", "## History"),
            CHANGELOG.replace("### Unreleased", "### Pending"),
            CHANGELOG.replace("### 0.1.1", "### 0.1.2"),
            CHANGELOG.replace("### 0.1.1", "### Unreleased"),
            CHANGELOG + "\n## Changelog\n\n### Unreleased\n",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                roll_changelog(source, "0.1.2")

    def test_preparation_reuses_a_pr_release_after_main_advances(self) -> None:
        """Reruns recover the same tagged tree even after another PR is released."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            remote = root / "remote.git"
            checkout = root / "checkout"
            _git(root, "init", "--bare", "--initial-branch=main", str(remote))
            _git(root, "clone", str(remote), str(checkout))
            _git(checkout, "config", "user.name", "Release test")
            _git(checkout, "config", "user.email", "test@example.invalid")
            (checkout / MANIFEST.parent).mkdir(parents=True)
            (checkout / MANIFEST).write_text(
                json.dumps({"version": "0.1.1"}), encoding="utf-8"
            )
            (checkout / "README.md").write_text(CHANGELOG, encoding="utf-8")
            _git(checkout, "add", ".")
            _git(
                checkout,
                "commit",
                "-m",
                "Initial fixture",
                "-m",
                "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>",
            )
            _git(checkout, "push", "origin", "main")
            self.assertEqual(prepare_release(checkout, 12), "v0.1.2")
            released_commit = _git(checkout, "rev-parse", "HEAD")
            self.assertEqual(prepare_release(checkout, 13), "v0.1.3")
            self.assertEqual(prepare_release(checkout, 12), "v0.1.2")
            self.assertEqual(_git(checkout, "rev-parse", "HEAD"), released_commit)
            self.assertEqual(
                json.loads((checkout / MANIFEST).read_text(encoding="utf-8"))[
                    "version"
                ],
                "0.1.2",
            )

    def test_existing_tag_is_never_overwritten(self) -> None:
        """A conflicting release tag fails rather than publishing another tree."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch(
                    "scripts.release._git",
                    side_effect=[
                        "",
                        "",
                        "",
                        "base",
                        "",
                        '{"version":"0.1.1"}',
                        "v0.1.2",
                    ],
                ),
                self.assertRaisesRegex(ValueError, "refusing to overwrite"),
            ):
                prepare_release(root, 12)

    def test_zip_contains_installable_sources_not_compiled_caches(self) -> None:
        """The ZIP contains manifest/translations at root, not Python caches."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            integration = root / MANIFEST.parent
            (integration / "translations").mkdir(parents=True)
            (integration / "__pycache__").mkdir()
            (root / MANIFEST).write_text('{"version":"0.1.2"}', encoding="utf-8")
            (integration / "__init__.py").write_text("", encoding="utf-8")
            (integration / "translations" / "en.json").write_text(
                "{}", encoding="utf-8"
            )
            (integration / "__pycache__" / "cached.pyc").write_bytes(b"cache")
            archive = build_archive(root, root / "artifacts")
            with zipfile.ZipFile(archive) as package:
                self.assertEqual(
                    set(package.namelist()),
                    {"manifest.json", "__init__.py", "translations/en.json"},
                )
                self.assertEqual(
                    json.loads(package.read("manifest.json"))["version"], "0.1.2"
                )

    def test_publication_uses_readme_notes_and_recovers_drafts(self) -> None:
        """Create releases with README notes or resume missing assets/drafts."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text(
                roll_changelog(CHANGELOG, "0.1.2"), encoding="utf-8"
            )
            artifact = root / "ha_geist-v0.1.2.zip"
            artifact.write_bytes(b"zip")
            published = json.dumps(
                {
                    "tagName": "v0.1.2",
                    "isDraft": False,
                    "isPrerelease": False,
                    "assets": [{"name": artifact.name, "size": 3}],
                }
            )
            for existing in (
                "",
                json.dumps(
                    {
                        "tag_name": "v0.1.2",
                        "draft": True,
                        "prerelease": False,
                        "assets": [],
                    }
                ),
            ):
                with (
                    self.subTest(existing=existing),
                    patch(
                        "scripts.release._gh",
                        side_effect=[existing, "", published]
                        if not existing
                        else [existing, "", "", published],
                    ) as gh,
                ):
                    publish_release(root, "v0.1.2", artifact, "owner/repo")
                    commands = [call.args for call in gh.call_args_list]
                    if not existing:
                        create = commands[1]
                        self.assertIn("--generate-notes", create)
                        self.assertEqual(
                            create[create.index("--notes") + 1], "- New behavior."
                        )
                    else:
                        self.assertEqual(commands[1][:2], ("release", "upload"))
                        self.assertIn("--draft=false", commands[2])
