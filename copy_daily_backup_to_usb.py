#!/usr/bin/env python3
"""Copy the newest verified State Issue daily backup to a USB backup folder."""
import os
import re
import shutil
import sqlite3
import sys
import tempfile

DAILY_BACKUP_NAME = re.compile(r"^daily_\d{4}-\d{2}-\d{2}\.db$")
USB_BACKUP_KEEP = 30


def verify_sqlite(path):
    connection = sqlite3.connect(path)
    try:
        result = connection.execute("PRAGMA quick_check").fetchall()
    finally:
        connection.close()
    if result != [("ok",)]:
        raise sqlite3.DatabaseError("SQLite quick_check did not pass for %s" % path)


def latest_daily_backup(source_dir):
    if not os.path.isdir(source_dir):
        raise FileNotFoundError("Backup source folder does not exist: %s" % source_dir)
    names = sorted(
        name for name in os.listdir(source_dir)
        if DAILY_BACKUP_NAME.fullmatch(name)
    )
    if not names:
        raise FileNotFoundError("No daily State Issue backup was found in %s" % source_dir)
    return os.path.join(source_dir, names[-1])


def copy_latest_daily_backup(source_dir, destination_dir):
    if not os.path.isdir(destination_dir):
        raise FileNotFoundError(
            "USB backup folder is unavailable: %s" % destination_dir
        )

    source_path = latest_daily_backup(source_dir)
    verify_sqlite(source_path)
    target_path = os.path.join(destination_dir, os.path.basename(source_path))
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=os.path.basename(source_path) + ".",
        suffix=".tmp",
        dir=destination_dir,
    )
    os.close(file_descriptor)
    try:
        shutil.copy2(source_path, temporary_path)
        verify_sqlite(temporary_path)
        os.replace(temporary_path, target_path)
    finally:
        if os.path.exists(temporary_path):
            os.remove(temporary_path)

    usb_backups = sorted(
        name for name in os.listdir(destination_dir)
        if DAILY_BACKUP_NAME.fullmatch(name)
    )
    for old_name in usb_backups[:-USB_BACKUP_KEEP]:
        os.remove(os.path.join(destination_dir, old_name))

    return target_path


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (1, 2):
        print(
            "Usage: copy_daily_backup_to_usb.py USB_BACKUP_FOLDER "
            "[HOST_BACKUPS_FOLDER]",
            file=sys.stderr,
        )
        return 2

    script_dir = os.path.dirname(os.path.abspath(__file__))
    destination_dir = os.path.abspath(argv[0])
    source_dir = os.path.abspath(
        argv[1] if len(argv) == 2 else os.path.join(script_dir, "backups")
    )
    try:
        copied_path = copy_latest_daily_backup(source_dir, destination_dir)
    except (OSError, sqlite3.Error, ValueError) as error:
        print("USB backup failed: %s" % error, file=sys.stderr)
        return 1

    print("Verified daily backup copied to %s" % copied_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
