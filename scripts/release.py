"""Prepare, package, and publish HA Geist releases using the README changelog."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import zipfile
from pathlib import Path

MANIFEST = Path("custom_components") / "ha_geist" / "manifest.json"
VERSION_PATTERN = r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
LOGGER = logging.getLogger(__name__)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode:
        LOGGER.error("%s", result.stderr.strip())
    result.check_returncode()
    return result.stdout.strip()


def _gh(*args: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["gh", *args],  # noqa: S607
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode:
        LOGGER.error("%s", result.stderr.strip())
    result.check_returncode()
    return result.stdout


def _version(manifest: str) -> str:
    value = json.loads(manifest)["version"]
    if not isinstance(value, str) or not re.fullmatch(VERSION_PATTERN, value):
        msg = "The integration manifest must contain a three-part release version"
        raise ValueError(msg)
    return value


def _section(text: str, heading: str) -> re.Match[str]:
    changelogs = list(
        re.finditer(
            r"^## Changelog[ \t]*\r?\n(?P<body>.*?)(?=^## [^\r\n]*\r?$|\Z)",
            text,
            re.MULTILINE | re.DOTALL,
        )
    )
    if len(changelogs) != 1:
        msg = "README.md must contain exactly one Changelog section"
        raise ValueError(msg)
    pattern = re.compile(
        rf"^### {re.escape(heading)}[ \t]*\r?\n"
        r"(?P<notes>.*?)(?=^### [^\r\n]*\r?$|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    sections = list(
        pattern.finditer(text, changelogs[0].start("body"), changelogs[0].end("body"))
    )
    if len(sections) != 1:
        msg = f"The changelog must contain exactly one {heading} section"
        raise ValueError(msg)
    return sections[0]


def roll_changelog(text: str, version: str) -> str:
    """Move Unreleased notes into a new version section, preserving other text."""
    unreleased = _section(text, "Unreleased")
    body = text[unreleased.start() : unreleased.end()]
    newline = "\r\n" if "\r\n" in body else "\n"
    notes = unreleased["notes"].strip("\r\n")
    if not notes.strip():
        notes = "- No changelog entries were provided."
    if re.search(rf"^### {re.escape(version)}[ \t]*\r?$", text, re.MULTILINE):
        msg = f"The changelog already contains version {version}"
        raise ValueError(msg)
    replacement = (
        f"### Unreleased{newline}{newline}### {version}{newline}{newline}"
        f"{notes}{newline}{newline}"
    )
    return text[: unreleased.start()] + replacement + text[unreleased.end() :]


def release_is_enabled(root: Path, pull_request_title: str, merge_commit: str) -> bool:
    """Honor skip markers in the PR title or the exact merge commit's subject."""
    subject = _git(root, "show", "-s", "--format=%s", merge_commit, "--")
    marker = "[skip release]"
    return marker not in pull_request_title.lower() and marker not in subject.lower()


def prepare_release(root: Path, pull_request: int) -> str:
    """Atomically push a version commit/tag, or resume this PR's existing release."""
    if pull_request < 1:
        msg = "A positive pull request number is required"
        raise ValueError(msg)
    marker = f"HA-Geist-Release-PR: {pull_request}"
    _git(root, "config", "user.name", "github-actions[bot]")
    _git(
        root,
        "config",
        "user.email",
        "41898282+github-actions[bot]@users.noreply.github.com",
    )
    for _attempt in range(5):
        _git(root, "fetch", "--tags", "origin", "main")
        base = _git(root, "rev-parse", "origin/main")
        matches = _git(
            root, "log", "--format=%H", f"--grep=^{marker}$", "origin/main"
        ).splitlines()
        if len(matches) > 1:
            msg = f"Multiple release commits claim PR {pull_request}"
            raise ValueError(msg)
        if matches:
            commit = matches[0]
            version = _version(_git(root, "show", f"{commit}:{MANIFEST.as_posix()}"))
            tag = f"v{version}"
            if _git(root, "rev-parse", f"refs/tags/{tag}^{{commit}}") != commit:
                msg = f"Release tag {tag} does not match the existing release commit"
                raise ValueError(msg)
            _git(root, "switch", "--detach", commit)
            return tag

        source = _git(root, "show", f"{base}:{MANIFEST.as_posix()}")
        current = _version(source)
        major, minor, patch = current.split(".")
        version = f"{major}.{minor}.{int(patch) + 1}"
        tag = f"v{version}"
        if _git(root, "tag", "--list", tag):
            msg = f"Tag {tag} already exists; refusing to overwrite it"
            raise ValueError(msg)
        _git(root, "switch", "--detach", base)
        readme = root / "README.md"
        updated = roll_changelog(readme.read_bytes().decode("utf-8"), version)
        manifest = json.loads(source)
        manifest["version"] = version
        (root / MANIFEST).write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        readme.write_bytes(updated.encode("utf-8"))
        _git(root, "add", "--", str(MANIFEST), "README.md")
        _git(
            root,
            "commit",
            "-m",
            f"Release {tag}",
            "-m",
            f"{marker}\n\nCo-authored-by: Copilot "
            "<223556219+Copilot@users.noreply.github.com>",
        )
        _git(root, "tag", tag)
        try:
            _git(root, "push", "--atomic", "origin", "HEAD:main", f"refs/tags/{tag}")
        except subprocess.CalledProcessError:
            _git(root, "tag", "--delete", tag)
            _git(root, "fetch", "--tags", "origin", "main")
            if _git(root, "rev-parse", "origin/main") == base:
                raise
            LOGGER.warning("main advanced while preparing the release; retrying")
        else:
            return tag
    msg = "main kept advancing while preparing the release; rerun the workflow"
    raise RuntimeError(msg)


def build_archive(root: Path, output: Path) -> Path:
    """Build an integration ZIP with manifest and translations at the ZIP root."""
    version = _version((root / MANIFEST).read_text(encoding="utf-8"))
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"ha_geist-v{version}.zip"
    integration = root / MANIFEST.parent
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
        for path in sorted(integration.rglob("*")):
            if path.is_file() and path.suffix in {".py", ".json"}:
                package.write(path, path.relative_to(integration).as_posix())
    return archive


def publish_release(root: Path, tag: str, artifact: Path, repository: str) -> None:
    """Publish changelog/generated notes and resume an incomplete GitHub release."""
    if not re.fullmatch(f"v{VERSION_PATTERN}", tag):
        msg = "A three-part version tag is required"
        raise ValueError(msg)
    if artifact.name != f"ha_geist-{tag}.zip" or artifact.stat().st_size == 0:
        msg = "The release ZIP must exist and match the release tag"
        raise ValueError(msg)
    notes = _section((root / "README.md").read_text(encoding="utf-8"), tag[1:])[
        "notes"
    ].strip()
    if not notes:
        msg = "The release changelog section is empty"
        raise ValueError(msg)
    releases = [
        json.loads(line)
        for line in _gh(
            "api",
            f"repos/{repository}/releases",
            "--paginate",
            "--jq",
            ".[] | {tag_name,draft,prerelease,assets} | @json",
        ).splitlines()
    ]
    matches = [release for release in releases if release["tag_name"] == tag]
    if len(matches) > 1:
        msg = f"Multiple GitHub releases match {tag}"
        raise ValueError(msg)
    if not matches:
        _gh(
            "release",
            "create",
            tag,
            str(artifact),
            "--repo",
            repository,
            "--verify-tag",
            "--generate-notes",
            "--notes",
            notes,
            "--title",
            f"HA Geist {tag}",
        )
    else:
        release = matches[0]
        if release["prerelease"]:
            msg = f"Existing release {tag} is a prerelease"
            raise ValueError(msg)
        if not any(
            asset["name"] == artifact.name
            and asset["state"] == "uploaded"
            and asset["size"] > 0
            for asset in release["assets"]
        ):
            _gh(
                "release",
                "upload",
                tag,
                str(artifact),
                "--clobber",
                "--repo",
                repository,
            )
        if release["draft"]:
            _gh("release", "edit", tag, "--draft=false", "--repo", repository)
    published = json.loads(
        _gh(
            "release",
            "view",
            tag,
            "--repo",
            repository,
            "--json",
            "tagName,isDraft,isPrerelease,assets",
        )
    )
    if (
        published["tagName"] != tag
        or published["isDraft"]
        or published["isPrerelease"]
        or not any(
            asset["name"] == artifact.name and asset["size"] > 0
            for asset in published["assets"]
        )
    ):
        msg = f"Release {tag} was not published with the expected ZIP"
        raise RuntimeError(msg)
    LOGGER.info("Published and verified %s", tag)


def main() -> None:
    """Run a release workflow step."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check")
    check.add_argument("--pull-request-title", required=True)
    check.add_argument("--merge-commit", required=True)
    check.add_argument("--output", required=True, type=Path)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--pull-request", required=True, type=int)
    prepare.add_argument("--output", required=True, type=Path)
    build = commands.add_parser("build")
    build.add_argument("--output-dir", required=True, type=Path)
    publish = commands.add_parser("publish")
    publish.add_argument("--tag", required=True)
    publish.add_argument("--artifact", required=True, type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    root = Path(__file__).resolve().parents[1]
    if args.command == "check":
        enabled = release_is_enabled(root, args.pull_request_title, args.merge_commit)
        LOGGER.info(
            "Release %s for merge %s",
            "enabled" if enabled else "skipped",
            args.merge_commit,
        )
        with args.output.open("a", encoding="utf-8") as output:
            output.write(f"should_release={str(enabled).lower()}\n")
    elif args.command == "prepare":
        tag = prepare_release(root, args.pull_request)
        with args.output.open("a", encoding="utf-8") as output:
            output.write(f"tag={tag}\n")
    elif args.command == "build":
        LOGGER.info("%s", build_archive(root, args.output_dir))
    else:
        publish_release(root, args.tag, args.artifact, os.environ["GH_REPO"])


if __name__ == "__main__":
    main()
