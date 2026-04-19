"""
Telegram delivery + message formatting for the IG unfollow tracker.
"""

from __future__ import annotations

from typing import Iterable

import requests

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_LIST_ITEMS = 25  # cap per section so messages don't blow past Telegram's 4096-char limit

# MarkdownV2 reserved characters that must be escaped everywhere except in formatting markers.
_MDV2_ESCAPE = str.maketrans({c: f"\\{c}" for c in r"_*[]()~`>#+-=|{}.!"})


def _md(text: str) -> str:
    return str(text).translate(_MDV2_ESCAPE)


def _bullet_list(usernames: Iterable[str]) -> str:
    usernames = list(usernames)
    shown = usernames[:MAX_LIST_ITEMS]
    lines = [f"  \u00b7 @{_md(u)}" for u in shown]
    if len(usernames) > MAX_LIST_ITEMS:
        lines.append(f"  \u00b7 \\+{len(usernames) - MAX_LIST_ITEMS} more")
    return "\n".join(lines)


def format_message(
    target: str,
    date_str: str,
    following_count: int,
    followers_count: int,
    new_non_reciprocal: Iterable[str],
    removed_non_reciprocal: Iterable[str],
    total_non_reciprocal: int,
) -> str | None:
    """
    Build a MarkdownV2 message for non-reciprocal follow changes.
    Returns None if there is nothing worth sending (no changes).
    """
    new_nr = sorted(set(new_non_reciprocal))
    removed_nr = sorted(set(removed_non_reciprocal))

    if not (new_nr or removed_nr):
        return None

    header = (
        f"*IG @{_md(target)} \u2014 {_md(date_str)}*\n"
        f"Following: {_md(following_count)}   Followers: {_md(followers_count)}   "
        f"Non\\-reciprocal: {_md(total_non_reciprocal)}"
    )

    sections = [header]
    if new_nr:
        sections.append(
            f"\n\u2796 *New non\\-reciprocal* \\({len(new_nr)}\\)\n"
            f"You follow them, they don't follow back:\n{_bullet_list(new_nr)}"
        )
    if removed_nr:
        sections.append(
            f"\n\u2705 *Resolved* \\({len(removed_nr)}\\)\n"
            f"No longer non\\-reciprocal:\n{_bullet_list(removed_nr)}"
        )

    return "\n".join(sections)


def send_telegram(message: str, bot_token: str, chat_id: str) -> None:
    """POST a MarkdownV2 message to Telegram. Raises on HTTP errors."""
    url = TELEGRAM_API.format(token=bot_token)
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": message,
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API returned not-ok: {body}")
