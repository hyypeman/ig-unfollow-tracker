#!/usr/bin/env python3
"""
Seed data/history/ snapshots from an Instagram "Download Your Data" export.

Usage:
    python seed_from_export.py <export_dir> <iso_date>
    python seed_from_export.py ~/Downloads/instagram-shashank.khanna-2025-12-27-xxxx 2025-12-27
"""

import json
import re
import sys
from datetime import datetime, time as dtime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).parent
HISTORY_DIR = BASE_DIR / "data" / "history"
CONNECTIONS_SUBPATH = Path("connections") / "followers_and_following"

HREF_PATTERN = re.compile(r'href="https://www\.instagram\.com/(?:_u/)?([A-Za-z0-9._]+)"')


def parse_usernames(html_path: Path) -> list[str]:
    if not html_path.exists():
        return []
    text = html_path.read_text(encoding="utf-8", errors="ignore")
    seen = []
    seen_set = set()
    for match in HREF_PATTERN.finditer(text):
        username = match.group(1).lower()
        if username not in seen_set:
            seen_set.add(username)
            seen.append(username)
    return seen


def iso_tag(date_str: str) -> str:
    d = datetime.fromisoformat(date_str).replace(tzinfo=timezone.utc)
    return d.isoformat().replace(":", "-").replace("+00-00", "Z")


def write_snapshot(path: Path, target: str, scraped_at: str, usernames: list[str], scraped_by: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "target": target,
        "scraped_by": scraped_by,
        "scraped_at": scraped_at,
        "count": len(usernames),
        "usernames": sorted(usernames),
    }
    with open(path, "w") as f:
        json.dump(payload, f, indent=2)


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 1

    export_dir = Path(sys.argv[1]).expanduser()
    date_str = sys.argv[2]

    if not export_dir.exists():
        print(f"ERROR: export dir not found: {export_dir}")
        return 1

    target_match = re.search(r"instagram-([^-]+(?:\.[^-]+)?)-\d{4}-\d{2}-\d{2}", export_dir.name)
    target = target_match.group(1) if target_match else "shashank.khanna"

    connections = export_dir / CONNECTIONS_SUBPATH
    followers_html = connections / "followers_1.html"
    following_html = connections / "following.html"

    followers = parse_usernames(followers_html)
    following = parse_usernames(following_html)

    if not followers and not following:
        print(f"ERROR: no usernames parsed from {connections}")
        return 1

    scraped_at = datetime.combine(
        datetime.fromisoformat(date_str).date(), dtime(0, 0), tzinfo=timezone.utc
    ).isoformat()

    tag = iso_tag(date_str)
    write_snapshot(
        HISTORY_DIR / f"followers_{tag}.json",
        target, scraped_at, followers, scraped_by="ig_export",
    )
    write_snapshot(
        HISTORY_DIR / f"following_{tag}.json",
        target, scraped_at, following, scraped_by="ig_export",
    )

    print(f"Target: @{target}  ({date_str})")
    print(f"  followers: {len(followers)}  -> data/history/followers_{tag}.json")
    print(f"  following: {len(following)}  -> data/history/following_{tag}.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
