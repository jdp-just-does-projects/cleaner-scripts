# Nextcloud Deck cleanup scripts

These two Python commands clean up archived cards and leftover attachment files in Nextcloud Deck. You can run either command independently. Both print the items they select and ask for confirmation before deleting them.

## Setup

You need Python 3 with `venv` and `pip`, a Nextcloud account with access to Deck, and an app password from your Nextcloud personal security settings. From the repository directory, run the following in a POSIX shell.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

# Replace these with your Nextcloud base URL and username.
NC_URL='https://cloud.example.com'
NC_USER='your-username'
```

Both scripts prompt for the app password. For unattended use, supply it through the `NEXTCLOUD_PASSWORD` environment variable. The examples below use the shell variables set above.

## Delete archived cards

List your boards to find their numeric IDs. Read-only boards are marked in the output.

```sh
python deck_cleanup_archived.py --url "$NC_URL" --user "$NC_USER" --list-boards
```

Preview archived cards on board 3 whose last modification was at least 90 days ago. Replace `3` with your board ID.

```sh
python deck_cleanup_archived.py --url "$NC_URL" --user "$NC_USER" \
  --board 3 --older-than 90 --dry-run
```

Repeat `--board` to include additional boards. Omitting it selects every board you can edit. Omitting `--older-than` includes archived cards of any age.

To apply the cleanup, rerun the command without `--dry-run`, review the list, and enter `yes` at the prompt. The script unarchives each card before deleting it. If deletion fails after unarchiving, the card remains active. Successfully deleted cards go to the board’s **Deleted items** until Deck purges them.

## Delete unreferenced attachment files

This script collects file IDs from active and archived cards on boards your account can read. It then lists files in your own Deck folder over WebDAV and reports files whose IDs it could not match. The preview includes paths, sizes, modification dates, and the total size selected.

```sh
python deck_cleanup_orphan_attachments.py --url "$NC_URL" --user "$NC_USER" \
  --min-age-days 7 --match-names --dry-run
```

- `--min-age-days 7` skips files modified in the last seven days. The default is one day.
- `--match-names` also keeps files whose basename matches a known attachment name.
- `--folder` selects the attachment folder in your Nextcloud Files. The default is `Deck`. Any unrelated files stored there can also appear in the deletion list.
- `--verbose` prints board names as the scan proceeds.

**Review the scan before deleting files.** Attachments on inaccessible boards or cards in **Deleted items** can appear unreferenced. An old file can qualify immediately after its card is deleted because the age filter uses the file’s modification time. If the scan reports board or card read errors, resolve them and rerun the preview. The script can proceed with an incomplete reference list.

To delete the listed files, rerun without `--dry-run` and confirm the new list. Files are deleted through WebDAV and can be restored while retained in your Nextcloud trash bin. If the server rejects recursive WebDAV listing and the script falls back to a single-level listing, nested files may be missed.

Both commands accept `--help` for the full option list and `--yes` to skip deletion confirmation in unattended runs.
