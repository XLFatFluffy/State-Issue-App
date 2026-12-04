#!/usr/bin/env python3
"""Automated checks for the State Issue server. Run:  python test_server.py
Uses a temporary folder, so it never touches the real database."""
import os, sys, tempfile, json, threading, unittest, sqlite3, importlib.util, re
from html.parser import HTMLParser

TMP = tempfile.mkdtemp(prefix="si_test_")
os.environ["STATE_ISSUE_DATA"] = TMP
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("srv", os.path.join(HERE, "server.py"))
srv = importlib.util.module_from_spec(spec); spec.loader.exec_module(srv)
updater_spec = importlib.util.spec_from_file_location(
    "state_issue_updater", os.path.join(HERE, "update_state_issue.py")
)
updater = importlib.util.module_from_spec(updater_spec)
updater_spec.loader.exec_module(updater)
usb_backup_spec = importlib.util.spec_from_file_location(
    "state_issue_usb_backup", os.path.join(HERE, "copy_daily_backup_to_usb.py")
)
usb_backup = importlib.util.module_from_spec(usb_backup_spec)
usb_backup_spec.loader.exec_module(usb_backup)

class T(unittest.TestCase):
    """Server tests use an isolated database and never touch live application data."""

    def setUp(self):
        # Each test starts from the same seeded state, so test order cannot
        # affect revisions, audit counts, or backup-file expectations.
        for f in os.listdir(TMP):
            p = os.path.join(TMP, f)
            if os.path.isfile(p): os.remove(p)
        import shutil
        shutil.rmtree(os.path.join(TMP, "backups"), ignore_errors=True)
        srv.migrate(); srv.load_state()

    def test_seed_file_exists_and_has_required_initial_state(self):
        with open(srv.SEED_PATH, "r", encoding="utf-8") as f:
            seed = json.load(f)
        for key in ("inmates", "archive", "requests", "requestItems", "issues", "txns", "items", "reminders", "inventoryChecks", "feedback", "settings"):
            self.assertIn(key, seed)
        self.assertIsInstance(seed["inmates"], list)
        self.assertIsInstance(seed["archive"], list)
        self.assertIsInstance(seed["items"], list)
        self.assertTrue(any(item.get("id") == "pants" for item in seed["items"]))

    def test_schema_version_recorded(self):
        c = sqlite3.connect(srv.DB_PATH)
        v = c.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0]
        c.close(); self.assertEqual(v, str(srv.SCHEMA_VERSION))

    def test_migrate_is_idempotent(self):
        srv.migrate(); srv.migrate()
        self.assertEqual(srv.load_state()[0], 0)

    def test_updater_distinguishes_certificate_failure_from_network_failure(self):
        import ssl
        import urllib.error

        certificate_error = urllib.error.URLError(
            ssl.SSLCertVerificationError("certificate verify failed")
        )
        certificate_message = updater.download_error_message(certificate_error)
        self.assertIn("TLS certificate could not be verified", certificate_message)
        self.assertIn("Do not disable certificate verification", certificate_message)

        network_message = updater.download_error_message(
            urllib.error.URLError("connection refused")
        )
        self.assertIn("internet connection, firewall, or proxy", network_message)
        self.assertNotIn("TLS certificate", network_message)

    def test_updater_preserves_configured_workstation_host_address(self):
        with tempfile.TemporaryDirectory() as install_dir, tempfile.TemporaryDirectory() as stage_dir:
            with open(
                os.path.join(install_dir, "OPEN_STATE_ISSUE.bat"),
                "w",
                encoding="utf-8",
                newline="",
            ) as file:
                file.write(
                    '@echo off\r\nset "STATE_ISSUE_ADDRESS=http://10.9.50.222:8787/"\r\n'
                    'start "State Issue" "%STATE_ISSUE_ADDRESS%"\r\n'
                )
            with open(
                os.path.join(stage_dir, "OPEN_STATE_ISSUE.bat"),
                "w",
                encoding="utf-8",
                newline="",
            ) as file:
                file.write(
                    '@echo off\r\nset "STATE_ISSUE_ADDRESS=http://10.9.50.171:8787/"\r\n'
                    'start "State Issue" "%STATE_ISSUE_ADDRESS%"\r\n'
                )

            updater.preserve_workstation_address(stage_dir, install_dir)

            with open(
                os.path.join(stage_dir, "OPEN_STATE_ISSUE.bat"),
                "r",
                encoding="utf-8",
                newline="",
            ) as file:
                updated_shortcut = file.read()
            self.assertIn(
                'set "STATE_ISSUE_ADDRESS=http://10.9.50.222:8787/"',
                updated_shortcut,
            )
            self.assertNotIn("10.9.50.171", updated_shortcut)
            self.assertNotIn("\n", updated_shortcut.replace("\r\n", ""))

    def test_updater_includes_optional_usb_backup_helper(self):
        self.assertIn("copy_daily_backup_to_usb.py", updater.UPDATE_FILES)

    def test_migrates_schema_v2_to_current(self):
        c = sqlite3.connect(srv.DB_PATH)
        c.execute("UPDATE schema_meta SET value='2' WHERE key='schema_version'")
        c.commit()
        c.close()
        srv.migrate()
        c = sqlite3.connect(srv.DB_PATH)
        version = c.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0]
        c.close()
        self.assertEqual(version, str(srv.SCHEMA_VERSION))

    def test_schema_v5_backfills_archive_record_revisions(self):
        c = sqlite3.connect(srv.DB_PATH)
        state = json.loads(
            c.execute("SELECT state_json FROM app_state WHERE id=1").fetchone()[0]
        )
        state["archive"] = [{"id": "A1001", "inmate": {"id": "i1001"}}]
        c.execute(
            "UPDATE app_state SET state_json=? WHERE id=1",
            (json.dumps(state),),
        )
        c.execute("UPDATE schema_meta SET value='4' WHERE key='schema_version'")
        c.commit()
        c.close()

        srv.migrate()

        self.assertEqual(srv.record_rev("archive", "A1001"), 0)

    def test_newer_database_refused(self):
        c = sqlite3.connect(srv.DB_PATH)
        c.execute("UPDATE schema_meta SET value='99' WHERE key='schema_version'"); c.commit(); c.close()
        with self.assertRaises(RuntimeError): srv.migrate()
        c = sqlite3.connect(srv.DB_PATH)
        c.execute("UPDATE schema_meta SET value='1' WHERE key='schema_version'"); c.commit(); c.close()

    def test_save_increments_revision(self):
        rev, st = srv.load_state()
        ok, r = srv.save_state(rev, st, "10.0.0.5")
        self.assertTrue(ok); self.assertEqual(r, 1)

    def test_feedback_reports_are_saved_and_status_is_audited(self):
        report = {
            "type": "Bug / problem",
            "area": "Requests",
            "target": "Approve button",
            "requestId": "R1042",
            "title": "Approve action does not save",
            "details": "The request stays pending after approval.",
            "steps": "Open the request and press Approve.",
            "expected": "The request should be approved.",
            "actual": "It remains pending.",
        }
        rev, item, state = srv.add_feedback_report(report, "10.0.0.5", "Worker")
        self.assertEqual(rev, 1)
        self.assertEqual(item["id"], "F1001")
        self.assertEqual(item["status"], "New")
        self.assertEqual(item["reporter"], "Worker")
        self.assertEqual(state["feedback"][0]["requestId"], "R1042")
        self.assertEqual(srv.load_state()[1]["feedback"][0]["title"], report["title"])
        backup = srv.backup_now("feedback_backup.db")
        c = sqlite3.connect(backup)
        backed_up = json.loads(
            c.execute("SELECT state_json FROM app_state WHERE id=1").fetchone()[0]
        )
        c.close()
        self.assertEqual(backed_up["feedback"][0]["id"], "F1001")
        rev, item, state = srv.update_feedback_status(
            "F1001", "Reviewing", "10.0.0.6", "Admin"
        )
        self.assertEqual(rev, 2)
        self.assertEqual(item["status"], "Reviewing")
        self.assertEqual(item["updatedBy"], "Admin")
        self.assertIn("feedback reports: 1 changed", srv.recent_audit(1)[0]["summary"])
        self.assertEqual(state["feedback"][0]["status"], "Reviewing")

    def test_feedback_report_validation_rejects_missing_or_oversized_fields(self):
        with self.assertRaises(ValueError):
            srv.add_feedback_report({"type": "Bug / problem"})
        with self.assertRaises(ValueError):
            srv.add_feedback_report({
                "type": "Bug / problem",
                "area": "Requests",
                "title": "Too long",
                "details": "x" * 3001,
            })
        with self.assertRaises(ValueError):
            srv.update_feedback_status("F1001", "Unknown")

    def test_stale_save_rejected(self):
        rev, st = srv.load_state()
        srv.save_state(rev, json.loads(json.dumps(st)), "a")
        ok, r = srv.save_state(rev, json.loads(json.dumps(st)), "b")
        self.assertFalse(ok); self.assertEqual(r, 1)

    def test_stale_save_merges_changes_to_different_records(self):
        rev, base = srv.load_state()
        first = json.loads(json.dumps(base))
        first["inmates"].append({"id": "i1001", "first": "One"})
        self.assertTrue(srv.save_state(rev, first, "first")[0])

        second = json.loads(json.dumps(base))
        second["inmates"].append({"id": "i1002", "first": "Two"})
        ok, saved_rev = srv.save_state(
            rev, second, "second", base_state=base
        )

        self.assertTrue(ok)
        self.assertEqual(saved_rev, 2)
        state = srv.load_state()[1]
        self.assertEqual(
            {record["first"] for record in state["inmates"]},
            {"One", "Two"},
        )

    def test_stale_save_merges_different_departed_archive_entries(self):
        rev, base = srv.load_state()
        first = json.loads(json.dumps(base))
        first["archive"].append(
            {"id": "A1001", "leftDate": "2026-10-12", "inmate": {"id": "i1"}}
        )
        self.assertTrue(srv.save_state(rev, first, "first")[0])

        second = json.loads(json.dumps(base))
        second["archive"].append(
            {"id": "A1002", "leftDate": "2026-11-03", "inmate": {"id": "i2"}}
        )
        ok, saved_rev = srv.save_state(
            rev, second, "second", base_state=base
        )

        self.assertTrue(ok)
        self.assertEqual(saved_rev, 2)
        state = srv.load_state()[1]
        self.assertEqual(
            {record["id"] for record in state["archive"]},
            {"A1001", "A1002"},
        )

    def test_stale_save_still_rejects_divergent_edits_to_same_record(self):
        rev, base = srv.load_state()
        first = json.loads(json.dumps(base))
        first["items"][0]["name"] = "First edit"
        self.assertTrue(srv.save_state(rev, first, "first")[0])

        second = json.loads(json.dumps(base))
        second["items"][0]["name"] = "Second edit"
        ok, current = srv.save_state(
            rev, second, "second", base_state=base
        )

        self.assertFalse(ok)
        self.assertEqual(current, 1)
        self.assertEqual(srv.load_state()[1]["items"][0]["name"], "First edit")

    def test_colliding_new_record_ids_are_reassigned_with_references(self):
        rev, base = srv.load_state()
        first = json.loads(json.dumps(base))
        first["inmates"].append({"id": "i1001", "first": "First"})
        self.assertTrue(srv.save_state(rev, first, "first")[0])

        second = json.loads(json.dumps(base))
        second["inmates"].append({"id": "i1001", "first": "Second"})
        second["requests"].append({"id": "R1001", "inmateId": "i1001"})
        ok, _ = srv.save_state(rev, second, "second", base_state=base)

        self.assertTrue(ok)
        _, state = srv.load_state()
        inmates = {record["first"]: record["id"] for record in state["inmates"]}
        self.assertEqual(inmates, {"First": "i1001", "Second": "i1002"})
        self.assertEqual(state["requests"][0]["inmateId"], "i1002")

    def test_concurrent_writers_only_one_wins(self):
        rev, st = srv.load_state()
        res = []
        def w(n):
            s2 = json.loads(json.dumps(st)); s2["inmates"] = [{"id": str(n)}]
            res.append(srv.save_state(rev, s2, "x"))
        ths = [threading.Thread(target=w, args=(i,)) for i in range(40)]
        [t.start() for t in ths]; [t.join() for t in ths]
        self.assertEqual(sum(1 for r in res if r[0]), 1)
        self.assertEqual(srv.load_state()[0], 1)

    def test_audit_records_counts_not_names(self):
        rev, st = srv.load_state()
        st["inmates"] = [{"id": "i1", "first": "Secret", "last": "Person", "mdoc": "Z9"}]
        srv.save_state(rev, st, "10.0.0.7")
        row = srv.recent_audit(1)[0]
        self.assertEqual(row["workstation"], "10.0.0.7")
        self.assertIn("inmate records: 1 added", row["summary"])
        self.assertNotIn("Secret", row["summary"]); self.assertNotIn("Z9", row["summary"])

    def test_audit_counts_removed_and_changed(self):
        rev, st = srv.load_state()
        st["issues"] = [{"id": "I1", "qty": 1}, {"id": "I2", "qty": 2}]
        ok, r = srv.save_state(rev, st, "a")
        st2 = json.loads(json.dumps(st)); st2["issues"] = [{"id": "I1", "qty": 5}]
        srv.save_state(r, st2, "a")
        s = srv.recent_audit(1)[0]["summary"]
        self.assertIn("issues: 1 removed, 1 changed", s)

    def test_audit_records_who(self):
        rev, st = srv.load_state()
        srv.save_state(rev, st, "10.0.0.9", "Officer")
        row = srv.recent_audit(1)[0]
        self.assertEqual(row["who"], "Officer")

    def test_audit_who_defaults_to_blank(self):
        rev, st = srv.load_state()
        srv.save_state(rev, st, "10.0.0.9")
        row = srv.recent_audit(1)[0]
        self.assertEqual(row["who"], "")

    def test_audit_entries_older_than_seven_days_are_deleted(self):
        now = srv.datetime.datetime.now(srv.datetime.timezone.utc)
        old_at = (now - srv.datetime.timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_at = (now - srv.datetime.timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        c = sqlite3.connect(srv.DB_PATH)
        c.executemany(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            [
                (old_at, "old", 1, "old change", ""),
                (recent_at, "recent", 2, "recent change", ""),
            ],
        )
        c.commit()
        c.close()

        rows = srv.recent_audit()

        self.assertEqual([row["workstation"] for row in rows], ["recent"])
        c = sqlite3.connect(srv.DB_PATH)
        remaining = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        c.close()
        self.assertEqual(remaining, 1)

    def test_backup_is_consistent_copy(self):
        rev, st = srv.load_state()
        srv.save_state(rev, json.loads(json.dumps(st)), "a")
        path = srv.backup_now("daily_test.db")
        c = sqlite3.connect(path)
        self.assertEqual(c.execute("SELECT revision FROM app_state").fetchone()[0], 1)
        c.close()

    def test_daily_and_monthly_backups_created_once(self):
        srv.run_backups_if_due(); srv.run_backups_if_due()
        files = os.listdir(srv.BACKUP_DIR)
        self.assertEqual(len([f for f in files if f.startswith("daily_")]), 1)
        self.assertEqual(len([f for f in files if f.startswith("monthly_")]), 1)

    def test_manual_backup_is_created_in_host_backup_directory(self):
        path = srv.create_manual_backup()
        self.assertEqual(os.path.dirname(path), srv.BACKUP_DIR)
        self.assertTrue(os.path.basename(path).startswith("manual_"))
        self.assertTrue(path.endswith(".db"))
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(srv.latest_backup()["name"], os.path.basename(path))

    def test_prune_keeps_limits(self):
        os.makedirs(srv.BACKUP_DIR, exist_ok=True)
        for i in range(40):
            open(os.path.join(srv.BACKUP_DIR, "daily_2000-01-%03d.db" % i), "w").close()
        for i in range(20):
            open(os.path.join(srv.BACKUP_DIR, "monthly_2000-%03d.db" % i), "w").close()
        for i in range(40):
            open(os.path.join(srv.BACKUP_DIR, "manual_2000-%03d.db" % i), "w").close()
        srv.prune_backups()
        files = os.listdir(srv.BACKUP_DIR)
        self.assertEqual(len([f for f in files if f.startswith("daily_")]), srv.DAILY_KEEP)
        self.assertEqual(len([f for f in files if f.startswith("monthly_")]), srv.MONTHLY_KEEP)
        self.assertEqual(len([f for f in files if f.startswith("manual_")]), srv.MANUAL_KEEP)

    def test_messages_counted_in_audit_without_text(self):
        rev, st = srv.load_state()
        st["messages"] = [{"id": "M1", "from": "Officer", "to": "Worker", "text": "Secret note"}]
        srv.save_state(rev, st, "10.0.0.9")
        s = srv.recent_audit(1)[0]["summary"]
        self.assertIn("work queue items: 1 added", s)
        self.assertNotIn("Secret", s)

    def test_concurrent_work_items_get_unique_ids_and_are_all_saved(self):
        items = []
        lock = threading.Lock()

        def add(index):
            result = srv.add_work_item(
                {"title": "Work %d" % index, "body": "Details %d" % index},
                "workstation-%d" % index,
            )
            with lock:
                items.append(result[1]["id"])

        threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        self.assertEqual(len(items), 12)
        self.assertEqual(len(set(items)), 12)
        rev, state = srv.load_state()
        self.assertEqual(rev, 12)
        self.assertEqual(len(state["messages"]), 12)

    def test_concurrent_requests_get_unique_ids_and_preserve_each_entry(self):
        rev, state = srv.load_state()
        state["inmates"] = [{"id": "i1001", "first": "Alex", "last": "Example"}]
        self.assertTrue(srv.save_state(rev, state, "setup")[0])
        results = []
        errors = []
        lock = threading.Lock()

        def add(index):
            try:
                result = srv.add_request(
                    {
                        "inmateId": "i1001",
                        "date": "2026-11-05",
                        "type": "Inmate Request",
                        "officer": "",
                        "notes": "Entry %d" % index,
                    },
                    [{
                        "itemId": "shirt",
                        "size": "L",
                        "qty": index + 1,
                        "decision": "pending",
                        "reason": "",
                        "decisionReason": "",
                        "issuedQty": 0,
                    }],
                    "submission-%d" % index,
                    "workstation-%d" % index,
                )
                with lock:
                    results.append(result[1]["id"])
            except Exception as error:
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=add, args=(i,)) for i in range(12)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 12)
        self.assertEqual(len(set(results)), 12)
        rev, state = srv.load_state()
        self.assertEqual(rev, 13)
        self.assertEqual(len(state["requests"]), 12)
        self.assertEqual(len(state["requestItems"]), 12)
        by_note = {request["notes"]: request for request in state["requests"]}
        for index in range(12):
            request = by_note["Entry %d" % index]
            line = next(
                item for item in state["requestItems"]
                if item["requestId"] == request["id"]
            )
            self.assertEqual(line["qty"], index + 1)
            self.assertTrue(line["id"].startswith("RI"))
        self.assertEqual(len({line["id"] for line in state["requestItems"]}), 12)

    def test_request_submission_retry_is_idempotent(self):
        rev, state = srv.load_state()
        state["inmates"] = [{"id": "i1001"}]
        self.assertTrue(srv.save_state(rev, state, "setup")[0])
        request = {
            "inmateId": "i1001",
            "date": "2026-11-05",
            "type": "Inmate Request",
            "officer": "",
            "notes": "Retry-safe request",
        }
        items = [{
            "itemId": "shirt",
            "size": "L",
            "qty": 1,
            "decision": "pending",
            "reason": "",
            "decisionReason": "",
            "issuedQty": 0,
        }]
        first = srv.add_request(request, items, "same-submission")
        second = srv.add_request(request, items, "same-submission")
        self.assertEqual(first[0], second[0])
        self.assertEqual(first[1]["id"], second[1]["id"])
        self.assertEqual(len(second[2]["requests"]), 1)

    def test_stale_full_state_save_cannot_replace_a_concurrent_request(self):
        rev, state = srv.load_state()
        state["inmates"] = [{"id": "i1001"}]
        self.assertTrue(srv.save_state(rev, state, "setup")[0])
        base_rev, stale_state = srv.load_state()
        stale_state["issues"] = [{"id": "I1001", "qty": 1}]
        srv.add_request(
            {
                "inmateId": "i1001",
                "date": "2026-11-05",
                "type": "Inmate Request",
                "officer": "",
                "notes": "Preserve this concurrent request",
            },
            [{
                "itemId": "shirt",
                "size": "L",
                "qty": 1,
                "decision": "pending",
                "reason": "",
                "decisionReason": "",
                "issuedQty": 0,
            }],
            "concurrent-request",
        )

        saved, current_rev = srv.save_state(base_rev, stale_state, "stale-editor")

        self.assertFalse(saved)
        self.assertEqual(current_rev, base_rev + 1)
        current_rev, current_state = srv.load_state()
        self.assertEqual(len(current_state["requests"]), 1)
        self.assertEqual(current_state["requests"][0]["notes"], "Preserve this concurrent request")
        self.assertEqual(current_state["issues"], [])

    def test_work_item_can_be_completed_reopened_and_deleted_with_replies(self):
        rev, state = srv.load_state()
        state["messages"] = [{
            "id": "M1001",
            "title": "Request fixed",
            "body": "The request issue has been corrected.",
            "status": "open",
            "links": [{"type": "request", "id": "R1001"}],
        }]
        state["comments"] = [{
            "id": "C1001",
            "parentType": "message",
            "parentId": "M1001",
            "text": "Thanks for the update.",
        }]
        self.assertTrue(srv.save_state(rev, state, "host")[0])
        rev, item, state = srv.update_work_item_status(
            "M1001", "completed", "workstation", "Admin"
        )
        self.assertEqual(rev, 2)
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["updatedBy"], "Admin")
        self.assertEqual(state["messages"][0]["status"], "completed")
        self.assertEqual(srv.update_work_item_status("M1001", "completed")[0], rev)
        rev, item, state = srv.update_work_item_status("M1001", "open")
        self.assertEqual(rev, 3)
        self.assertEqual(item["status"], "open")
        rev, item, state = srv.delete_work_item("M1001", "workstation", "Admin")
        self.assertEqual(rev, 4)
        self.assertEqual(item["id"], "M1001")
        self.assertEqual(state["messages"], [])
        self.assertEqual(state["comments"], [])
        self.assertIn("work queue items: 1 removed", srv.recent_audit(1)[0]["summary"])
        self.assertIn("comments: 1 removed", srv.recent_audit(1)[0]["summary"])

    def test_work_item_actions_reject_unknown_messages_and_statuses(self):
        with self.assertRaises(ValueError):
            srv.update_work_item_status("M9999", "completed")
        with self.assertRaises(ValueError):
            srv.update_work_item_status("M9999", "unknown")
        with self.assertRaises(ValueError):
            srv.delete_work_item("M9999")

    def test_comments_counted_in_audit_without_text(self):
        rev, st = srv.load_state()
        st["comments"] = [{"id": "C1", "parentType": "inmate", "parentId": "i1",
                            "text": "Secret comment text", "author": "A", "at": "now"}]
        srv.save_state(rev, st, "10.0.0.9")
        s = srv.recent_audit(1)[0]["summary"]
        self.assertIn("comments: 1 added", s)
        self.assertNotIn("Secret", s)

    def test_comment_only_save_is_not_labeled_settings_only(self):
        rev, st = srv.load_state()
        st["comments"] = [{"id": "C1", "parentType": "inmate", "parentId": "i1",
                            "text": "hello", "author": "A", "at": "now"}]
        srv.save_state(rev, st, "10.0.0.9")
        s = srv.recent_audit(1)[0]["summary"]
        self.assertNotEqual(s, "settings only")

    def test_long_poll_wakes_on_save(self):
        import time
        rev, st = srv.load_state()
        result = {}
        def waiter():
            t0 = time.time(); result["rev"] = srv.wait_for_revision(rev, 10); result["secs"] = time.time() - t0
        th = threading.Thread(target=waiter); th.start()
        time.sleep(0.3)
        srv.save_state(rev, json.loads(json.dumps(st)), "x")
        th.join(12)
        self.assertEqual(result["rev"], 1)
        self.assertLess(result["secs"], 5)

    def test_long_poll_times_out_without_change(self):
        rev, _ = srv.load_state()
        import time
        t0 = time.time()
        self.assertEqual(srv.wait_for_revision(rev, 1.5), rev)
        self.assertGreaterEqual(time.time() - t0, 1.4)

    def test_boot_json_cannot_break_out_of_script(self):
        j = srv.boot_json(0, {"inmates": [{"notes": "</script><script>alert(1)</script>"}]})
        self.assertNotIn("</script>", j)
        self.assertEqual(json.loads(j)["state"]["inmates"][0]["notes"], "</script><script>alert(1)</script>")

    def test_realistic_state_round_trip_preserves_operational_edge_cases(self):
        """Mirror anonymized patterns from the supplied JSON backup, not its PII."""
        rev, state = srv.load_state()
        state["items"].append({"id": "item1008", "name": "Mat", "category": "Mat",
                                "sizes": ["A-new", "B-slight use"], "active": True})
        state["inmates"] = [{"id": "i1001", "mdoc": "L0427", "first": "Test",
                             "last": "Person", "status": "active", "zone": "A",
                             "sizes": {"pants": "2X - Black/White", "showershoes": "XXL"}}]
        state["requests"] = [{"id": "R1001", "inmateId": "i1001", "date": "2026-10-05",
                              "created": "2026-10-05T21:26:32.344Z", "type": "Officer",
                              "officer": "Test Officer", "notes": "state issue", "status": "partial"}]
        state["requestItems"] = [{"id": "RI1001", "requestId": "R1001", "itemId": "item1008",
                                  "size": "A-new", "qty": 2, "decision": "approved", "issuedQty": 1}]
        state["issues"] = [{"id": "I1001", "requestId": "R1001", "type": "Officer",
                            "inmateId": "i1001", "date": "2026-10-05", "itemId": "item1008",
                            "size": "A-new", "qty": 1, "reason": "Other"}]
        state["txns"] = [
            {"id": "T1001", "date": "2026-10-05", "itemId": "item1008", "size": "A-new",
             "qty": 10, "type": "Stock Received", "notes": "test stock receipt"},
            {"id": "T1002", "date": "2026-10-05", "itemId": "item1008", "size": "A-new",
             "qty": -1, "type": "Issue", "issueId": "I1001", "notes": "test issue"},
        ]
        state["reminders"] = [{"id": "RM1001", "type": "outstanding", "status": "open",
                               "inmateId": "i1001", "itemId": "item1008", "size": "A-new",
                               "qtyOwed": 1, "requestId": "R1001"}]
        state["inventoryChecks"] = [{"id": "IC1001", "date": "2026-10-05", "rows": [
            {"itemId": "item1008", "size": "A-new", "system": 9, "physical": 8, "diff": -1}],
            "differences": 1}]
        ok, newrev = srv.save_state(rev, state, "fixture")
        self.assertTrue(ok)
        loaded_rev, loaded = srv.load_state()
        self.assertEqual(loaded_rev, newrev)
        self.assertEqual(loaded["inmates"][0]["mdoc"], "L0427")
        self.assertEqual(loaded["items"][-1]["sizes"], ["A-new", "B-slight use"])
        self.assertEqual(loaded["requests"][0]["type"], "Officer")
        self.assertEqual(loaded["requestItems"][0]["issuedQty"], 1)
        self.assertEqual(loaded["txns"][1]["qty"], -1)
        self.assertEqual(loaded["reminders"][0]["qtyOwed"], 1)
        self.assertEqual(loaded["inventoryChecks"][0]["differences"], 1)

    def _start_http_server(self):
        httpd = srv.Server(("127.0.0.1", 0), srv.Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(httpd.shutdown)
        return "http://127.0.0.1:%d" % httpd.server_address[1]

    def test_http_ping_reports_version_and_revision(self):
        import urllib.request
        base = self._start_http_server()
        with urllib.request.urlopen(base + "/api/ping", timeout=3) as response:
            body = json.loads(response.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertEqual(body["version"], srv.APP_VERSION)
        self.assertEqual(body["rev"], 0)

    def test_http_manual_backup_saves_on_server_and_status_reports_it(self):
        import urllib.request
        base = self._start_http_server()
        request = urllib.request.Request(
            base + "/api/backups",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            result = json.loads(response.read().decode("utf-8"))
        self.assertTrue(result["ok"])
        self.assertTrue(result["name"].startswith("manual_"))
        self.assertTrue(os.path.isfile(os.path.join(srv.BACKUP_DIR, result["name"])))
        with urllib.request.urlopen(base + "/api/backups/status", timeout=3) as response:
            status = json.loads(response.read().decode("utf-8"))
        self.assertEqual(status["latest"]["name"], result["name"])

    def test_http_manual_backup_failure_returns_safe_error(self):
        import urllib.request, urllib.error
        from unittest.mock import patch
        base = self._start_http_server()
        request = urllib.request.Request(
            base + "/api/backups",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch.object(srv, "create_manual_backup", side_effect=OSError("private/path")):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request, timeout=3)
        body = json.loads(error.exception.read().decode("utf-8"))
        error.exception.close()
        self.assertFalse(body["ok"])
        self.assertIn("backup-folder permissions", body["error"])
        self.assertNotIn("private/path", body["error"])

    def test_http_state_endpoint_returns_seeded_state(self):
        import urllib.request
        base = self._start_http_server()
        with urllib.request.urlopen(base + "/api/state", timeout=3) as response:
            body = json.loads(response.read().decode("utf-8"))
        self.assertEqual(body["rev"], 0)
        self.assertIn("pants", [x["id"] for x in body["state"]["items"]])
        self.assertIsInstance(body["state"]["requests"], list)

    def test_http_post_saves_state_and_rejects_stale_revision(self):
        import urllib.request, urllib.error
        base = self._start_http_server()
        _, state = srv.load_state()
        payload = json.dumps({"baseRev": 0, "state": state, "who": "Worker"}).encode("utf-8")
        req = urllib.request.Request(base + "/api/state", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=3) as response:
            saved = json.loads(response.read().decode("utf-8"))
        self.assertEqual(saved["rev"], 1)
        stale = urllib.request.Request(base + "/api/state", data=payload,
                                       headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(stale, timeout=3)
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(json.loads(ctx.exception.read().decode("utf-8"))["error"], "CONFLICT")
        ctx.exception.close()

    def test_http_post_creates_request_with_server_assigned_ids(self):
        import urllib.request
        rev, state = srv.load_state()
        state["inmates"] = [{"id": "i1001", "first": "Alex", "last": "Example"}]
        self.assertTrue(srv.save_state(rev, state, "setup")[0])
        base = self._start_http_server()
        payload = json.dumps({
            "submissionId": "http-request-1",
            "request": {
                "inmateId": "i1001",
                "date": "2026-11-05",
                "type": "Inmate Request",
                "officer": "",
                "notes": "HTTP request",
            },
            "items": [{
                "itemId": "shirt",
                "size": "L",
                "qty": 1,
                "decision": "pending",
                "reason": "",
                "decisionReason": "",
                "issuedQty": 0,
            }],
            "who": "Worker",
        }).encode("utf-8")
        req = urllib.request.Request(
            base + "/api/requests", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            body = json.loads(response.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertEqual(body["request"]["id"], "R1001")
        self.assertEqual(body["state"]["requests"][0]["id"], "R1001")
        self.assertEqual(body["state"]["requestItems"][0]["requestId"], "R1001")
        self.assertEqual(body["rev"], body["state"]["rev"])

    def test_http_post_merges_stale_independent_record_changes(self):
        import urllib.request
        base = self._start_http_server()
        rev, base_state = srv.load_state()
        first = json.loads(json.dumps(base_state))
        first["inmates"].append({"id": "i1001", "first": "One"})
        first_request = urllib.request.Request(
            base + "/api/state",
            data=json.dumps({
                "baseRev": rev,
                "baseState": base_state,
                "state": first,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(first_request, timeout=3) as response:
            self.assertEqual(response.status, 200)

        second = json.loads(json.dumps(base_state))
        second["inmates"].append({"id": "i1002", "first": "Two"})
        second_request = urllib.request.Request(
            base + "/api/state",
            data=json.dumps({
                "baseRev": rev,
                "baseState": base_state,
                "state": second,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(second_request, timeout=3) as response:
            result = json.loads(response.read().decode("utf-8"))

        self.assertTrue(result["merged"])
        self.assertEqual(result["rev"], 2)
        self.assertEqual(
            {record["first"] for record in result["state"]["inmates"]},
            {"One", "Two"},
        )

    def test_http_post_rejects_invalid_state_shape(self):
        import urllib.request, urllib.error
        base = self._start_http_server()
        payload = json.dumps({"baseRev": 0, "state": {"inmates": "not-a-list"}}).encode("utf-8")
        req = urllib.request.Request(base + "/api/state", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_http_post_adds_work_item_and_returns_saved_state(self):
        import urllib.request
        base = self._start_http_server()
        payload = json.dumps({
            "message": {
                "title": "Coordinate pickup",
                "body": "Confirm the time with the team.",
                "author": "Worker",
                "created": "2026-10-22T14:00:00Z",
                "category": "Follow-up",
                "priority": "normal",
                "status": "open",
                "links": [],
                "comments": [],
            },
            "who": "Worker",
        }).encode("utf-8")
        req = urllib.request.Request(
            base + "/api/messages", data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            body = json.loads(response.read().decode("utf-8"))
        self.assertTrue(body["ok"])
        self.assertEqual(body["message"]["id"], "M1001")
        self.assertEqual(body["state"]["messages"][0]["title"], "Coordinate pickup")
        self.assertEqual(body["state"]["rev"], body["rev"])

    def test_http_post_rejects_empty_work_item(self):
        import urllib.request, urllib.error
        base = self._start_http_server()
        req = urllib.request.Request(
            base + "/api/messages",
            data=json.dumps({"message": {"title": "", "body": ""}}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_http_message_status_and_delete(self):
        import urllib.request
        base = self._start_http_server()
        _, message, _ = srv.add_work_item(
            {
                "title": "Update request",
                "body": "The issue was fixed.",
                "links": [{"type": "request", "id": "R1001"}],
                "comments": [],
            },
            "host",
        )
        req = urllib.request.Request(
            base + "/api/messages/status",
            data=json.dumps({
                "id": message["id"],
                "status": "in_progress",
                "who": "Admin",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            claimed = json.loads(response.read().decode("utf-8"))
        self.assertEqual(claimed["message"]["status"], "in_progress")

        req = urllib.request.Request(
            base + "/api/messages/status",
            data=json.dumps({
                "id": message["id"],
                "status": "completed",
                "who": "Admin",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            completed = json.loads(response.read().decode("utf-8"))
        self.assertEqual(completed["message"]["status"], "completed")

        req = urllib.request.Request(
            base + "/api/messages/delete",
            data=json.dumps({"id": message["id"], "who": "Admin"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            deleted = json.loads(response.read().decode("utf-8"))
        self.assertEqual(deleted["message"]["id"], message["id"])
        self.assertEqual(deleted["state"]["messages"], [])

    def test_work_item_can_move_through_handoff_statuses(self):
        _, message, _ = srv.add_work_item({
            "title": "Check the request",
            "body": "Confirm the requested size.",
            "kind": "action",
        }, "host", "Sam")
        self.assertEqual(message["kind"], "action")

        rev, updated, state = srv.update_work_item_status(
            message["id"], "in_progress", "host", "Alex"
        )
        self.assertEqual(rev, 2)
        self.assertEqual(updated["status"], "in_progress")
        self.assertEqual(updated["updatedBy"], "Alex")
        self.assertEqual(state["messages"][0]["updatedBy"], "Alex")

        rev, updated, _ = srv.update_work_item_status(message["id"], "waiting", "host", "Sam")
        self.assertEqual(rev, 3)
        self.assertEqual(updated["status"], "waiting")

        with self.assertRaises(ValueError):
            srv.update_work_item_status(message["id"], "unknown")

    def test_http_feedback_submission_and_status_update(self):
        import urllib.request
        base = self._start_http_server()
        report = {
            "type": "Improvement suggestion",
            "area": "Requests",
            "target": "Request detail screen",
            "requestId": "R1042",
            "title": "Show item size in the list",
            "details": "It would help to show the requested size without opening each request.",
            "steps": "",
            "expected": "The size is visible in the request list.",
            "actual": "",
        }
        req = urllib.request.Request(
            base + "/api/feedback",
            data=json.dumps({"report": report, "who": "Worker"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            created = json.loads(response.read().decode("utf-8"))
        self.assertTrue(created["ok"])
        self.assertEqual(created["report"]["id"], "F1001")
        self.assertEqual(created["state"]["feedback"][0]["reporter"], "Worker")

        req = urllib.request.Request(
            base + "/api/feedback/status",
            data=json.dumps({
                "id": "F1001",
                "status": "Planned",
                "who": "Administrator",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as response:
            updated = json.loads(response.read().decode("utf-8"))
        self.assertEqual(updated["report"]["status"], "Planned")
        self.assertEqual(updated["state"]["feedback"][0]["status"], "Planned")
        self.assertEqual(updated["rev"], 2)

    def test_http_feedback_rejects_invalid_submission(self):
        import urllib.request, urllib.error
        base = self._start_http_server()
        req = urllib.request.Request(
            base + "/api/feedback",
            data=json.dumps({
                "report": {
                    "type": "Bug / problem",
                    "area": "Requests",
                    "title": "",
                    "details": "",
                },
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 400)
        ctx.exception.close()

    def test_http_root_includes_bootstrap_and_no_store_header(self):
        import urllib.request
        base = self._start_http_server()
        with urllib.request.urlopen(base + "/", timeout=3) as response:
            page = response.read().decode("utf-8")
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertIn("__STATE_ISSUE_SERVER_STATE__", page)
        self.assertIn('"rev":0', page)

    def test_service_worker_endpoint_is_served_without_cache(self):
        import urllib.request
        base = self._start_http_server()
        with urllib.request.urlopen(base + "/sw.js", timeout=3) as response:
            script = response.read().decode("utf-8")
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertIn("javascript", response.headers.get("Content-Type", ""))
        self.assertIn("addEventListener", script)

    def test_backup_integrity_and_state_can_be_read_from_backup(self):
        rev, state = srv.load_state()
        state["items"].append({"id": "custom", "name": "Custom item", "category": "Linen",
                                "sizes": ["Used"], "active": True})
        ok, _ = srv.save_state(rev, state, "backup_test")
        self.assertTrue(ok)
        path = srv.backup_now("restore_test.db")
        c = sqlite3.connect(path)
        try:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
            self.assertEqual(row[0], 1)
            restored = json.loads(row[1])
            self.assertEqual(restored["items"][-1]["id"], "custom")
        finally:
            c.close()

    def test_verify_backup_passes_for_a_good_backup(self):
        rev, state = srv.load_state()
        ok, _ = srv.save_state(rev, state, "verify_test", "Officer")
        self.assertTrue(ok)
        path = srv.backup_now("verify_good.db")
        self.assertTrue(srv.verify_backup(path))

    def test_verify_backup_fails_for_a_missing_file(self):
        self.assertFalse(srv.verify_backup(os.path.join(srv.BACKUP_DIR, "does_not_exist.db")))

    def test_verify_backup_fails_for_a_corrupted_file(self):
        path = srv.backup_now("verify_corrupt.db")
        with open(path, "r+b") as f:
            f.seek(100)
            f.write(b"\x00" * 50)
        self.assertFalse(srv.verify_backup(path))

    def test_seed_and_backup_contract_preserve_optional_fields(self):
        """The real backup uses v3 export data; exercise its broad contract without PII."""
        with open(srv.SEED_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        state.update({"version": 3, "seq": {"inmate": 1301, "request": 1062, "issue": 1296,
                                             "txn": 1437, "item": 1009, "ri": 1197,
                                             "inventoryCheck": 1001},
                      "requestItems": [], "issues": [], "txns": [], "deletions": [],
                      "reminders": [], "inventoryChecks": [], "messages": [],
                      "settings": {"lastBackup": None, "autoBackup": True, "backupRev": 0,
                                   "minStock": {}},
                      "_backup": {"app": "StateIssue", "created": "2026-10-09T08:19:00Z",
                                  "inmates": 0, "issues": 0, "txns": 0, "requests": 0,
                                  "reminders": 0, "inventoryChecks": 0}})
        self.assertEqual(state["version"], 3)
        for key in ("inmates", "items", "requests", "requestItems", "issues", "txns",
                    "reminders", "inventoryChecks", "settings", "seq", "_backup"):
            self.assertIn(key, state)
        self.assertEqual(state["_backup"]["txns"], len(state["txns"]))
        self.assertEqual(json.loads(json.dumps(state))["seq"]["inventoryCheck"], 1001)


class UsbBackupTests(unittest.TestCase):
    def create_database(self, path, value):
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES (?)", (value,))
        connection.commit()
        connection.close()

    def test_copies_and_verifies_newest_daily_backup(self):
        with tempfile.TemporaryDirectory() as root:
            source_dir = os.path.join(root, "backups")
            destination_dir = os.path.join(root, "usb")
            os.makedirs(source_dir)
            os.makedirs(destination_dir)
            self.create_database(
                os.path.join(source_dir, "daily_2026-12-01.db"), "older"
            )
            self.create_database(
                os.path.join(source_dir, "daily_2026-12-02.db"), "newest"
            )
            self.create_database(
                os.path.join(source_dir, "monthly_2026-12.db"), "monthly"
            )

            copied_path = usb_backup.copy_latest_daily_backup(
                source_dir, destination_dir
            )

            self.assertEqual(os.path.basename(copied_path), "daily_2026-12-02.db")
            usb_backup.verify_sqlite(copied_path)
            copied = sqlite3.connect(copied_path)
            self.assertEqual(
                copied.execute("SELECT value FROM sample").fetchone()[0], "newest"
            )
            copied.close()

    def test_unavailable_usb_folder_does_not_copy_or_modify_source(self):
        with tempfile.TemporaryDirectory() as root:
            source_dir = os.path.join(root, "backups")
            os.makedirs(source_dir)
            source = os.path.join(source_dir, "daily_2026-12-02.db")
            self.create_database(source, "source")
            missing_destination = os.path.join(root, "missing-usb")

            with self.assertRaises(FileNotFoundError):
                usb_backup.copy_latest_daily_backup(source_dir, missing_destination)

            self.assertTrue(os.path.isfile(source))
            self.assertFalse(os.path.exists(missing_destination))

    def test_invalid_backup_does_not_replace_existing_usb_copy(self):
        with tempfile.TemporaryDirectory() as root:
            source_dir = os.path.join(root, "backups")
            destination_dir = os.path.join(root, "usb")
            os.makedirs(source_dir)
            os.makedirs(destination_dir)
            source = os.path.join(source_dir, "daily_2026-12-02.db")
            with open(source, "wb") as file:
                file.write(b"not a database")
            existing_copy = os.path.join(destination_dir, "daily_2026-12-02.db")
            self.create_database(existing_copy, "keep")

            with self.assertRaises(sqlite3.DatabaseError):
                usb_backup.copy_latest_daily_backup(source_dir, destination_dir)

            copied = sqlite3.connect(existing_copy)
            self.assertEqual(
                copied.execute("SELECT value FROM sample").fetchone()[0], "keep"
            )
            copied.close()

    def test_retains_only_the_newest_30_usb_daily_backups(self):
        with tempfile.TemporaryDirectory() as root:
            source_dir = os.path.join(root, "backups")
            destination_dir = os.path.join(root, "usb")
            os.makedirs(source_dir)
            os.makedirs(destination_dir)
            for day in range(1, 32):
                name = "daily_2026-01-%02d.db" % day
                with open(os.path.join(destination_dir, name), "wb") as file:
                    file.write(b"older copy")
            self.create_database(
                os.path.join(source_dir, "daily_2026-02-01.db"), "newest"
            )

            usb_backup.copy_latest_daily_backup(source_dir, destination_dir)

            names = sorted(os.listdir(destination_dir))
            self.assertEqual(len(names), 30)
            self.assertNotIn("daily_2026-01-01.db", names)
            self.assertNotIn("daily_2026-01-02.db", names)
            self.assertIn("daily_2026-02-01.db", names)


class ClientSourceChecks(unittest.TestCase):
    """Static client checks catch regressions not covered by server/API tests."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "Stateissue.html"), "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_workstations_target_the_host_ip_and_server_accepts_network_connections(self):
        with open(
            os.path.join(HERE, "OPEN_STATE_ISSUE.bat"), "r", encoding="utf-8"
        ) as file:
            shortcut = file.read()
        self.assertIn(
            'STATE_ISSUE_ADDRESS=http://10.9.50.171:8787/', shortcut
        )
        self.assertEqual(srv.HOST, "0.0.0.0")

    def test_message_body_preserves_typed_line_breaks(self):
        # CSS preserves the message's original newlines without converting them
        # into HTML, keeping the text safe while retaining its formatting.
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('esc(body)+"</div>"', compact)
        self.assertIn("white-space:pre-wrap", compact)

    def test_render_setup_populates_display_name_field(self):
        compact = re.sub(r"\s+", "", self.html)
        idx = compact.index("functionrenderSetup(){")
        body = compact[idx:idx + 500]
        self.assertIn('$("displayName")', body)
        self.assertIn("displayName()", body)

    def test_setup_has_detailed_shared_feedback_form_and_inbox(self):
        compact = re.sub(r"\s+", "", self.html)
        for field in (
            "feedbackType",
            "feedbackArea",
            "feedbackTarget",
            "feedbackRequestId",
            "feedbackTitle",
            "feedbackDetails",
            "feedbackSteps",
            "feedbackExpected",
            "feedbackActual",
            "feedbackSearch",
            "feedbackFilter",
            "feedbackInbox",
            "feedbackSummary",
        ):
            self.assertIn('id="' + field + '"', compact)
        self.assertIn('"/api/feedback"', compact)
        self.assertIn('"/api/feedback/status"', compact)
        self.assertIn("functionfeedbackPost(path,payload,successMessage)", compact)
        self.assertIn("a name or MDOC", self.html)

    def test_version_note_describes_connected_workstations_without_implying_access_control(self):
        self.assertIn("shared across connected workstations", self.html)
        self.assertNotIn("shared across authorized workstations", self.html)

    def test_display_name_is_local_to_each_workstation(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('varDISPLAY_NAME_KEY="stateIssueWorkstationName"', compact)
        self.assertIn("localStorage.setItem(DISPLAY_NAME_KEY,name)", compact)
        self.assertIn("functionsaveDisplayName(value)", compact)
        self.assertIn("workstationDisplayName=name", compact)
        self.assertNotIn("db.settings.displayName", compact)
        self.assertIn("functionshowRequiredName()", compact)
        self.assertIn("showRequiredName();", compact)
        self.assertIn("if(!displayName()){showRequiredName();", compact)
        self.assertIn("Adisplaynameisrequired.", compact)

    def test_request_details_show_compact_attribution_and_history(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn("functionrequestAttributionHTML(r)", compact)
        self.assertIn('"Enteredby"', compact)
        self.assertIn("Lastupdatedby", compact)
        self.assertIn("requestAttributionHTML(r)", compact)
        self.assertIn("inmate.profileHistory", compact)
        self.assertIn("obj.createdBy=displayName()", compact)
        self.assertIn("Recorded by", self.html)
        self.assertIn('esc(x.by || "Name not provided")', self.html)

    def test_profile_review_levels_and_request_activity_are_available(self):
        compact = re.sub(r"\s+", "", self.html)
        for level in ('value="routine"', 'value="review"', 'value="high"'):
            self.assertIn(level, compact)
        self.assertIn('functioninmateRiskLevel(i)', compact)
        self.assertIn('class="risk-row', compact)
        self.assertIn('i.riskLevel=i.highRisk?"high":"routine"', compact)
        self.assertIn('riskLevelAtTime:inmateRiskLevel(requestInmate)', compact)
        self.assertIn("functionrequestHistoryHTML(r)", compact)
        self.assertIn('itemName:itemName(x.itemId)', compact)
        self.assertIn('commentList("request",r.id)', compact)
        self.assertIn('issue.voidedAt||issue.voidDate||issue.issuedAt||""', compact)
        self.assertIn('title: "Request comment"', self.html)
        self.assertIn('title: "Issue voided"', self.html)

    def test_fixup_advances_all_id_sequences_from_existing_records(self):
        compact = re.sub(r"\s+", "", self.html)
        for source in (
            'inmate:{collection:"inmates",prefix:"i"}',
            'request:{collection:"requests",prefix:"R"}',
            'issue:{collection:"issues",prefix:"I"}',
            'txn:{collection:"txns",prefix:"T"}',
            'item:{collection:"items",prefix:"item"}',
            'ri:{collection:"requestItems",prefix:"RI"}',
            'reminder:{collection:"reminders",prefix:"RM"}',
            'inventoryCheck:{collection:"inventoryChecks",prefix:"IC"}',
            'message:{collection:"messages",prefix:"M"}',
            'comment:{collection:"comments",prefix:"C"}',
            'feedback:{collection:"feedback",prefix:"F"}',
        ):
            self.assertIn(source, compact)
        self.assertIn(
            'Math.max(typeofcurrent==="number"&&isFinite(current)?current:1000,maxId,)',
            compact,
        )

    def test_backup_counts_and_checks_every_exported_collection(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn(
            "Object.keys(o).forEach(function(key){if(Array.isArray(o[key]))o._backup[key]=o[key].length;});",
            compact,
        )
        self.assertIn(
            'typeofb[key]==="number"&&(!Array.isArray(data[key])||b[key]!==data[key].length)',
            compact,
        )

    def test_routine_backups_are_host_side_and_json_export_is_explicit(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('fetch("/api/backups",{method:"POST"', compact)
        self.assertIn('id="backup">BACKUPTOHOST', compact)
        self.assertIn('id="jsonExport">DOWNLOADJSONEXPORT', compact)
        self.assertNotIn("functionautoBackup(){", compact)
        self.assertIn("awaitcreateHostBackup()", compact)
        self.assertIn("d.settings.targetStock=d.settings.targetStock||{}", compact)
        self.assertIn('data-target-key="', compact)
        self.assertIn("Unitstotarget", compact)

    def test_work_queue_record_links_are_searchable_and_require_a_match(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('id="msgRequestLink"list="msgRequestOptions"', compact)
        self.assertIn('id="msgInmateLink"list="msgInmateOptions"', compact)
        self.assertIn('id="msgRequestOptions"></datalist>', compact)
        self.assertIn('id="msgInmateOptions"></datalist>', compact)
        self.assertRegex(
            self.html,
            r'r\.id\s*\+\s*" · "\s*\+\s*\(i\s*\?\s*i\.first\s*\+\s*" "\s*\+\s*i\.last',
        )
        self.assertRegex(
            self.html,
            r'i\.first\s*\+\s*" "\s*\+\s*i\.last\s*\+\s*" · "\s*\+\s*i\.mdoc\s*\+\s*" · "\s*\+\s*i\.id',
        )
        self.assertIn('dataListRecordId("msgRequestLink","msgRequestOptions")', compact)
        self.assertIn('dataListRecordId("msgInmateLink","msgInmateOptions")', compact)
        self.assertIn('if(requestSearch&&!rid)', compact)
        self.assertIn('if(inmateSearch&&!iid)', compact)

    def test_comments_and_work_queue_have_a_defined_datetime_formatter(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn("functionfmtDateTime(value){", compact)
        self.assertIn("date.toLocaleString()", compact)
        self.assertIn("esc(fmtDateTime(c.at))", compact)
        self.assertIn("esc(fmtDateTime(m.created||m.at))", compact)

    def test_messages_support_handoffs_updates_and_record_links(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('id="msgText"', compact)
        self.assertIn('id="msgType"', compact)
        self.assertIn('Postedby:', compact)
        self.assertIn('id="msgRequestLink"', compact)
        self.assertIn('id="msgInmateLink"', compact)
        self.assertIn('commentsHTML("message",m.id,true)', compact)
        self.assertIn('<detailsclass="card"><summary', compact)
        self.assertIn('buttonLabel=conversation?"POSTUPDATE":"ADDCOMMENT"', compact)
        self.assertNotIn('id="msgSubject"', compact)
        self.assertNotIn('id="msgPriority"', compact)
        self.assertNotIn('id="msgCategory"', compact)
        self.assertNotIn("assignedTo", compact)
        self.assertNotIn("window.resolveMessage", compact)

    def test_messages_can_be_completed_deleted_and_shown_on_linked_records(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('id="msgFilter"', compact)
        self.assertIn('value="completed">Completedarchive</option>', compact)
        self.assertIn('value="cleanup">90+daysold</option>', compact)
        self.assertIn('data-message-action="status"', compact)
        self.assertIn('data-message-status="in_progress"', compact)
        self.assertIn('data-message-action="delete"', compact)
        self.assertIn('"/api/messages/status"', compact)
        self.assertIn('"/api/messages/delete"', compact)
        self.assertIn('linkedMessagesHTML("request",id)', compact)
        self.assertIn('linkedMessagesHTML("inmate",id)', compact)
        self.assertIn('commentsHTML("message",message.id,true)', compact)

    def test_old_handoffs_have_review_reminder_and_manual_cleanup_only(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn("functionmessageIsOlderThan90Days(message)", compact)
        self.assertIn('id="handoffCleanupNotice"', compact)
        self.assertIn("90-daycleanupreminder:", compact)
        self.assertIn("Nothingisdeletedautomatically.", compact)
        self.assertIn('id="reviewOldHandoffs"', compact)
        self.assertIn('id:"oldMessages"', compact)

    def test_work_item_post_falls_back_for_servers_without_message_endpoint(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('if(r.status===404)returnpostViaState(3);', compact)
        self.assertIn('if(r.status===409&&retries>0)returnpostViaState(retries-1);', compact)
        self.assertIn('fetch("/api/state",{cache:"no-store"})', compact)

    def test_request_creation_uses_atomic_server_endpoint(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('fetch("/api/requests",{', compact)
        self.assertIn("submissionId:submissionId", compact)
        self.assertIn("requestSaving=true", compact)

    def test_request_issue_stock_override_is_explicit_and_audited(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('id="issueStockOverride"', compact)
        self.assertIn('id="outStockOverride"', compact)
        self.assertIn("(!stockOverride&&q>getInventory(it.id,ri.size))", compact)
        self.assertIn("(!stockOverride&&q2>getInventory(r.itemId,r.size))", compact)
        self.assertIn('stockoverrideused', compact.lower())
        self.assertIn("functionstockForm(adjust,preferredItemId,preferredSize)", compact)
        self.assertIn('type:adjust?"Adjustment":"StockReceived"', compact)

    def test_failed_async_state_save_restores_the_pre_change_state(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn("functionsave(rollbackState)", compact)
        self.assertIn("if(rollbackState){db=JSON.parse(rollbackState);db.rev=serverRev;renderAll();", compact)
        self.assertIn('if(saveBusy){toast("Waitforthecurrentsavetofinish,thentryagain.",true);returnfalse;}', compact)
        self.assertGreaterEqual(
            compact.count("if(messageSaving||requestSaving||feedbackSaving||saveBusy){"),
            2,
        )

    def test_html_has_one_real_body_and_no_duplicate_ids(self):
        class Structure(HTMLParser):
            def __init__(self):
                super().__init__()
                self.body_starts = 0
                self.body_ends = 0
                self.ids = []

            def handle_starttag(self, tag, attrs):
                if tag == "body":
                    self.body_starts += 1
                self.ids.extend(value for name, value in attrs if name == "id")

            def handle_endtag(self, tag):
                if tag == "body":
                    self.body_ends += 1

        structure = Structure()
        structure.feed(self.html)
        self.assertEqual(structure.body_starts, 1)
        self.assertEqual(structure.body_ends, 1)
        self.assertEqual(len(structure.ids), len(set(structure.ids)))

    def test_client_server_and_service_worker_versions_match(self):
        with open(os.path.join(HERE, "sw.js"), "r", encoding="utf-8") as f:
            worker = f.read()
        self.assertIn('var APP_VERSION = "' + srv.APP_VERSION + '"', self.html)
        self.assertIn("state-issue-shell-v" + srv.APP_VERSION, worker)

    def test_departed_archive_keeps_snapshots_and_groups_by_departure_month(self):
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn('buttondata-t="departed">DepartedArchive</button>', compact)
        self.assertIn('<sectionid="departed">', compact)
        self.assertIn("functionrenderDeparted(){", compact)
        self.assertIn('varleftDate=$("leftDate").value;', compact)
        self.assertIn("archiveInmateData(db,db.inmates[idx],leftDate)", compact)
        for collection in (
            "requests",
            "requestItems",
            "issues",
            "txns",
            "reminders",
            "comments",
            "messages",
            "feedback",
        ):
            self.assertIn(collection + ":cloneRecords(", compact)
        self.assertIn('entry.leftDate.slice(0,7)', compact)
        self.assertIn('esc(JSON.stringify(entry,null,2))', compact)
        self.assertNotIn("purgeInmateData(d,a.id)", compact)
        self.assertNotIn("deleted.archive", compact)

    def test_readme_changelog_has_a_real_blank_line(self):
        with open(os.path.join(HERE, "README.txt"), "r", encoding="utf-8") as f:
            readme = f.read()
        self.assertNotIn("\\nWHAT'S NEW", readme)

if __name__ == "__main__":
    r = unittest.main(exit=False, verbosity=1)
    sys.exit(0 if r.result.wasSuccessful() else 1)
