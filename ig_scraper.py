#!/usr/bin/env python3
"""
Instagram Non-Reciprocal Follows Detector

Logs in as an alt account via Playwright, fetches the followers and following
lists for a target public account using Instagram's GraphQL API, and computes
who doesn't follow back.

Usage:
    python ig_scraper.py                          # Headed browser (default)
    python ig_scraper.py --headless               # Headless for cron
    python ig_scraper.py --login-only             # Just establish session
    python ig_scraper.py --target other.user      # Override target
"""

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

from notifier import format_message, send_telegram
from sheets_writer import append_non_reciprocal

# --- Constants ---
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
HISTORY_DIR = DATA_DIR / "history"
SESSION_DIR = BASE_DIR / "session"
ENV_FILE = BASE_DIR / ".env"
load_dotenv(ENV_FILE)

DEFAULT_TARGET = os.getenv("IG_TARGET", "shashank.khanna")
INSTAGRAM_URL = "https://www.instagram.com"

HISTORY_KEEP = 30  # keep the most recent N snapshots per list type

# GraphQL query hashes for followers/following pagination
GRAPHQL_FOLLOWING_HASH = "d04b0a864b4b54837c0d870b0e77e076"
GRAPHQL_FOLLOWERS_HASH = "c76146de99bb02f6415203be841dd25a"
GRAPHQL_BATCH_SIZE = 50
IG_APP_ID = "936619743392459"


def load_credentials():
    """Load alt account credentials from .env file."""
    load_dotenv(ENV_FILE)
    username = os.getenv("IG_ALT_USERNAME", "")
    password = os.getenv("IG_ALT_PASSWORD", "")
    if not username or not password:
        print("ERROR: Set IG_ALT_USERNAME and IG_ALT_PASSWORD in .env")
        sys.exit(1)
    return username, password


def is_logged_in(page):
    """Check if the browser session is already logged into Instagram."""
    page.goto(INSTAGRAM_URL, wait_until="domcontentloaded", timeout=15000)
    time.sleep(2)
    if "/accounts/login" in page.url:
        return False
    try:
        page.wait_for_selector('svg[aria-label="Home"]', timeout=5000)
        return True
    except PlaywrightTimeout:
        return False


def login(page, username, password):
    """Log into Instagram with the alt account."""
    print(f"Logging in as @{username}...")
    page.goto(f"{INSTAGRAM_URL}/accounts/login/", wait_until="domcontentloaded")
    time.sleep(2)

    # Dismiss cookie banner if present
    try:
        cookie_btn = page.query_selector('button:has-text("Allow")')
        if not cookie_btn:
            cookie_btn = page.query_selector('button:has-text("Accept")')
        if cookie_btn:
            cookie_btn.click()
            time.sleep(1)
    except Exception:
        pass

    # Fill credentials — IG serves two variants of the login form
    username_selectors = ('input[name="username"]', 'input[name="email"]')
    password_selectors = ('input[name="password"]', 'input[name="pass"]')

    username_locator = None
    for sel in username_selectors:
        try:
            page.wait_for_selector(sel, timeout=5000)
            username_locator = sel
            break
        except PlaywrightTimeout:
            continue
    if not username_locator:
        print("ERROR: Could not find IG login username field with any known selector.")
        sys.exit(1)

    password_locator = None
    for sel in password_selectors:
        try:
            if page.query_selector(sel):
                password_locator = sel
                break
        except Exception:
            continue
    if not password_locator:
        print("ERROR: Could not find IG login password field with any known selector.")
        sys.exit(1)

    page.fill(username_locator, username)
    page.fill(password_locator, password)
    page.press(password_locator, "Enter")

    print("Waiting for login to complete (handle 2FA manually if prompted)...")
    try:
        page.wait_for_url(
            lambda url: "/accounts/login" not in url,
            timeout=120000,
        )
    except PlaywrightTimeout:
        print("ERROR: Login timed out. Run with --login-only in headed mode for 2FA.")
        sys.exit(1)

    # Dismiss "Save Your Login Info?" and "Turn on Notifications?" prompts
    time.sleep(2)
    for _ in range(2):
        try:
            not_now = page.query_selector('button:has-text("Not Now")')
            if not_now:
                not_now.click()
                time.sleep(1)
        except Exception:
            pass

    print("Login successful.")


def get_user_id(page, username):
    """Get the numeric user ID for a username via the web profile API."""
    page.goto(f"{INSTAGRAM_URL}/{username}/", wait_until="domcontentloaded")
    time.sleep(3)

    # Method 1: web_profile_info API
    user_id = page.evaluate("""async (username) => {
        try {
            const r = await fetch(`/api/v1/users/web_profile_info/?username=${username}`, {
                headers: { 'X-IG-App-ID': '936619743392459' }
            });
            const d = await r.json();
            return d.data.user.id;
        } catch(e) { return null; }
    }""", username)
    if user_id:
        return str(user_id)

    # Method 2: Regex from page source
    user_id = page.evaluate(r"""() => {
        const html = document.documentElement.innerHTML;
        const patterns = [
            /"profilePage_(\d+)"/,
            /"user_id":"(\d+)"/,
        ];
        for (const pat of patterns) {
            const m = html.match(pat);
            if (m) return m[1];
        }
        return null;
    }""")
    if user_id:
        return str(user_id)

    return None


def _fetch_graphql_page(page, query_hash, user_id, batch_size, after):
    """Fetch one page of results from the GraphQL API."""
    variables = json.dumps({
        "id": user_id,
        "include_reel": False,
        "fetch_mutual": False,
        "first": batch_size,
        "after": after,
    })

    return page.evaluate("""async (params) => {
        const url = `/graphql/query/?query_hash=${params.query_hash}&variables=${encodeURIComponent(params.variables)}`;
        try {
            const r = await fetch(url, {
                headers: {
                    'X-IG-App-ID': '936619743392459',
                    'X-Requested-With': 'XMLHttpRequest',
                }
            });
            if (!r.ok) return { error: `HTTP ${r.status}`, status: r.status };
            return await r.json();
        } catch(e) {
            return { error: e.toString() };
        }
    }""", {"query_hash": query_hash, "variables": variables})


def _fetch_v1_page(page, user_id, endpoint, max_id):
    """Fetch one page of results from the v1 friendships API (fallback)."""
    url = f"/api/v1/friendships/{user_id}/{endpoint}/?count=100"
    if max_id:
        url += f"&max_id={max_id}"

    return page.evaluate("""async (url) => {
        try {
            const r = await fetch(url, {
                headers: {
                    'X-IG-App-ID': '936619743392459',
                    'X-Requested-With': 'XMLHttpRequest',
                }
            });
            if (!r.ok) return { error: `HTTP ${r.status}`, status: r.status };
            return await r.json();
        } catch(e) {
            return { error: e.toString() };
        }
    }""", url)


def fetch_list_graphql(page, user_id, list_type):
    """
    Fetch all followers or following using IG's GraphQL API with pagination.
    list_type: 'followers' or 'following'
    Returns a set of lowercase usernames.
    """
    if list_type == "followers":
        query_hash = GRAPHQL_FOLLOWERS_HASH
        edge_name = "edge_followed_by"
    else:
        query_hash = GRAPHQL_FOLLOWING_HASH
        edge_name = "edge_follow"

    usernames = set()
    has_next = True
    after = ""
    page_num = 0

    while has_next:
        result = _fetch_graphql_page(page, query_hash, user_id, GRAPHQL_BATCH_SIZE, after)

        if not result or "error" in result:
            status = result.get("status", 0) if result else 0
            error = result.get("error", "unknown") if result else "null response"
            print(f"  GraphQL error: {error}")
            if status == 429:
                print("  Rate limited, waiting 60s...")
                time.sleep(60)
                continue
            # Fall back to v1 API
            print("  Falling back to v1 friendships API...")
            return _fetch_list_v1(page, user_id, list_type, usernames)

        try:
            data = result["data"]["user"][edge_name]
            edges = data.get("edges", [])
            page_info = data.get("page_info", {})
            total = data.get("count", 0)
        except (KeyError, TypeError):
            print(f"  Unexpected response, falling back to v1 API...")
            return _fetch_list_v1(page, user_id, list_type, usernames)

        for edge in edges:
            username = edge.get("node", {}).get("username", "").lower()
            if username:
                usernames.add(username)

        has_next = page_info.get("has_next_page", False)
        after = page_info.get("end_cursor", "")
        page_num += 1

        pct = (len(usernames) / total * 100) if total > 0 else 0
        print(f"  [{list_type}] {len(usernames)} / ~{total} ({pct:.0f}%) [page {page_num}]")

        time.sleep(random.uniform(0.5, 1.5))

    return usernames


def _fetch_list_v1(page, user_id, list_type, existing=None):
    """Fallback: use v1 friendships API to fetch followers/following."""
    usernames = existing or set()
    endpoint = "followers" if list_type == "followers" else "following"
    max_id = ""
    page_num = 0

    while True:
        result = _fetch_v1_page(page, user_id, endpoint, max_id)

        if not result or "error" in result:
            status = result.get("status", 0) if result else 0
            error = result.get("error", "unknown") if result else "null response"
            print(f"  v1 API error: {error}")
            if status == 429:
                print("  Rate limited, waiting 60s...")
                time.sleep(60)
                continue
            break

        users = result.get("users", [])
        for user in users:
            username = user.get("username", "").lower()
            if username:
                usernames.add(username)

        page_num += 1
        print(f"  [{list_type} v1] {len(usernames)} collected [page {page_num}]")

        if not result.get("big_list", False) or not result.get("next_max_id"):
            break

        max_id = str(result["next_max_id"])
        time.sleep(random.uniform(1.0, 2.0))

    return usernames


def _latest_snapshot(prefix):
    """Return (usernames set, scraped_at) from the current data/<prefix>.json file."""
    path = DATA_DIR / f"{prefix}.json"
    if not path.exists():
        return set(), None
    try:
        with open(path) as f:
            data = json.load(f)
        names = data.get("usernames", data.get("non_reciprocal", []))
        ts = data.get("scraped_at") or data.get("computed_at")
        return set(names), ts
    except (json.JSONDecodeError, OSError):
        return set(), None


def _archive_current_snapshots(current_timestamp):
    """Move current data files into history/ before overwriting."""
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    for name, prefix in (
        ("followers.json", "followers"),
        ("following.json", "following"),
        ("non_reciprocal.json", "non_reciprocal"),
    ):
        current = DATA_DIR / name
        if not current.exists():
            continue
        try:
            with open(current) as f:
                data = json.load(f)
            ts = data.get("scraped_at") or data.get("computed_at") or current_timestamp
        except (json.JSONDecodeError, OSError):
            ts = current_timestamp
        safe_ts = ts.replace(":", "-").replace("+00:00", "Z")
        archive_path = HISTORY_DIR / f"{prefix}_{safe_ts}.json"
        if archive_path.exists():
            continue
        current.rename(archive_path)

    # Prune old snapshots
    for prefix in ("followers", "following", "non_reciprocal"):
        snaps = sorted(HISTORY_DIR.glob(f"{prefix}_*.json"))
        for old in snaps[:-HISTORY_KEEP]:
            old.unlink(missing_ok=True)


def compute_diffs(following, followers):
    """
    Compute non-reciprocal set and diff against previous snapshot.

    Returns dict with:
      non_reciprocal      — following - followers (current)
      new_non_reciprocal  — in current non-rec but not in previous
      removed_non_reciprocal — in previous non-rec but not in current
      prev_nr_ts          — timestamp of previous non_reciprocal snapshot
    """
    non_reciprocal = following - followers

    prev_nr, prev_nr_ts = _latest_snapshot("non_reciprocal")

    new_nr = non_reciprocal - prev_nr if prev_nr else set()
    removed_nr = prev_nr - non_reciprocal if prev_nr else set()

    return {
        "non_reciprocal": non_reciprocal,
        "new_non_reciprocal": new_nr,
        "removed_non_reciprocal": removed_nr,
        "prev_nr_ts": prev_nr_ts,
        "has_baseline": bool(prev_nr),
    }


def save_results(target, scraped_by, following, followers, diffs, now):
    """Save all result JSON files."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    following_data = {
        "target": target,
        "scraped_by": scraped_by,
        "scraped_at": now,
        "count": len(following),
        "usernames": sorted(following),
    }

    followers_data = {
        "target": target,
        "scraped_by": scraped_by,
        "scraped_at": now,
        "count": len(followers),
        "usernames": sorted(followers),
    }

    nr_data = {
        "target": target,
        "computed_at": now,
        "following_count": len(following),
        "followers_count": len(followers),
        "non_reciprocal_count": len(diffs["non_reciprocal"]),
        "non_reciprocal": sorted(diffs["non_reciprocal"]),
        "previous_run": diffs["prev_nr_ts"],
        "new_non_reciprocal": sorted(diffs["new_non_reciprocal"]),
        "removed_non_reciprocal": sorted(diffs["removed_non_reciprocal"]),
    }

    for filename, data in [
        ("following.json", following_data),
        ("followers.json", followers_data),
        ("non_reciprocal.json", nr_data),
    ]:
        path = DATA_DIR / filename
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        print(f"Saved {path}")


def _maybe_notify(target, diffs, following, followers):
    """Send Telegram alert if there are non-reciprocal changes."""
    if not diffs["has_baseline"]:
        print("No baseline snapshot found; skipping notification (first run).")
        return

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id or bot_token.startswith("<") or chat_id.startswith("<"):
        print("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not configured; skipping notification.")
        return

    message = format_message(
        target=target,
        date_str=datetime.now().strftime("%Y-%m-%d"),
        following_count=len(following),
        followers_count=len(followers),
        new_non_reciprocal=diffs["new_non_reciprocal"],
        removed_non_reciprocal=diffs["removed_non_reciprocal"],
        total_non_reciprocal=len(diffs["non_reciprocal"]),
    )
    if message is None:
        print("No changes worth announcing; skipping Telegram send.")
        return

    try:
        send_telegram(message, bot_token, chat_id)
        print("Telegram alert sent.")
    except Exception as exc:
        print(f"ERROR: Telegram send failed: {exc}")


def main():
    parser = argparse.ArgumentParser(description="Instagram non-reciprocal follows detector")
    parser.add_argument("--headless", action="store_true", help="Run in headless mode")
    parser.add_argument("--login-only", action="store_true", help="Just establish session, then exit")
    parser.add_argument("--target", default=DEFAULT_TARGET, help="Target Instagram username")
    args = parser.parse_args()

    alt_username, alt_password = load_credentials()

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=args.headless,
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/123.0.0.0 Safari/537.36"
            ),
        )

        page = context.pages[0] if context.pages else context.new_page()

        if not is_logged_in(page):
            login(page, alt_username, alt_password)
        else:
            print(f"Already logged in as @{alt_username}.")

        if args.login_only:
            print("Login-only mode: session established. Exiting.")
            context.close()
            return

        # Get target user ID
        print(f"Getting user ID for @{args.target}...")
        user_id = get_user_id(page, args.target)
        if not user_id:
            print("ERROR: Could not determine user ID. Check session and target.")
            context.close()
            sys.exit(1)
        print(f"User ID: {user_id}")

        # Fetch following via API
        print(f"\nFetching following list...")
        following = fetch_list_graphql(page, user_id, "following")
        print(f"Following total: {len(following)}")

        time.sleep(random.uniform(3, 5))

        # Fetch followers via API
        print(f"\nFetching followers list...")
        followers = fetch_list_graphql(page, user_id, "followers")
        print(f"Followers total: {len(followers)}")

        context.close()

    # Compute diffs against previous non-reciprocal snapshot
    diffs = compute_diffs(following, followers)

    # Archive previous snapshots
    now = datetime.now(timezone.utc).astimezone().isoformat()
    _archive_current_snapshots(current_timestamp=now)

    # Save new snapshots
    save_results(args.target, alt_username, following, followers, diffs, now)

    # Summary
    print(f"\n{'='*50}")
    print(f"Target: @{args.target}")
    print(f"Following: {len(following)}")
    print(f"Followers: {len(followers)}")
    print(f"Non-reciprocal: {len(diffs['non_reciprocal'])}")
    if diffs["has_baseline"]:
        if diffs["new_non_reciprocal"]:
            print(f"NEW non-reciprocal ({len(diffs['new_non_reciprocal'])}): {', '.join(sorted(diffs['new_non_reciprocal']))}")
        if diffs["removed_non_reciprocal"]:
            print(f"RESOLVED non-reciprocal ({len(diffs['removed_non_reciprocal'])}): {', '.join(sorted(diffs['removed_non_reciprocal']))}")
        if not diffs["new_non_reciprocal"] and not diffs["removed_non_reciprocal"]:
            print("No changes since last run.")
    else:
        print("First run: baseline established.")
    print(f"{'='*50}")

    # Notify
    _maybe_notify(args.target, diffs, following, followers)

    # Append non-reciprocal to Google Sheets
    try:
        appended = append_non_reciprocal(diffs["non_reciprocal"])
        if appended:
            print(f"Appended {appended} new non-reciprocal entries to Google Sheets.")
        else:
            print("No new non-reciprocal entries to append to Google Sheets.")
    except Exception as exc:
        print(f"ERROR: Google Sheets append failed: {exc}")


if __name__ == "__main__":
    main()
