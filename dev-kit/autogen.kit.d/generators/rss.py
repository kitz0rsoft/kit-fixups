#!/usr/bin/env python3
"""Generalized RSS-based custom generator for MARK devkit autogen.

Automatically enumerates versions and download artefacts from RSS/Atom feeds.
The feed is the source of truth — no hardcoded versions or assets required.

Supported sources: SourceForge, GNU, GitHub Releases RSS, any RSS/Atom with file items.

## Spec Pattern (automatic mode)

When rss_feed is provided, the generator auto-enumerates versions and artifacts:

    media_sound_pkg:
      generator: generators/rss.py
      defaults:
        template: templates/simple.tmpl
        files_dir: '{{ .Values.pn }}'
        category: media-sound
        generator_opts:
          enable_set_version: "true"
      packages:
        - pkgname:
            vars:
              rss_feed:
                url: https://sourceforge.net/projects/.../rss
                matcher: 'TiMidity\\+\\+-(.+?)\\.tar'   # version capture group
                artifact_pattern: '.tar\\.(xz|gz|bz2)$'     # only source archives
                exclude_patterns: ['-w32-', '-win-', '-git-hourly']  # skip binaries
              # version and assets are OPTIONAL — auto-enumerated from feed
              # If version is specified, it selects the highest matching version
              # If omitted, the latest version from the feed is used.
              body: |
                # ebuild functions here

## Artifact Filtering

artifact_pattern: regex to match desired artifact filenames (e.g., '.tar.xz$')
exclude_patterns: list of strings to exclude (e.g., '-w32-', '-windows-', 'git-hourly')

If no pattern/exclude specified, only .tar.(xz|gz|bz2|zst) files are selected (source archives).

## Version Format Handling

Versions are extracted from artifact filenames. Supports semantic, date-based, and simple numeric.
Sorting is done by version component (semantic), or raw string (date-based).
"""

import re
import sys
import urllib.request
from typing import Optional
import yaml
import xml.etree.ElementTree as ET
from urllib.parse import unquote


# Namespaces used by SourceForge RSS feeds
NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "files": "https://sourceforge.net/api/files.rdf#",
    "media": "http://video.search.yahoo.com/mrss/",
    "doap": "http://usefulinc.com/ns/doap#",
    "sf": "https://sourceforge.net/api/sfelements.rdf#",
}


DEFAULT_ARTIFACT_PATTERNS = [
    re.compile(r"\.tar\.(xz|gz|bz2|zst)$", re.IGNORECASE),
]

DEFAULT_EXCLUDE_PATTERNS = [
    re.compile(r"-w32-", re.IGNORECASE),
    re.compile(r"-win", re.IGNORECASE),
    re.compile(r"-linux-", re.IGNORECASE),
    re.compile(r"-git-hourly", re.IGNORECASE),
    re.compile(r"-git-daily", re.IGNORECASE),
    re.compile(r"-snapshot", re.IGNORECASE),
    re.compile(r"-dev", re.IGNORECASE),
    re.compile(r"-rc[0-9]", re.IGNORECASE),
    re.compile(r"\.txt$", re.IGNORECASE),
    re.compile(r"\.sha[256]$", re.IGNORECASE),
    re.compile(r"\.sig$", re.IGNORECASE),
    re.compile(r"\.asc$", re.IGNORECASE),
    re.compile(r"\.md5$", re.IGNORECASE),
]


def parse_version_key(v: str):
    """Create a sort key for version strings.

    Handles:
      - Semantic: "2.15.0" → (2, 15, 0)
      - Date-based: "20060219" → (1, "20060219")
      - Simple: "12" → (2, "12")
    """
    parts = v.split(".")
    # Try semantic (all numeric parts)
    try:
        # Numeric releases must rank above date/fallback tags under reverse sort.
        return (2, tuple(int(p) for p in parts))
    except ValueError:
        pass
    # Try date-based (single numeric string of 8+ digits)
    if re.match(r"^\d{8,}$", v):
        return (1, v)
    # Fallback to string sort
    return (0, v)


def fetch_rss_feed(rss_url: str) -> list[dict]:
    """Fetch and parse RSS feed into structured items.

    Each item includes:
      - title: filename from feed
      - download_url: actual download URL
      - version: extracted version string
      - size: file size in bytes
      - md5: md5 hash if available

    Returns:
        List of item dicts, or empty list on failure.
    """
    req = urllib.request.Request(rss_url, headers={"User-Agent": "rss-generator/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            xml_data = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        print(f"Warning: Could not fetch RSS feed {rss_url}: {e}", file=sys.stderr)
        return []

    # Try multiple XML parsing strategies
    items = []

    # Strategy 1: Parse as RSS 2.0 (most common)
    try:
        root = ET.fromstring(xml_data)
        for item in root.iter("item"):
            title_elem = item.find("title")
            link_elem = item.find("link")
            media_content = item.find("{http://video.search.yahoo.com/mrss/}content")
            # hash is nested inside media:content, not a direct child of item
            media_hash = ""
            if media_content is not None:
                hash_elem = media_content.find("{http://video.search.yahoo.com/mrss/}hash")
                if hash_elem is not None and hash_elem.text:
                    media_hash = hash_elem.text.strip()
            files_extra = item.find("{https://sourceforge.net/api/files.rdf#}extra-info")

            title = title_elem.text.strip() if title_elem is not None and title_elem.text else ""
            link = link_elem.text.strip() if link_elem is not None and link_elem.text else ""
            media_url = media_content.get("url", "") if media_content is not None else ""
            md5 = media_hash
            size_str = media_content.get("filesize", "0") if media_content is not None else "0"

            # Use the media URL if available, otherwise fall back to link
            download_url = media_url if media_url else link

            # Also check for <guid> as fallback
            if not download_url:
                guid_elem = item.find("guid")
                if guid_elem is not None and guid_elem.text:
                    download_url = guid_elem.text

            items.append({
                "title": title,
                "download_url": download_url,
                "md5": md5,
                "size": int(size_str) if size_str.isdigit() else 0,
                "extra_info": files_extra.text.strip() if files_extra is not None and files_extra.text else "",
            })
    except ET.ParseError:
        pass

    # Strategy 2: Parse as Atom feed
    if not items:
        try:
            # Define atom namespace
            atom_ns = "{http://www.w3.org/2005/Atom}"
            root = ET.fromstring(xml_data)
            for entry in root.iter(f"{atom_ns}entry"):
                title_elem = entry.find(f"{atom_ns}title")
                link_elem = entry.find(f"{atom_ns}link")
                updated_elem = entry.find(f"{atom_ns}updated")

                title = title_elem.text.strip() if title_elem is not None and title_elem.text else ""
                link = ""
                if link_elem is not None:
                    link = link_elem.get("href", "") or ""

                items.append({
                    "title": title,
                    "download_url": link,
                    "updated": updated_elem.text if updated_elem is not None else "",
                    "md5": "",
                    "size": 0,
                    "extra_info": "",
                })
        except ET.ParseError:
            pass

    # Strategy 3: Fallback to regex-based extraction
    if not items:
        print("Warning: Could not parse RSS feed with XML parsers, falling back to regex", file=sys.stderr)
        title_re = re.compile(r"<(?:[^>]*>)*<![CDATA\[([^\]]+)]]>", re.IGNORECASE)
        link_re = re.compile(r"<(?:[^>]*>)*<link>([^<]+)</link>")
        titles = title_re.findall(xml_data)
        links = link_re.findall(xml_data)
        for i in range(min(len(titles), len(links))):
            items.append({
                "title": titles[i],
                "download_url": links[i],
                "md5": "",
                "size": 0,
                "extra_info": "",
            })

    return items


def extract_version_from_title(title: str, matcher: str) -> Optional[str]:
    """Extract version string from an RSS item title using the provided matcher regex.

    Args:
        title: The item title (e.g., "/TiMidity++/TiMidity++-2.15.0/TiMidity++-2.15.0.tar.xz")
        matcher: Regex pattern with a capture group for the version

    Returns:
        Version string if match found, None otherwise.
    """
    if not matcher:
        # If no matcher, try to extract version from filename pattern
        # Look for version-like patterns: X.Y.Z, X.Y.Z-date, YYYYMMDD
        basename = title.rstrip("/").split("/")[-1] if "/" in title else title
        # Try pattern: name-X.Y.Z.ext
        m = re.search(r"[-_](\d+(?:\.\d+)+)(?:[._-]?\d{8})?(?=[.\s\-/]|$)", basename)
        if m:
            return m.group(1)
        return None

    match = re.search(matcher, title)
    if match:
        # Get the first capture group
        raw = match.group(1)
        # Clean up: if capture includes path separator, take only the version portion
        if "/" in raw:
            raw = raw.split("/")[0]
        return raw
    return None


def is_desired_artifact(title: str, artifact_patterns: Optional[list[re.Pattern]] = None,
                        exclude_patterns: Optional[list[re.Pattern]] = None) -> bool:
    """Check if an artifact matches the desired patterns and is not excluded.

    Args:
        title: The item title/filename
        artifact_patterns: Patterns to include (if None, uses defaults)
        exclude_patterns: Patterns to exclude (if None, uses defaults)

    Returns:
        True if the artifact should be included.
    """
    if artifact_patterns is None:
        artifact_patterns = DEFAULT_ARTIFACT_PATTERNS
    if exclude_patterns is None:
        exclude_patterns = DEFAULT_EXCLUDE_PATTERNS

    basename = title.rstrip("/").split("/")[-1] if "/" in title else title

    # Check exclusions on FULL title (path-level patterns like "git-hourly" appear in path)
    for pat in exclude_patterns:
        if pat.search(title):
            return False

    # Check inclusions on basename
    if artifact_patterns:
        return any(pat.search(basename) for pat in artifact_patterns)

    # No inclusion patterns = accept all non-excluded
    return True


def build_artefacts(items: list[dict], version: str, matcher: str,
                    artifact_patterns: Optional[list[re.Pattern]] = None,
                    exclude_patterns: Optional[list[re.Pattern]] = None) -> list[dict]:
    """Build artefact list from RSS feed items for a specific version.

    Args:
        items: Parsed RSS feed items
        version: Target version string
        matcher: Regex pattern for version extraction
        artifact_patterns: Patterns to include (defaults to source archives)
        exclude_patterns: Patterns to exclude (defaults to binaries/docs)

    Returns:
        List of artefact dicts with url, name, use, and md5.
    """
    artefacts = []

    for item in items:
        title = item["title"]
        extract = title  # Extract basename for matching

        # Extract version from title
        item_version = extract_version_from_title(extract, matcher)
        if item_version != version:
            continue

        # Check if this artifact matches desired patterns
        if not is_desired_artifact(extract, artifact_patterns, exclude_patterns):
            continue

        artefact = {
            "url": item["download_url"],
            "name": extract.rstrip("/").split("/")[-1] if "/" in extract else extract,
            "use": "",
        }

        # Add md5 hash if available
        if item.get("md5"):
            artefact["md5"] = item["md5"]

        artefacts.append(artefact)

    return artefacts


def enumerate_all_versions_and_artefacts(rss_url: str, matcher: str,
                                          artifact_patterns: Optional[list[re.Pattern]] = None,
                                          exclude_patterns: Optional[list[re.Pattern]] = None,
                                          target_version: Optional[str] = None) -> dict:
    """Enumerate all versions and their artefacts from RSS feed.

    Args:
        rss_url: RSS feed URL
        matcher: Regex pattern for version extraction
        artifact_patterns: Patterns to include (defaults to source archives)
        exclude_patterns: Patterns to exclude (defaults to binaries/docs)
        target_version: If specified, only return artefacts for this version

    Returns:
        Dict with:
          - versions: sorted list of version strings
          - artefacts: list of artefact dicts (all or filtered by version)
    """
    items = fetch_rss_feed(rss_url)
    if not items:
        return {"versions": [], "artefacts": []}

    # Extract all unique versions from items
    version_set = {}  # version -> list of items
    for item in items:
        ver = extract_version_from_title(item["title"], matcher)
        if ver and is_desired_artifact(item["title"], artifact_patterns, exclude_patterns):
            if ver not in version_set:
                version_set[ver] = []
            version_set[ver].append(item)

    # Sort versions (highest first)
    versions = sorted(version_set.keys(), key=parse_version_key, reverse=True)

    if not versions:
        return {"versions": [], "artefacts": []}

    # Filter artefacts
    if target_version:
        # Only artefacts for the specified version
        artefacts = build_artefacts(items, target_version, matcher,
                                    artifact_patterns, exclude_patterns)
    else:
        # Artefacts for the latest version (first in sorted list)
        latest = versions[0]
        artefacts = build_artefacts(items, latest, matcher,
                                    artifact_patterns, exclude_patterns)

    print(f"RSS feed {rss_url}: enumerated {len(versions)} version(s), "
          f"latest={versions[0] if versions else 'none'}, "
          f"{len(artefacts)} artefact(s) for {'all' if not target_version else target_version}",
          file=sys.stderr)

    return {"versions": versions, "artefacts": artefacts}


def resolve_template_vars(text: str, version: str) -> str:
    """Resolve {{ .Values.version }} template placeholders in text."""
    return text.replace("{{ .Values.version }}", str(version))


def build_artefacts_from_spec_assets(assets: list[dict], version: str) -> list[dict]:
    """Build artefact list from spec assets (legacy/fallback mode).

    Used when RSS feed is not configured — falls back to hardcoded assets.
    """
    artefacts = []
    for asset in assets:
        artefact = {
            "url": resolve_template_vars(asset["url"], version),
            "name": resolve_template_vars(asset["name"], version),
            "use": asset.get("use", ""),
        }
        artefacts.append(artefact)
    return artefacts


def get_pkg_name(atom: dict, atom_vars: dict, root_data: dict) -> str:
    """Extract package name from atom input, with fallbacks.
    
    Priority: root.name → atom.name → atom.package → vars._name → vars.name → unknown
    """
    name = root_data.get("name", "")
    if not name:
        name = atom.get("name", atom.get("package", ""))
    if not name:
        name = atom_vars.get("_name", atom_vars.get("name", ""))
    if not name:
        name = atom_vars.get("package", "")
    if not name:
        name = "unknown"
    return name


async def do_process(*, input_file: str, versions_file: str) -> None:
    """Process mode: extract version and artefacts from spec.

    Supports both automatic (RSS-based) and legacy (hardcoded assets) modes.
    """
    with open(input_file, "r") as f:
        data = yaml.safe_load(f)

    atom = data.get("atom", {})
    atom_vars = atom.get("vars", {})

    version = atom_vars.get("version")
    rss_config = atom_vars.get("rss_feed", {})
    rss_url = rss_config.get("url", "")
    rss_matcher = rss_config.get("matcher", "").strip()
    artifacts_filter = atom_vars.get("artifacts_filter", {})

    artifact_patterns = None
    exclude_patterns = None

    if artifacts_filter:
        if artifacts_filter.get("artifact_pattern"):
            artifact_patterns = [re.compile(artifacts_filter["artifact_pattern"], re.IGNORECASE)]
        if artifacts_filter.get("exclude_patterns"):
            exclude_patterns = [re.compile(p, re.IGNORECASE) for p in artifacts_filter["exclude_patterns"]]

    # Mode 1: RSS-based auto-enumeration
    if rss_url and rss_matcher:
        # Handle "latest" as a special marker meaning "use the latest version"
        target_version = None
        use_latest = False
        if version and str(version).lower() == "latest":
            use_latest = True
        elif version:
            target_version = str(version)

        result = enumerate_all_versions_and_artefacts(
            rss_url, rss_matcher,
            artifact_patterns=artifact_patterns,
            exclude_patterns=exclude_patterns,
            target_version=target_version if target_version else None,
        )

        versions = result.get("versions", [])
        artefacts = result.get("artefacts", [])

        if not versions:
            print("Warning: No versions found in RSS feed", file=sys.stderr)
            # Fall back to hardcoded version if provided
            if version:
                versions = [version]
                # Also fall back to hardcoded assets if provided
                assets = atom_vars.get("assets", [])
                if assets:
                    artefacts = build_artefacts_from_spec_assets(assets, str(version))
            else:
                print("Error: No versions in RSS feed and no hardcoded version provided",
                      file=sys.stderr)
                output = {"name": get_pkg_name(atom, atom_vars, data), "vars": {}, "versions": [], "artefacts": []}
                with open(versions_file, "w") as f:
                    yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)
                return

        # Use version: if "latest" or unspecified, use the latest from feed; otherwise use specified
        selected_version = versions[0] if (not version or str(version).lower() == "latest") else str(version)

        # Merge atom vars into output vars (excluding internal fields)
        vars_d = {}
        for k, v in atom_vars.items():
            if k not in ("assets", "rss_feed", "artifacts_filter"):
                vars_d[k] = v

        # Set src_uri for templates that need it
        src_uri_val = artefacts[0]["url"] if artefacts else ""

        pkg_name = get_pkg_name(atom, atom_vars, data)

        # Add version and versions to vars for mark-devkit compatibility
        vars_d["version"] = selected_version
        vars_d["versions"] = versions

        output = {
            "name": pkg_name,
            "vars": vars_d,
            "versions": versions,
            "artefacts": artefacts,
            "src_uri": src_uri_val,
            "selected_version": selected_version,
        }

        with open(versions_file, "w") as f:
            yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)

        print(f"RSS generator process: {pkg_name} — {len(versions)} version(s), "
              f"latest={versions[0]}, selected={selected_version}, "
              f"{len(artefacts)} artefact(s)", file=sys.stderr)
        return

    # Mode 2: Legacy hardcoded assets mode
    if not version:
        output = {"name": get_pkg_name(atom, atom_vars, data), "vars": {}, "versions": [], "artefacts": []}
        with open(versions_file, "w") as f:
            yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)
        print("RSS generator process mode: no version found", file=sys.stderr)
        return

    version = str(version)
    assets = atom_vars.get("assets", [])

    if not assets:
        print("Error: No assets found in input file", file=sys.stderr)
        sys.exit(1)

    artefacts = build_artefacts_from_spec_assets(assets, version)

    vars_d = {}
    for k, v in atom_vars.items():
        if k not in ("assets", "rss_feed"):
            vars_d[k] = v

    src_uri_val = artefacts[0]["url"] if artefacts else ""

    output = {
        "name": atom.get("name", atom.get("package", "")),
        "vars": vars_d,
        "versions": [version],
        "artefacts": artefacts,
        "src_uri": src_uri_val,
    }

    with open(versions_file, "w") as f:
        yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)

    pkg_name = atom.get("name", atom.get("package", "")) or \
        atom_vars.get("desc", "").split()[0] if atom_vars.get("desc") else "unknown"
    print(f"RSS generator process: {pkg_name} v{version} with {len(artefacts)} artefact(s)",
          file=sys.stderr)


async def do_set_version(*, input_file: str, versions_file: str) -> None:
    """Set artefacts for a specific version using RSS feed + assets override.

    This is the main entry point called by mark-devkit during autogen.
    Supports both automatic (RSS-based) and legacy (hardcoded assets) modes.
    """
    with open(input_file, "r") as f:
        data = yaml.safe_load(f)

    atom = data.get("atom", {})
    atom_vars = atom.get("vars", {})

    version = atom_vars.get("version")
    rss_config = atom_vars.get("rss_feed", {})
    rss_url = rss_config.get("url", "")
    rss_matcher = rss_config.get("matcher", "").strip()
    artifacts_filter = atom_vars.get("artifacts_filter", {})

    artifact_patterns = None
    exclude_patterns = None

    if artifacts_filter:
        if artifacts_filter.get("artifact_pattern"):
            artifact_patterns = [re.compile(artifacts_filter["artifact_pattern"], re.IGNORECASE)]
        if artifacts_filter.get("exclude_patterns"):
            exclude_patterns = [re.compile(p, re.IGNORECASE) for p in artifacts_filter["exclude_patterns"]]

    # Mode 1: RSS-based auto-enumeration
    if rss_url and rss_matcher:
        # Handle "latest" as a special marker meaning "use the latest version"
        target_version = None
        if version and str(version).lower() != "latest":
            target_version = str(version)

        result = enumerate_all_versions_and_artefacts(
            rss_url, rss_matcher,
            artifact_patterns=artifact_patterns,
            exclude_patterns=exclude_patterns,
            target_version=target_version if target_version else None,
        )

        versions = result.get("versions", [])
        artefacts = result.get("artefacts", [])

        if not versions:
            print("Warning: No versions found in RSS feed", file=sys.stderr)
            # Fall back to hardcoded assets if provided
            assets = atom_vars.get("assets", [])
            if assets:
                artefacts = build_artefacts_from_spec_assets(assets, str(version))
                versions = [str(version)]
            else:
                print(f"Error: No versions in RSS feed and no hardcoded assets for v{version}",
                      file=sys.stderr)
                output = {"name": get_pkg_name(atom, atom_vars, data), "vars": {}, "versions": [], "artefacts": []}
                with open(versions_file, "w") as f:
                    yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)
                return

        # Use version: if "latest" or unspecified, use the latest from feed; otherwise use specified
        selected_version = versions[0] if (not version or str(version).lower() == "latest") else str(version)

        # Merge atom vars into output vars (excluding internal fields)
        vars_d = {}
        for k, v in atom_vars.items():
            if k not in ("assets", "rss_feed", "artifacts_filter"):
                vars_d[k] = v

        # Add version and versions for mark-devkit compatibility
        vars_d["version"] = selected_version
        vars_d["versions"] = versions

        # Set src_uri for templates that need it
        src_uri_val = artefacts[0]["url"] if artefacts else ""

        output = {
            "name": get_pkg_name(atom, atom_vars, data),
            "vars": vars_d,
            "versions": versions,
            "artefacts": artefacts,
            "src_uri": src_uri_val,
            "selected_version": selected_version,
        }

        with open(versions_file, "w") as f:
            yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)

        pkg_name = get_pkg_name(atom, atom_vars, data)
        print(f"RSS generator: {pkg_name} v{selected_version} — "
              f"{len(versions)} version(s), {len(artefacts)} artefact(s)",
              file=sys.stderr)
        return

    # Mode 2: Legacy hardcoded assets mode
    if not version:
        print("Error: No version found in input file", file=sys.stderr)
        sys.exit(1)

    version = str(version)
    assets = atom_vars.get("assets", [])

    if not assets:
        print("Error: No assets found in input file", file=sys.stderr)
        sys.exit(1)

    artefacts = build_artefacts_from_spec_assets(assets, version)

    vars_d = {}
    for k, v in atom_vars.items():
        if k not in ("assets", "rss_feed"):
            vars_d[k] = v

    src_uri_val = artefacts[0]["url"] if artefacts else ""

    output = {
        "name": get_pkg_name(atom, atom_vars, data),
        "vars": vars_d,
        "versions": [],  # mark-devkit fills versions from spec
        "artefacts": artefacts,
        "src_uri": src_uri_val,
    }

    with open(versions_file, "w") as f:
        yaml.dump(output, f, default_flow_style=False, allow_unicode=True, width=1000)

    print(f"RSS generator: {get_pkg_name(atom, atom_vars, data)} v{version} with {len(artefacts)} artefact(s)",
          file=sys.stderr)


state_callbacks = {
    "process": do_process,
    "set-version": do_set_version,
}


async def entry_point(*args):
    state, input_file, versions_file = args
    if state in state_callbacks:
        await state_callbacks[state](input_file=input_file, versions_file=versions_file)
    else:
        print(f"Unsupported mode {state}!", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    asyncio_run = __import__("asyncio").run
    asyncio_run(entry_point(*sys.argv[1:]))
