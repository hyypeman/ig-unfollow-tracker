"""
Google Sheets integration for the IG unfollow tracker.

Appends non-reciprocal report entries to the "Unfollowed" tab
of the Friends spreadsheet using a service account.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Iterable

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

import gspread
from google.oauth2.service_account import Credentials

BASE_DIR = Path(__file__).parent
SERVICE_ACCOUNT_FILE = BASE_DIR / "service_account.json"
SPREADSHEET_KEY = os.getenv("GOOGLE_SHEETS_KEY", "")
WORKSHEET_NAME = "Unfollowed"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def _get_worksheet():
    """Authenticate and return the Unfollowed worksheet."""
    creds = Credentials.from_service_account_file(str(SERVICE_ACCOUNT_FILE), scopes=SCOPES)
    gc = gspread.authorize(creds)
    spreadsheet = gc.open_by_key(SPREADSHEET_KEY)
    return spreadsheet.worksheet(WORKSHEET_NAME)


def append_non_reciprocal(usernames) -> int:
    """
    Append non-reciprocal usernames to the Unfollowed tab.

    Each row: [username, profile_url, unfollowed_at]
    Only appends usernames not already present in the sheet.

    Returns the number of new rows appended.
    """
    usernames = sorted(set(usernames))
    if not usernames:
        return 0

    ws = _get_worksheet()

    # Get existing usernames to avoid duplicates
    existing = set()
    try:
        col_values = ws.col_values(1)  # column A = usernames
        existing = {v.lower().strip() for v in col_values if v.strip()}
    except Exception:
        pass

    now = datetime.now().strftime("%b %d, %Y %-I:%M %p")

    new_rows = []
    for username in usernames:
        if username.lower().strip() in existing:
            continue
        new_rows.append([
            username,
            f"https://www.instagram.com/{username}",
            now,
        ])

    if not new_rows:
        return 0

    ws.append_rows(new_rows, value_input_option="USER_ENTERED")
    return len(new_rows)
