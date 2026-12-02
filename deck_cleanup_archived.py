#!/usr/bin/env python3
"""
deck_cleanup_archived.py - bulk-delete archived cards in Nextcloud Deck.

Deck has no built-in retention or bulk-delete for archived cards, and an
archived card cannot be deleted directly. This script:

  1. Lists every board you can edit (or just the boards you name)
  2. Collects their archived cards, optionally only those untouched for N days
  3. Prints exactly what it found
  4. Asks for confirmation
  5. Unarchives each card (required by Deck) and then deletes it

Deleted cards land in the board's "Deleted items" list and are purged for
good by Deck's background job shortly afterwards.

Requirements:  pip install requests

Usage examples:
  # Dry run across all boards, archived cards not modified in 90 days
  python deck_cleanup_archived.py --url https://cloud.example.com \
      --user jeremy --older-than 90 --dry-run

  # Interactive run limited to two boards
  python deck_cleanup_archived.py --url https://cloud.example.com \
      --user jeremy --board 3 --board 7

  # Unattended (cron) run
  NEXTCLOUD_PASSWORD=app-password python deck_cleanup_archived.py \
      --url https://cloud.example.com --user jeremy --older-than 180 --yes

Use a Nextcloud *app password* (Settings > Security) rather than your login
password, especially if you schedule this.
"""

import argparse
import getpass
import os
import sys
import time
from datetime import datetime

import requests

API_VERSION = "v1.1"


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

class DeckClient:
    def __init__(self, base_url: str, user: str, password: str, timeout: int = 30):
        self.base = base_url.rstrip("/")
        self.api = f"{self.base}/index.php/apps/deck/api/{API_VERSION}"
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.headers.update({
            "OCS-APIRequest": "true",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.timeout = timeout

    def _req(self, method: str, path: str, **kwargs):
        url = f"{self.api}{path}"
        resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
        if resp.status_code == 401:
            sys.exit("Authentication failed (401). Check username / app password.")
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = resp.json().get("message", "")
            except Exception:
                detail = resp.text[:200]
            raise RuntimeError(f"{method} {path} -> {resp.status_code} {detail}")
        if resp.text.strip():
            return resp.json()
        return None

    # ---- read ------------------------------------------------------------- #
    def boards(self):
        return self._req("GET", "/boards")

    def archived_stacks(self, board_id: int):
        return self._req("GET", f"/boards/{board_id}/stacks/archived")

    # ---- write ------------------------------------------------------------ #
    def unarchive_card(self, board_id: int, stack_id: int, card_id: int):
        return self._req("PUT", f"/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/unarchive")

    def delete_card(self, board_id: int, stack_id: int, card_id: int):
        return self._req("DELETE", f"/boards/{board_id}/stacks/{stack_id}/cards/{card_id}")


# --------------------------------------------------------------------------- #
# Logic
# --------------------------------------------------------------------------- #

def fmt_ts(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return "?"


def collect_archived_cards(client: DeckClient, board_filter, older_than_days: int):
    """Return list of dicts: board, stack, card for every archived card matching the filter."""
    cutoff = time.time() - older_than_days * 86400 if older_than_days > 0 else None
    found = []
    skipped_boards = []

    for board in client.boards():
        bid = board["id"]
        if board.get("deletedAt", 0):
            continue
        if board_filter and bid not in board_filter:
            continue
        if not board.get("permissions", {}).get("PERMISSION_EDIT", False):
            skipped_boards.append((bid, board["title"], "no edit permission"))
            continue

        try:
            stacks = client.archived_stacks(bid)
        except RuntimeError as e:
            skipped_boards.append((bid, board["title"], str(e)))
            continue

        for stack in stacks or []:
            for card in stack.get("cards") or []:
                if not card.get("archived"):
                    continue
                if card.get("deletedAt", 0):
                    continue  # already in Deleted items
                if cutoff is not None and int(card.get("lastModified", 0)) > cutoff:
                    continue
                found.append({
                    "board_id": bid,
                    "board_title": board["title"],
                    "stack_id": stack["id"],
                    "stack_title": stack["title"],
                    "card_id": card["id"],
                    "card_title": card.get("title", ""),
                    "last_modified": card.get("lastModified", 0),
                })
    return found, skipped_boards


def print_plan(cards, skipped_boards, older_than_days: int):
    if skipped_boards:
        print("Boards skipped:")
        for bid, title, reason in skipped_boards:
            print(f"  [{bid}] {title}: {reason}")
        print()

    if not cards:
        print("No archived cards match the criteria. Nothing to do.")
        return

    crit = f"not modified in the last {older_than_days} days" if older_than_days > 0 else "any age"
    print(f"Archived cards to delete ({crit}): {len(cards)}\n")

    current_board = None
    for c in cards:
        if c["board_id"] != current_board:
            current_board = c["board_id"]
            n = sum(1 for x in cards if x["board_id"] == current_board)
            print(f"Board [{c['board_id']}] {c['board_title']}  ({n} cards)")
        title = c["card_title"]
        if len(title) > 60:
            title = title[:57] + "..."
        print(f"    #{c['card_id']:<6} {fmt_ts(c['last_modified'])}  "
              f"[{c['stack_title']}]  {title}")
    print()


def confirm(prompt: str) -> bool:
    try:
        answer = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer in ("y", "yes")


def execute(client: DeckClient, cards):
    ok = fail = 0
    for c in cards:
        label = f"#{c['card_id']} ({c['board_title']}) {c['card_title'][:40]}"
        try:
            client.unarchive_card(c["board_id"], c["stack_id"], c["card_id"])
            client.delete_card(c["board_id"], c["stack_id"], c["card_id"])
            print(f"  deleted   {label}")
            ok += 1
        except RuntimeError as e:
            print(f"  FAILED    {label}: {e}")
            fail += 1
    print(f"\nDone. {ok} deleted, {fail} failed.")
    if ok:
        print("Deleted cards are now in each board's 'Deleted items' and will be "
              "purged by Deck's background job.")
    return fail == 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main():
    p = argparse.ArgumentParser(description="Bulk-delete archived Nextcloud Deck cards.")
    p.add_argument("--url", required=True, help="Nextcloud base URL, e.g. https://cloud.example.com")
    p.add_argument("--user", required=True, help="Nextcloud username")
    p.add_argument("--password", help="App password (or set NEXTCLOUD_PASSWORD, or you will be prompted)")
    p.add_argument("--older-than", type=int, default=0, metavar="DAYS",
                   help="Only delete archived cards whose last modification is older than DAYS (default: all)")
    p.add_argument("--board", type=int, action="append", metavar="ID",
                   help="Limit to this board ID (repeatable). Default: all boards you can edit")
    p.add_argument("--list-boards", action="store_true", help="Print your boards and exit")
    p.add_argument("--dry-run", action="store_true", help="Show what would be deleted, change nothing")
    p.add_argument("--yes", action="store_true", help="Skip the confirmation prompt (for cron)")
    args = p.parse_args()

    password = args.password or os.environ.get("NEXTCLOUD_PASSWORD")
    if not password:
        password = getpass.getpass(f"Password for {args.user}: ")

    client = DeckClient(args.url, args.user, password)

    if args.list_boards:
        for b in client.boards():
            if b.get("deletedAt", 0):
                continue
            flags = []
            if b.get("archived"):
                flags.append("archived")
            if not b.get("permissions", {}).get("PERMISSION_EDIT"):
                flags.append("read-only")
            print(f"[{b['id']:>4}] {b['title']}" + (f"  ({', '.join(flags)})" if flags else ""))
        return

    print(f"Scanning {args.url} as {args.user} ...\n")
    cards, skipped = collect_archived_cards(client, set(args.board or []), args.older_than)
    print_plan(cards, skipped, args.older_than)

    if not cards:
        return
    if args.dry_run:
        print("Dry run - nothing changed.")
        return
    if not args.yes:
        if not confirm(f"Permanently delete these {len(cards)} archived cards? [y/N] "):
            print("Aborted.")
            return

    print()
    success = execute(client, cards)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
