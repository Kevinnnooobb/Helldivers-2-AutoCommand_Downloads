"""Publish files staged by the private H2AC build workflows."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import quote

SEMVER = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
REVISION = r"[1-9][0-9]{0,15}"
PORTABLE = "h2ac-rs-windows-x64-portable.exe"


def run(*args, stdin=None):
    return subprocess.run(args, input=stdin, stdout=subprocess.PIPE, check=True).stdout


def gh(*args):
    return run("gh", *args)


def git(*args, stdin=None):
    return run("git", *args, stdin=stdin)


def read_release(tag):
    """Return a release including drafts. Only a successful list can establish absence."""
    releases = gh(
        "api", "--paginate", f"repos/{os.environ['GITHUB_REPOSITORY']}/releases?per_page=100",
        "--jq", f'.[] | select(.tag_name == "{tag}")',
    )
    items = [json.loads(line) for line in releases.decode().splitlines() if line.strip()]
    if not items:
        return None
    if len(items) > 1:
        raise RuntimeError(f"Multiple releases found for tag {tag}")
    return items[0]


def wait_for_release(tag, attempts=15, delay=2):
    """Wait for GitHub's release list API to reflect a newly created draft."""
    for attempt in range(attempts):
        release = read_release(tag)
        if release is not None:
            return release
        if attempt + 1 < attempts:
            time.sleep(delay)
    return None


def channel_head(channel, filename):
    ref = f"refs/heads/{channel}"
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", "origin", ref],
        stdout=subprocess.PIPE,
    )
    if result.returncode == 2:
        return None, None
    result.check_returncode()
    git("fetch", "--no-tags", "origin", ref)
    previous = git("rev-parse", "FETCH_HEAD").decode().strip()
    return previous, git("show", f"{previous}:{filename}")


def advance_channel(channel, filename, manifest, previous):
    blob = git("hash-object", "-w", "--stdin", stdin=manifest).decode().strip()
    tree = git("mktree", stdin=f"100644 blob {blob}\t{filename}\n".encode()).decode().strip()
    parents = ["-p", previous] if previous else []
    commit = git("commit-tree", tree, *parents, "-m", f"Publish {filename}").decode().strip()
    git("push", "origin", f"{commit}:refs/heads/{channel}")


def app_manifest(tag, payload, files):
    installers = [name for name in files if re.fullmatch(r"[A-Za-z0-9_.-]+setup\.exe", name)]
    if len(installers) != 1:
        raise ValueError("Expected exactly one Windows installer")
    installer, = installers
    signature = f"{installer}.sig"
    if files != {installer, signature, PORTABLE}:
        raise ValueError("Unexpected or missing Windows release files")
    sig = (payload / signature).read_text(encoding="utf-8").strip()
    if not sig:
        raise ValueError("Empty Windows installer signature")
    repo = os.environ["GITHUB_REPOSITORY"]
    return {
        "version": tag.removeprefix("test-").removeprefix("v"),
        "notes": f"H2AC {tag}",
        "platforms": {
            "windows-x86_64": {
                "url": f"https://github.com/{repo}/releases/download/{tag}/{quote(installer)}",
                "signature": sig,
            }
        },
    }


CONTENT_MANIFEST = "content-v2.json"
CONTENT_MODULES = {"catalog", "weapons", "armor-helmets", "icons-display",
                   "icons-recognition", "icons-additions", "equipment-assets"}


def content_manifest(tag, payload, files):
    raw = (payload / CONTENT_MANIFEST).read_bytes()
    manifest = json.loads(raw)
    revision = int(tag.rsplit("-", 1)[1])
    if (not 1 <= revision <= 9_007_199_254_740_991
            or type(manifest["revision"]) is not int or manifest["revision"] != revision
            or manifest["manifest_version"] != 2 or manifest["schema_version"] != 1):
        raise ValueError("Content manifest does not match the release")
    modules = manifest["modules"]
    if set(modules) != CONTENT_MODULES:
        raise ValueError("Content manifest requires all seven modules")
    expected = {CONTENT_MANIFEST, *(f"module-{module}.zip" for module in CONTENT_MODULES)}
    if expected != files:
        raise ValueError("Unexpected or missing content files")
    for module, entry in modules.items():
        name = f"module-{module}.zip"
        if (entry["asset"] != name or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or not re.fullmatch(r"[0-9a-f]{64}", entry["content_sha256"])
                or type(entry["size"]) is not int
                or (payload / name).stat().st_size != entry["size"]):
            raise ValueError(f"Invalid metadata for {module}")
    return manifest, raw


def version_key(version):
    return tuple(map(int, version.split(".")))


def release_assets(release):
    repo = os.environ['GITHUB_REPOSITORY']
    names = gh('api', '--paginate', f"repos/{repo}/releases/{release['id']}/assets?per_page=100", '--jq', '.[].name')
    return set(names.decode().splitlines())


def publish_release(tag, paths, manifest_path, test, latest):
    release = read_release(tag)
    if release is None:
        gh("release", "create", tag, "--target", "main", "--draft", "--latest=false",
           "--title", f"H2AC {tag}", *(["--prerelease"] if test else []))
        release = wait_for_release(tag)
        if release is None:
            raise RuntimeError("Draft not found after creation")

    expected = {p.name for p in paths}
    existing = release_assets(release)
    if release["draft"]:
        if not existing <= expected:
            raise ValueError("Draft has unexpected assets")
        for start in range(0, len(paths), 80):
            gh("release", "upload", tag, *map(str, paths[start:start + 80]), "--clobber")
        for attempt in range(5):
            existing = release_assets(release)
            if existing == expected:
                break
            if attempt + 1 < 5:
                time.sleep(2)
        if existing != expected:
            raise ValueError("Draft is missing release assets")
        gh("release", "edit", tag, "--draft=false", "--latest" if latest else "--latest=false")
        return

    if existing != expected or release["prerelease"] != test:
        raise ValueError("Published release assets do not match this transfer")
    published = gh("release", "download", tag, "--pattern", manifest_path.name, "--output", "-")
    if published != manifest_path.read_bytes():
        raise ValueError("Published manifest differs from this transfer")


def main():
    ref = os.environ["GITHUB_REF_NAME"]
    match = re.fullmatch(r"incoming/(app|content)/(stable|test)/([^/]+)/[0-9]+-[0-9]+", ref)
    if match is None:
        raise ValueError("Invalid incoming branch")
    kind, channel, tag = match.groups()
    test = channel == "test"
    prefix = "test-" if test else ""
    tag_pattern = f"v{SEMVER}" if kind == "app" else f"content-v2-{REVISION}"
    if not re.fullmatch(prefix + tag_pattern, tag):
        raise ValueError("Invalid release tag")
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

    payload = Path("incoming")
    paths = sorted(payload.iterdir())
    if any(not p.is_file() or p.is_symlink() for p in paths):
        raise ValueError("Unexpected staged release entry")
    files = {p.name for p in paths}

    latest = kind == "app" and not test
    if kind == "app":
        filename = "latest.json"
        manifest = app_manifest(tag, payload, files)
        raw = (json.dumps(manifest, indent=2) + "\n").encode()
        feed = "h2ac-test-channel" if test else None
        compare = lambda item: version_key(item["version"])
    else:
        filename = CONTENT_MANIFEST
        manifest, raw = content_manifest(tag, payload, files)
        feed = "h2ac-test-content-v2-channel" if test else "h2ac-content-v2-channel"
        compare = lambda item: item["revision"]

    previous = None
    prior = None
    if feed:
        previous, prior = channel_head(feed, filename)
    elif latest:
        # Content and test releases never replace the default Latest app release.
        releases = gh("api", "--paginate",
                      f"repos/{os.environ['GITHUB_REPOSITORY']}/releases?per_page=100",
                      "--jq", '.[] | select(.draft == false and .prerelease == false) | .tag_name')
        versions = [t[1:] for t in releases.decode().splitlines() if re.fullmatch(f"v{SEMVER}", t)]
        if versions and version_key(manifest["version"]) < max(map(version_key, versions)):
            raise ValueError("A newer stable application version has already been published")
    if prior and compare(manifest) < compare(json.loads(prior)):
        raise ValueError("A newer update has already been published")
    if prior and compare(manifest) == compare(json.loads(prior)) and prior != raw:
        raise ValueError("The update channel already has a different manifest for this version")

    with tempfile.TemporaryDirectory() as staging:
        manifest_path = Path(staging) / filename
        manifest_path.write_bytes(raw)
        if kind == "app":
            paths.append(manifest_path)
        publish_release(tag, paths, manifest_path, test, latest)
    if feed and prior != raw:
        advance_channel(feed, filename, raw, previous)
    git("push", "origin", "--delete", ref)


if __name__ == "__main__":
    main()
