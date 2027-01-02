"""Tests with invented templates; no Synology text is stored here."""
import contextlib
import io
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dsm_mail_styler as s  # noqa: E402

STOCK = """[DiskSad]
Category: Storage
Level: NOTIFICATION_ERROR
Title: A disk is sad
Subject: Disk %DISK_ID% on %HOSTNAME% is sad

Disk %DISK_ID% on %HOSTNAME% is sad & needs help. Go to <b>Here</b> > <b>There</b>.

Task name: %TASK%
Start time: %START_TIME%

%DISK_INFO%

From %HOSTNAME%


[HookMail]
Category: System
Level: NOTIFICATION_WARN
Subject: Hook on %HOSTNAME%

Something happened.

[FullPage]
Category: System
Subject: Page

<html><body>Hi</body></html>

[disk_health_monthly_report]
Category: Storage
Level: NOTIFICATION_WARN
Title: Monthly report
Subject: Report - %STATUS%

Intro.<br>
<br>
%CONTENT%<br>
<br>
From %HOSTNAME%
"""
LOG = "".join("2026-12-%02dT01:00:00+01:00 nas x[1]: a.cpp:1 SYSNOTIFY: [%s] was sent to %s\n" % x for x in [
    (1, "DiskSad", "desktop,mail"), (2, "DiskSad", "desktop,mail,webhook"), (3, "DiskSad", "desktop"),
    (4, "HookMail", "desktop,mail,webhook"), (5, "HookMail", "mail"), (6, "FullPage", "mail")])
HAND = "[HookMail]\r\nSubject: mine\r\nkeep \xe9 this\r\n"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        p = lambda *a: os.path.join(self.dir, *a)
        os.makedirs(p("texts", "enu"))
        os.makedirs(p("etc"))
        for name, text in ((p("texts", "enu", "mails"), STOCK), (p("log"), LOG)):
            with open(name, "w") as f:
                f.write(text)
        con = sqlite3.connect(p("rules"))
        con.executescript(
            "CREATE TABLE tag(tag_id,tag);CREATE TABLE target(target_id,type);"
            "CREATE TABLE template_rule(template_id,tag_id,enabled);CREATE TABLE profile_v2(template_id,target_id);"
            "INSERT INTO tag VALUES(1,'DiskSad'),(2,'HookMail'),(3,'FullPage'),(4,'disk_health_monthly_report');"
            "INSERT INTO target VALUES(1,'mail'),(2,'webhook');INSERT INTO profile_v2 VALUES(4,1),(5,2);"
            "INSERT INTO template_rule VALUES(4,1,1),(4,2,1),(4,3,1),(4,4,1),(5,1,0),(5,2,1);")
        con.commit()
        con.close()
        self.file = p("etc", "mails")
        real = s.load_stock
        for target, value in (("load_stock", lambda lang: real(lang, p("texts"), p("none"))),
                              ("channels", lambda f=s.channels: f(p("rules")))):
            m = mock.patch.object(s, target, value)
            m.start()
            self.addCleanup(m.stop)

    def run_cli(self, *args, answers=None):
        out = io.StringIO()
        full = [args[0], "--file", self.file, "--log", os.path.join(self.dir, "log"), "--days", "36500",
                "--lang", "enu", "--config", os.path.join(self.dir, "none.json"),
                "--backup-dir", os.path.join(self.dir, "backups")] + list(args[1:])
        replies = iter(answers or [])
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("builtins.input", lambda q: next(replies)):
            code = s.main(full)
        return code, out.getvalue()

    def data(self):
        return s.read_bytes(self.file)

    def write(self, text):
        with open(self.file, "wb") as f:
            f.write(text.encode("latin-1"))


class Files(Base):
    def test_apply_and_undo_without_existing_file(self):
        code, out = self.run_cli("apply", "DiskSad", "--yes")
        self.assertEqual(code, 0, out)
        self.assertIn(s.MARK.encode(), self.data())
        self.assertEqual(self.run_cli("undo", "--yes")[0], 0)
        self.assertIsNone(self.data())

    def test_other_sections_stay_byte_for_byte(self):
        self.write(HAND)
        before = self.data()
        self.run_cli("apply", "DiskSad", "--yes")
        self.assertTrue(self.data().startswith(before))
        self.run_cli("undo", "--yes")
        self.assertEqual(self.data(), before)

    def test_undo_steps_back_one_change_at_a_time(self):
        self.write(HAND)
        states = [self.data()]
        for tag in ("DiskSad", "disk_health_monthly_report"):
            self.run_cli("apply", tag, "--yes")
            states.append(self.data())
        self.run_cli("remove", "DiskSad", "--yes")
        for expected in reversed(states):
            self.assertEqual(self.run_cli("undo", "--yes")[0], 0)
            self.assertEqual(self.data(), expected)
        self.assertEqual(self.run_cli("undo", "--yes")[0], 1)

    def test_undo_refuses_when_file_was_edited_since(self):
        self.run_cli("apply", "DiskSad", "--yes")
        with open(self.file, "ab") as f:
            f.write(b"\n[Later]\nSubject: x\ny\n")
        edited = self.data()
        code, out = self.run_cli("undo", "--yes")
        self.assertEqual((code, self.data()), (1, edited), out)
        self.assertEqual(self.run_cli("undo", "--yes", "--force")[0], 0)
        self.assertIsNone(self.data())
        kept = [b for b in s.Backups(os.path.join(self.dir, "backups")).all() if b["action"] == "pre-undo"]
        self.assertEqual(kept[0]["before"], s.digest(edited))

    def test_damaged_backup_is_not_restored(self):
        self.write(HAND)
        self.run_cli("apply", "DiskSad", "--yes")
        now = self.data()
        store = s.Backups(os.path.join(self.dir, "backups"))
        with open(os.path.join(store.folder, store.all()[0]["id"], "mails"), "ab") as f:
            f.write(b"x")
        self.assertEqual(self.run_cli("undo", "--yes")[0], 1)
        self.assertEqual(self.data(), now)

    def test_restores_when_dsm_reads_something_else(self):
        self.write(HAND)
        before = self.data()
        with mock.patch.object(s, "CUSTOM_FILE", self.file), mock.patch.object(s, "dsm_reads", lambda t: ""), \
                mock.patch("os.geteuid", lambda: 0), mock.patch("os.chown"):
            code, out = self.run_cli("apply", "DiskSad", "--yes")
        self.assertEqual((code, self.data()), (1, before), out)

    def failing_check(self, error):
        self.write(HAND)

        def fail(tag):
            raise error

        with mock.patch.object(s, "CUSTOM_FILE", self.file), mock.patch.object(s, "dsm_reads", fail), \
                mock.patch("os.geteuid", lambda: 0), mock.patch("os.chown"):
            return self.run_cli("apply", "DiskSad", "--yes")

    def test_restores_when_the_check_times_out(self):
        code, out = self.failing_check(s.subprocess.TimeoutExpired("synowebapi", 30))
        self.assertEqual((code, self.data()), (1, HAND.encode("latin-1")), out)
        self.assertTrue(s.Backups(os.path.join(self.dir, "backups")).all()[0]["undone"])

    def test_restores_when_the_check_is_interrupted(self):
        code, out = self.failing_check(KeyboardInterrupt())
        self.assertEqual((code, self.data()), (130, HAND.encode("latin-1")), out)

    def test_preview_blocks_scripts(self):
        page = os.path.join(self.dir, "preview.html")
        self.run_cli("preview", "DiskSad", "-o", page)
        with open(page) as f:
            self.assertIn("default-src 'none'", f.read())

    def test_preview_cannot_redirect_or_send_forms(self):
        page = os.path.join(self.dir, "preview.html")
        bad = '<META http-equiv="refresh" content="0;url=https://example.com/">'
        with mock.patch.object(s.Nas, "style", lambda nas, tag: ("Subject", bad)):
            self.run_cli("preview", "DiskSad", "-o", page)
        with open(page) as f:
            text = f.read()
        self.assertNotIn("<META http-equiv", text)
        self.assertIn("&lt;META", text)
        self.assertIn("form-action 'none'", text)

    def test_acl_writers(self):
        acl = "".join("\t [%d] %s:fd-- (level:0)\n" % x for x in enumerate([
            "user:guest:deny:rwxpdDaARWcCo", "group:administrators:allow:rwxpdDaARWc--",
            "user::allow:rwxpdDaARWc--", "owner::allow:rwxpdDaARWcCo", "user:boss:allow:rwxpdDaARWc--",
            "everyone::allow:r-x---a-R-c--", "user:kid:allow:rwxpdDaARWc--", "group:users:allow:rwxp-DaARWc--"]))
        tool = os.path.join(self.dir, "acltool")
        with open(os.path.join(self.dir, "acl"), "w") as f:
            f.write(acl)
        with open(tool, "w") as f:
            f.write('#!/bin/sh\ncat "%s/acl"\n' % self.dir)
        os.chmod(tool, 0o755)
        with mock.patch.object(s, "ACLTOOL", tool), mock.patch.object(s, "is_admin", lambda n: n == "boss"):
            self.assertEqual(s.acl_writers(self.dir), ["user:kid", "group:users"])
        # The installer has the same rule in shell.
        with open(os.path.join(os.path.dirname(s.__file__), "install.sh")) as f:
            function = re.search(r"(?ms)^acl_writers\(\) \{.*?^\}", f.read()).group(0)
        script = ('ACLTOOL="%s"\nid() { [ "$2" = boss ] && echo users administrators || echo users; }\n'
                  '%s\nacl_writers .\n' % (tool, function))
        out = s.subprocess.run(["sh", "-c", script], stdout=s.subprocess.PIPE).stdout.decode()
        self.assertEqual(out.split(), ["user:kid", "group:users"])

    def test_mode_is_kept(self):
        self.write(HAND)
        os.chmod(self.file, 0o640)
        self.run_cli("apply", "DiskSad", "--yes")
        self.assertEqual(os.stat(self.file).st_mode & 0o777, 0o640)

    def test_apply_twice_changes_nothing(self):
        self.run_cli("apply", "DiskSad", "--yes")
        first = self.data()
        self.assertIn("Nothing to change", self.run_cli("apply", "DiskSad", "--yes")[1])
        self.assertEqual(self.data(), first)


class CommandLine(unittest.TestCase):
    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                code = s.main(list(args))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_no_command_prints_header_and_help(self):
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("DSM Mail Styler v" + s.VERSION))
        self.assertEqual(out, self.run_main("--help")[1])
        for command in s.COMMANDS:
            self.assertRegex(out, r"(?m)^ +%s " % command)

    def test_version_is_only_the_number(self):
        self.assertEqual(self.run_main("--version"), (0, s.VERSION + "\n"))


class Choice(Base):
    def test_counts_only_mail(self):
        self.assertEqual(s.count_mails(LOG.splitlines(), "2026-01-01")["DiskSad"], (2, "2026-12-02"))
        self.assertEqual(s.count_mails(LOG.splitlines(), "2026-12-02")["DiskSad"][0], 1)

    def test_unlogged_mail_is_listed_once(self):
        tag = "disk_health_monthly_report"
        self.assertEqual(self.run_cli("list")[1].count(tag), 1)
        with open(os.path.join(self.dir, "log"), "a") as f:
            f.write("".join("2026-12-%02dT01:00:00+01:00 nas x[1]: a.cpp:1 SYSNOTIFY: [%s] was sent to mail\n"
                            % (d, tag) for d in (7, 8)))
        self.assertEqual(self.run_cli("list")[1].count(tag), 1)

    def test_webhook_mail_is_left_alone(self):
        self.assertIn("webhook", self.run_cli("apply", "HookMail", "--yes")[1])
        self.assertIsNone(self.data())
        self.run_cli("apply", "HookMail", "--yes", "--include-webhook")
        self.assertIn(b"[HookMail]", self.data())

    def test_unknown_channels_count_as_webhook(self):
        with mock.patch.object(s, "channels", lambda: None):
            self.run_cli("apply", "DiskSad", "--yes")
        self.assertIsNone(self.data())

    def test_hand_edited_mail_needs_overwrite(self):
        self.write(HAND)
        before = self.data()
        self.run_cli("apply", "HookMail", "--yes", "--include-webhook")
        self.assertEqual(self.data(), before)

    def test_offer_asks_per_mail(self):
        code, out = self.run_cli("apply", answers=["n", "y", "y"])
        self.assertEqual(code, 0, out)
        tags = [t for t, _ in s.split_sections(self.data().decode())[1]]
        self.assertEqual(tags, ["disk_health_monthly_report"])

    def test_final_no_changes_nothing(self):
        self.run_cli("apply", answers=["a", "n"])
        self.assertIsNone(self.data())
        self.assertFalse(os.path.exists(os.path.join(self.dir, "backups")))

    def test_test_mail_refuses_webhook(self):
        with mock.patch("subprocess.run") as run:
            self.assertEqual(self.run_cli("test", "HookMail", "--yes")[0], 1)
            run.assert_not_called()


class Output(unittest.TestCase):
    BODY = ("A task ran.\n\nTask: %TASK_ID%\nStatus: %EXIT_CODE%\nStandard output/error:\n%OUTPUT%"
            "\n\nFrom %HOSTNAME%")

    def mail(self, body, hostname="nas"):
        tpl = s.Template("TaskSchedulerResult", "", {"Subject": "Done"}, body)
        opts = s.argparse.Namespace(header_color="#123456", logo="x", url="", footer="the footer",
                                    hostname=hostname)
        return s.style(tpl, tpl, opts)[1]

    def test_output_is_last_and_nothing_follows(self):
        for n in range(1, 64):
            out = self.mail(self.BODY, "h" * n)
            self.assertTrue(out.endswith("Standard output/error:<br>%OUTPUT%"))
            self.assertNotIn("the footer", out)
            self.assertTrue(s.balanced(out + s.CLOSERS))

    def test_long_output_leaves_the_markup_whole(self):
        head = self.mail(self.BODY)[:-len("%OUTPUT%")]
        value = "<pre><BR>" + "word<BR>" * 2000 + "</pre>"
        mail = s.VAR.sub("v" * 60, head.replace("%HOSTNAME%", "nas")) + value
        for at in s.split_points(len(mail)):
            if at < len(mail) - len(value) + len("<pre><BR>"):
                self.assertFalse(mail[at - 2:at + 2].strip())

    def test_output_in_the_middle_is_refused(self):
        with self.assertRaises(s.StyleError):
            self.mail("Start\n\n%OUTPUT%\n\nAnd more text follows here.")


class Layout(Base):
    def styled(self, tag="DiskSad"):
        self.run_cli("apply", tag, "--yes", "--url", "https://nas.example.com")
        return dict(s.split_sections(self.data().decode())[1])[tag]

    def test_content(self):
        text = self.styled()
        self.assertEqual(len(text.strip().split("\n")), 3)
        for part in ("sad &amp; needs", "</b> &gt; <b>", "launchApp=SYNO.SDS.StorageManager.Instance", ">Task name<"):
            self.assertIn(part, re.sub(" +", " ", text))
        self.assertNotIn("From %HOSTNAME%", text)
        self.assertTrue(text.isascii())

    def test_blank_line_with_hard_spaces(self):
        tpl = s.parse_stock("[X]\nSubject: a\n\xa0 \xa0 \nBody text.\n", "")
        self.assertEqual((tpl.fields["Subject"], tpl.body), ("a", "Body text."))

    def test_full_page_is_refused(self):
        self.assertIn("full HTML page", self.run_cli("apply", "FullPage", "--yes")[1])
        self.assertIsNone(self.data())

    def test_splits_fall_on_spaces_for_every_length(self):
        host = s.socket.gethostname()
        text = self.styled().split("\n")[2]
        for n in range(0, 201, 7):
            full = s.VAR.sub(lambda m: "x" * min(n, s.value_range(m.group(0).strip("%"), host)[1])
                             if m.group(0) != "%HOSTNAME%" else host, text)
            self.assertGreater(len(full), s.FIRST_SPLIT)
            for at in s.split_points(len(full)):
                self.assertEqual(full[at - 2:at + 2].strip(), "", (n, at))

    def test_padding_adds_only_spaces(self):
        text = "<table><tr><td>" + "word <b>bold</b>. " * 200 + "</td></tr></table>"
        padded = s.pad(text, "nas")
        self.assertEqual(re.sub(r"\s+", "", padded), re.sub(r"\s+", "", text))
        self.assertNotRegex(padded, r"</b>\s+\.")
        s.check_splits(padded, "nas")

    def test_unsplittable_text_is_refused(self):
        with self.assertRaises(s.StyleError):
            s.pad("<div>" + "x" * 1200 + "</div>", "nas")

    def test_every_hostname_length_works(self):
        for n in range(1, 64):
            with mock.patch("socket.gethostname", lambda: "n" * n):
                code, out = self.run_cli("apply", "DiskSad", "--yes", "--url", "https://nas.example.com")
            self.assertNotIn("skip", out, n)

    def test_values_that_vary_too_much_are_refused(self):
        with self.assertRaises(s.StyleError):
            s.pad("<div>" + "%CONTENT% word " * 40 + "</div>", "nas")

    def test_bad_settings(self):
        for a in (["--url", 'https://x"><b'], ["--header-color", "red;x"]):
            self.assertEqual(self.run_cli("apply", "DiskSad", "--yes", *a)[0], 1)
        self.assertIsNone(self.data())


if __name__ == "__main__":
    unittest.main()
