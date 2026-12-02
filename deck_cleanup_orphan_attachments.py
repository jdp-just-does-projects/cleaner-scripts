#!/usr/bin/env python3
"""
deck_cleanup_orphan_attachments.py - delete files in your Nextcloud "Deck"
folder that are no longer attached to any Deck card.

Since Deck 1.3, files you upload to a card are stored as ordinary files in
your own Deck/ folder and shared to the card. Deck never reconciles that
folder against the cards, so files whose cards were deleted (or whose
attachment was removed) simply stay there. This script:

  1. Walks every board you can see (active + archived cards) and collects the
     Nextcloud file IDs of all "file" attachments
  2. Lists your Deck/ folder via WebDAV
  3. Reports files that no card references (and are older than --min-age-days)
  4. Asks for confirmation
  5. Deletes them via WebDAV, which moves them to your Nextcloud trash bin,
     so they can be restored for the trash retention period

Requirements:  pip install requests

Usage examples:
  python deck_cleanup_orphan_attachments.py --url https://cloud.example.com \
      --user jeremy --dry-run

  NEXTCLOUD_PASSWORD=app-password python deck_cleanup_orphan_attachments.py \
      --url https://cloud.example.com --user jeremy --min-age-days 7 --yes

IMPORTANT ordering note: cards you delete sit in "Deleted items" (and are not
visible to this script) until Deck's background job purges them. If you run
this right after deleting cards, their attachments will look orphaned. The
default --min-age-days 1 only protects files *created* recently, so either run
this a day or so after a card cleanup, or review the list carefully.

Also: only *your* Deck folder is scanned. Files other users uploaded live in
their own Deck folders. And a file you attached to a board you can no longer
access will look orphaned, since the script can't see that board.
"""

import argparse
import getpass
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlparse

import requests

API_VERSION = "v1.1"
NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}


# --------------------------------------------------------------------------- #
# Clients
# --------------------------------------------------------------------------- #

class NextcloudClient:
    def __init__(self, base_url: str, user: str, password: str, timeout: int = 60):
        self.base = base_url.rstrip("/")
        self.user = user
        self.deck_api = f"{self.base}/index.php/apps/deck/api/{API_VERSION}"
        self.dav_root = f"{self.base}/remote.php/dav/files/{quote(user)}"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.auth = (user, password)

    # ---- Deck REST ---------------------------------------------------------- #
    def _deck(self, method: str, path: str):
        resp = self.session.request(
            method, f"{self.deck_api}{path}", timeout=self.timeout,
            headers={"OCS-APIRequest": "true", "Content-Type": "application/json",
                     "Accept": "application/json"})
        if resp.status_code == 401:
            sys.exit("Authentication failed (401). Check username / app password.")
        if resp.status_code >= 400:
            detail = ""
            try:
                detail = resp.json().get("message", "")
            except Exception:
                detail = resp.text[:200]
            raise RuntimeError(f"{method} {path} -> {resp.status_code} {detail}")
        return resp.json() if resp.text.strip() else None

    def boards(self):
        return self._deck("GET", "/boards")

    def stacks(self, board_id: int):
        return self._deck("GET", f"/boards/{board_id}/stacks")

    def archived_stacks(self, board_id: int):
        return self._deck("GET", f"/boards/{board_id}/stacks/archived")

    def attachments(self, board_id: int, stack_id: int, card_id: int):
        return self._deck("GET", f"/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/attachments")

    # ---- WebDAV ------------------------------------------------------------- #
    def propfind(self, folder: str):
        """Return list of file dicts under folder (recursive)."""
        body = (
            '<?xml version="1.0"?>'
            '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            '<d:prop><oc:fileid/><d:getcontentlength/><d:getlastmodified/>'
            '<d:resourcetype/></d:prop></d:propfind>'
        )
        url = f"{self.dav_root}/{quote(folder.strip('/'))}/"
        resp = self.session.request("PROPFIND", url, data=body, timeout=self.timeout,
                                    headers={"Depth": "infinity",
                                             "Content-Type": "application/xml"})
        if resp.status_code == 401:
            sys.exit("Authentication failed (401). Check username / app password.")
        if resp.status_code == 404:
            sys.exit(f"Folder '{folder}' not found in {self.user}'s files.")
        if resp.status_code == 403 or resp.status_code == 400:
            # Server may forbid Depth: infinity; fall back to manual recursion
            return self._propfind_recursive(folder.strip("/"), body)
        resp.raise_for_status()
        return self._parse_multistatus(resp.text)

    def _propfind_recursive(self, folder: str, body: str):
        results = []
        resp = self.session.request("PROPFIND", f"{self.dav_root}/{quote(folder)}/", data=body,
                                    timeout=self.timeout,
                                    headers={"Depth": "1", "Content-Type": "application/xml"})
        resp.raise_for_status()
        for entry in self._parse_multistatus(resp.text):
            if entry["is_dir"]:
                if entry["path"].strip("/") != folder:
                    results.extend(self._propfind_recursive(entry["path"].strip("/"), body))
            else:
                results.append(entry)
        return results

    def _parse_multistatus(self, xml_text: str):
        root = ET.fromstring(xml_text)
        prefix = urlparse(self.dav_root).path  # /remote.php/dav/files/<user>
        entries = []
        for resp in root.findall("d:response", NS):
            href = unquote(resp.find("d:href", NS).text)
            rel = href[len(prefix):] if href.startswith(prefix) else href
            prop = resp.find("d:propstat/d:prop", NS)
            if prop is None:
                continue
            is_dir = prop.find("d:resourcetype/d:collection", NS) is not None
            fid = prop.findtext("oc:fileid", default=None, namespaces=NS)
            size = prop.findtext("d:getcontentlength", default="0", namespaces=NS)
            lm = prop.findtext("d:getlastmodified", default=None, namespaces=NS)
            try:
                mtime = parsedate_to_datetime(lm).timestamp() if lm else 0
            except Exception:
                mtime = 0
            entries.append({
                "path": rel,
                "is_dir": is_dir,
                "fileid": int(fid) if fid and fid.isdigit() else None,
                "size": int(size or 0),
                "mtime": mtime,
            })
        return [e for e in entries if not e["is_dir"]]

    def dav_delete(self, rel_path: str):
        url = f"{self.dav_root}/{quote(rel_path.strip('/'))}"
        resp = self.session.request("DELETE", url, timeout=self.timeout)
        if resp.status_code not in (200, 204):
            raise RuntimeError(f"DELETE {rel_path} -> {resp.status_code} {resp.text[:120]}")


# --------------------------------------------------------------------------- #
# Logic
# --------------------------------------------------------------------------- #

def attachment_file_id(att):
    """Extract the Nextcloud file id from a Deck 'file' attachment."""
    ext = att.get("extendedData") or {}
    for cand in (ext.get("fileid"), att.get("data")):
        try:
            return int(cand)
        except (TypeError, ValueError):
            continue
    return None


def attachment_name(att):
    ext = att.get("extendedData") or {}
    info = ext.get("info") or {}
    return info.get("basename") or os.path.basename(ext.get("path") or "") or None


def collect_referenced(client: NextcloudClient, verbose: bool):
    """Return (set of referenced file ids, set of referenced basenames, stats)."""
    ids, names = set(), set()
    stats = {"boards": 0, "cards": 0, "attachments": 0, "errors": 0}

    for board in client.boards():
        if board.get("deletedAt", 0):
            continue
        bid = board["id"]
        stats["boards"] += 1
        if verbose:
            print(f"  board [{bid}] {board['title']}")
        stack_sets = []
        for getter in (client.stacks, client.archived_stacks):
            try:
                stack_sets.append(getter(bid) or [])
            except RuntimeError as e:
                stats["errors"] += 1
                print(f"    warning: {e}")
        for stacks in stack_sets:
            for stack in stacks:
                for card in stack.get("cards") or []:
                    stats["cards"] += 1
                    # Skip the per-card request when Deck already tells us there is nothing
                    if card.get("attachmentCount") == 0 and not card.get("attachments"):
                        continue
                    try:
                        atts = client.attachments(bid, stack["id"], card["id"]) or []
                    except RuntimeError as e:
                        stats["errors"] += 1
                        print(f"    warning: card #{card['id']}: {e}")
                        continue
                    for att in atts:
                        if att.get("type") != "file":
                            continue  # legacy deck_file lives in appdata, not in Deck/
                        stats["attachments"] += 1
                        fid = attachment_file_id(att)
                        if fid is not None:
                            ids.add(fid)
                        name = attachment_name(att)
                        if name:
                            names.add(name)
    return ids, names, stats


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def confirm(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def main():
    p = argparse.ArgumentParser(description="Delete Deck attachment files no longer linked to any card.")
    p.add_argument("--url", required=True, help="Nextcloud base URL, e.g. https://cloud.example.com")
    p.add_argument("--user", required=True, help="Nextcloud username")
    p.add_argument("--password", help="App password (or set NEXTCLOUD_PASSWORD, or you will be prompted)")
    p.add_argument("--folder", default="Deck", help="Attachment folder in your Files (default: Deck)")
    p.add_argument("--min-age-days", type=float, default=1,
                   help="Never touch files modified within the last N days (default: 1)")
    p.add_argument("--match-names", action="store_true",
                   help="Also treat a file as referenced if its filename matches any attachment name "
                        "(more conservative; useful if file ids look wrong)")
    p.add_argument("--verbose", action="store_true", help="Print boards as they are scanned")
    p.add_argument("--dry-run", action="store_true", help="Show what would be deleted, change nothing")
    p.add_argument("--yes", action="store_true", help="Skip the confirmation prompt (for cron)")
    args = p.parse_args()

    password = args.password or os.environ.get("NEXTCLOUD_PASSWORD")
    if not password:
        password = getpass.getpass(f"Password for {args.user}: ")
    client = NextcloudClient(args.url, args.user, password)

    print(f"Scanning Deck boards on {args.url} as {args.user} ...")
    ref_ids, ref_names, stats = collect_referenced(client, args.verbose)
    print(f"  {stats['boards']} boards, {stats['cards']} cards, "
          f"{stats['attachments']} file attachments referenced"
          + (f", {stats['errors']} errors (see above)" if stats['errors'] else ""))
    if stats["errors"] and not args.yes:
        print("  Some boards/cards could not be read, so the reference list may be incomplete.")

    print(f"\nListing files in '{args.folder}/' ...")
    files = client.propfind(args.folder)
    print(f"  {len(files)} files, {human(sum(f['size'] for f in files))} total")

    cutoff = time.time() - args.min_age_days * 86400
    orphans, too_new = [], 0
    for f in files:
        referenced = f["fileid"] in ref_ids
        if not referenced and args.match_names:
            referenced = os.path.basename(f["path"]) in ref_names
        if referenced:
            continue
        if f["mtime"] > cutoff:
            too_new += 1
            continue
        orphans.append(f)

    print()
    if too_new:
        print(f"Skipped {too_new} unreferenced file(s) modified within the last "
              f"{args.min_age_days:g} day(s).")
    if not orphans:
        print("No orphaned attachment files found. Nothing to do.")
        return

    orphans.sort(key=lambda f: f["path"])
    total = sum(f["size"] for f in orphans)
    print(f"Orphaned files to delete: {len(orphans)} ({human(total)})\n")
    for f in orphans:
        date = datetime.fromtimestamp(f["mtime"]).strftime("%Y-%m-%d") if f["mtime"] else "?"
        print(f"    {date}  {human(f['size']):>9}  id={f['fileid']}  {f['path']}")
    print()

    if args.dry_run:
        print("Dry run - nothing changed.")
        return
    if not args.yes:
        print("Files will be moved to your Nextcloud trash bin (restorable until it is emptied).")
        if not confirm(f"Delete these {len(orphans)} files? [y/N] "):
            print("Aborted.")
            return

    ok = fail = 0
    for f in orphans:
        try:
            client.dav_delete(f["path"])
            print(f"  deleted  {f['path']}")
            ok += 1
        except RuntimeError as e:
            print(f"  FAILED   {f['path']}: {e}")
            fail += 1
    print(f"\nDone. {ok} deleted ({human(sum(f['size'] for f in orphans))} freed, pending trash bin), {fail} failed.")
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()
