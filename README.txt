STATE ISSUE 3.5.0
Official operational release
=============================

Version 3.5.0 archives departed inmate records by departure month and year.
Version 3.4.0 merges concurrent edits to different records automatically.
Conflicting edits to the same record are still rejected to prevent lost work.

State Issue is a browser-based application for tracking clothing and property
requests, inventory, issue history, and staff messages. One Windows computer
hosts the app and its shared database. Other computers connect to that host
through a trusted local network or VPN.

Version 3.3.2 saves new requests atomically on the shared server, preventing
simultaneous workstations from reusing request numbers or overwriting each
other's new requests. Update the host and reload each workstation; the existing
LAN server and database remain in use. Version 3.3.1 groups Setup tools into
collapsed sections and removes saved-change logs from the active database after
seven days. Existing database backups may retain earlier log entries. Version
3.3 adds three staff-set inmate
review levels, color-coded profiles and requests, and a combined request
activity timeline. Version 3.2 added message completion and deletion and shows
linked messages on related records. Version 3.1 added the shared, structured
feedback inbox in Setup. These features do not add user accounts, role-based
permissions, or a security certification.

Project repository:
https://github.com/XLFatFluffy/State-Issue-App

QUICK START
-----------
1. Put the complete project folder in a permanent location on the Windows host.
2. Run SETUP_NEW_COMPUTER.bat. It checks Python and runs the automated tests.
   Administrator permission is needed to configure Windows Firewall.
3. Run INSTALL_STATE_ISSUE_SERVICE.bat as administrator. The first service
   installation downloads the pywin32 dependency and therefore needs internet.
4. Configure the host to use or reserve 10.9.50.171 on its private network.
   The server listens on all host network interfaces. Run START_STATE_ISSUE.bat
   on the host; workstations on the same approved network use
   OPEN_STATE_ISSUE.bat or http://10.9.50.171:8787/.

Read ADMIN_GUIDE.txt before putting operational data into the app. It covers
offline behavior, backups, recovery, updates, network access, and troubleshooting.

HOW IT WORKS
------------
- server.py serves Stateissue.html on TCP port 8787.
- Shared application data is stored in state_issue_v2.db, a SQLite database in
  the application folder by default. Set STATE_ISSUE_DATA to use a different
  data folder.
- The server makes daily and monthly SQLite backups in the backups folder
  while it is running. Setup can create an additional on-demand SQLite backup
  in the same host folder; no routine backup file is downloaded to workstations.
  An optional Windows Task Scheduler task can copy verified daily snapshots to
  a USB drive; see OPTIONAL USB BACKUP below.
- The host's localhost browser tab can work offline after it has loaded the app.
  Pending changes are stored in that browser and sync when the server returns,
  unless a concurrent edit creates a reconnect conflict that needs review.
- Workstations need the host network to load shared data and save changes. They
  cannot save while disconnected.
- The service worker caches only the application shell, not server-provided
  operational records.
- Normal use on the local network does not require internet access. Setup's
  optional Python installation, the first Windows service installation, and
  the automatic GitHub updater do require internet access.

FEATURES
--------
- Dashboard, inmate profiles, request review and fulfillment.
- Departed inmates are archived by departure month and year with a complete
  snapshot of their profile, requests and lines, issues and stock history,
  reminders, comments, linked handoffs, and related feedback; active roster
  removal no longer erases those archived records.
- Dashboard priority queue for requests, stock alerts, and active handoffs;
  live inmate search (press / to focus); alphabetical inmate and inventory lists.
- Unified prioritized work queue for pending requests, outstanding issues,
  overdue reminders, active handoffs, and stock exceptions; shared search across
  inmates, requests, messages, reminders, and inventory.
- Inmate activity timeline combining requests, issues, comments, messages, and
  review-level history. Request saves warn about likely duplicates and stock
  shortages; issue flows keep approved and available quantities explicit.
  When an item has already been physically issued but stock was not recorded,
  staff can explicitly override stock checks; the negative balance remains
  visible until reconciled through Adjust Inventory.
- Setup lets staff set per-size reorder triggers and desired on-hand stock
  targets. Inventory guidance compares recent issues and approved outstanding
  demand with current stock, and shows the quantity needed to reach the target;
  it never changes stock or places an order automatically.
- In-app alert count and action panel for pending work and 90-day handoff
  cleanup reminders. Work alerts remain until the related item is handled; old
  handoffs are never deleted automatically. The app must be
  open and connected to receive current updates; these are not OS push alerts.
- Each browser remembers its last tab and common list filters locally.
- Item and size catalog, inventory tracking, stock history, and low-stock alerts.
- Reports and CSV export.
- Printable issue lists grouped by request, with staff-set ASAP or upcoming-Friday timing.
- Shared team handoffs with Action needed, Question, and FYI types; editable
  display-name attribution; Open, In progress, Waiting, and Done statuses; and
  concise updates. Completed handoffs are separate in an accessible archive.
  Handoffs can link to requests or inmates and appear on those records.
- A 90-day reminder helps staff review and delete old handoffs; no records are
  deleted automatically.
- Comments, request snapshots, and an audit view of recent changes.
- Staff-set Routine, Needs review, and High risk inmate levels are color-coded
  on profiles and linked requests. Request activity brings together saved
  request snapshots, item issuance/voids, and comments in time order.
- Shared Setup inbox for detailed problem reports and improvement suggestions.
- Explicit JSON export/restore and automatic daily/monthly SQLite backups.
  Restore creates a host-side SQLite safety copy first and stops if that copy
  cannot be created.

IMPORTANT LIMITATIONS
---------------------
- There are no user accounts, authentication, or per-user permissions. Anyone
  who can reach the app can view and change shared records.
- Each browser requires a display name before the app can be used. Names are
  user-editable attribution labels, not verified identities or authentication.
  Changing a display name affects new activity; existing posts retain the name
  recorded when they were made. Handoff status changes show the display name of
  the person who made the latest update.
- Risk levels are staff-set review cues, not automatic decisions or a verified
  risk assessment. "Routine" means no additional flag is set, not that the
  inmate has never had an issue. Record factual reasons for review/high-risk.
- The server is intended for a trusted private network or VPN. Do not expose it
  directly to the public internet.
- CSV/JSON exports and database backups may contain sensitive personal
  information. Store them securely and limit access.
- An offline reconnect conflict is not merged automatically. The local copy is
  retained for review; save/export it and reconcile it against the server copy
  before discarding it.
- Problem reports and suggestions are shared with everyone who can access the
  app and are included in backups. Add a name or MDOC number when it helps
  identify the record involved.
- Automated tests cover the server, storage, HTTP behavior, and backup integrity.
  They do not replace manual testing of browser workflows or a verified restore.

OPTIONAL USB BACKUP (WINDOWS 7)
-------------------------------
The app's automatic backups stay on the host. To keep a separate daily copy on
a USB drive, use Windows Task Scheduler to run
copy_daily_backup_to_usb.py. This is optional: State Issue does not require the
USB drive, and a missing drive only makes the scheduled copy fail; the app
continues working. The helper selects the newest dated daily snapshot, verifies
it and the copied file, and keeps the newest 30 dated daily backups on the USB
drive. If the newest snapshot fails verification, the copy task reports an
error instead of silently using an older file. It does not copy or change the
live database.

1. When you have the USB drive, give it a stable drive letter and create a
   dedicated folder on it, for example E:\StateIssueBackups. Replace E: below
   with the drive letter Windows assigns to your flash drive.
2. On the host, open Command Prompt and run `where python`. Use the full path
   to python.exe shown there. If Python is not found, run SETUP_NEW_COMPUTER.bat
   first.
3. Open Task Scheduler from Start > Control Panel > Administrative Tools.
   Select Create Basic Task, give it a name such as State Issue USB Backup,
   and choose a Daily trigger at about 2:15 AM. This gives the running server's
   hourly backup check time to create the new daily snapshot.
4. Choose Start a program. Set Program/script to the full python.exe path from
   step 2. Set Add arguments to:

       "C:\State Issue\copy_daily_backup_to_usb.py" "E:\StateIssueBackups"

   Replace C:\State Issue with the actual application folder. If
   STATE_ISSUE_DATA points to a separate data folder, add its backups folder
   as a third path, for example:

       "C:\State Issue\copy_daily_backup_to_usb.py" "E:\StateIssueBackups" "D:\StateIssueData\backups"

5. After creating the task, open its Properties and use the Windows account
   that can access the USB drive. Select Run whether user is logged on or not
   for unattended runs; Windows will ask for that account's password. If the
   task cannot access the drive while logged off, select Run only when user is
   logged on and keep that account signed in. In Settings, enable Run task as
   soon as possible after a scheduled start is missed. Keep the flash drive
   connected at the scheduled time.
6. With the drive connected, right-click the task and select Run. Confirm that
   a `daily_YYYY-MM-DD.db` file appears in the USB folder. Task Scheduler shows
   a failure if the drive or source backup is unavailable; this does not stop
   or affect State Issue.

TESTING
-------
Run from the project folder:

    python test_server.py

The tests use a temporary database and do not touch the operational database.
The application server uses Python's standard library. The optional Windows
service requires pywin32.

PROJECT FILES
-------------
ADMIN_GUIDE.txt                     Administrator operations and recovery.
CONNECT_AND_TROUBLESHOOT.txt        Connection steps and network diagnostics.
Stateissue.html                     Browser application.
server.py                           HTTP server, SQLite storage, audit, backups.
copy_daily_backup_to_usb.py         Optional verified daily backup copy for USB.
seed.json                           Initial data for a new database.
sw.js                               Host-browser offline application shell.
test_server.py                      Automated server and data-handling tests.
windows_service.py                  Windows service host.
SETUP_NEW_COMPUTER.bat              Host setup and pre-install checks.
INSTALL_STATE_ISSUE_SERVICE.bat     Install/start the Windows service.
UNINSTALL_STATE_ISSUE_SERVICE.bat   Remove the service; data is retained.
UPDATE_STATE_ISSUE.bat              Validated GitHub updater for the host.
VERIFY_BACKUP.bat                   Read-only SQLite backup verification.
START_STATE_ISSUE.bat               Open the app on the host via localhost.
OPEN_STATE_ISSUE.bat                Open the app from a workstation.

DATA SAFETY
-----------
Never replace or delete state_issue_v2.db when updating program files. Back up
the database before maintenance, verify backup files regularly, and follow
ADMIN_GUIDE.txt for restoration. Do not commit live databases, exports, or
backup files to the repository.
