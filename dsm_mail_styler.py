#!/usr/bin/env python3
#------------------------------------------------------------------------------
# DSM Mail Styler
# Style the notification mails that a Synology NAS really sends.
#
# Usage, on the NAS as root: dsm_mail_styler.py COMMAND [OPTIONS]
#   list      show which mails were sent, and how often
#   preview   write an HTML preview, change nothing
#   apply     offer the frequent mails, back up and install
#   undo      undo the last change, or restore a backup
#   remove    return single mails to the DSM default
#   test      send one test notification
#   backups   list the backups
#
# Without a command it prints the help. Settings can go in config.json next to
# this script. Needs Python 3.8 or newer, no packages. Details: README.md
#------------------------------------------------------------------------------
import sys

# This runs as root: never import modules from the script's own folder.
if __name__ == "__main__" and not sys.flags.isolated:
    del sys.path[0]

import argparse
import collections
import datetime as dt
import glob
import hashlib
import html
import json
import lzma
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
from html.parser import HTMLParser

VERSION = "0.1.4"
BANNER = "DSM Mail Styler v%s\n" % VERSION
MARK = "data-dsm-mail-styler"
HERE = os.path.dirname(os.path.abspath(__file__))

CUSTOM_FILE = "/usr/syno/etc/notification/mails"
RULES_DB = "/usr/syno/etc/notification/notification_filter.settings.db"
LOG_GLOB = "/var/log/sysnotify.log*"
DSM_TEXTS = "/var/cache/texts/dsm"
PKG_TEXTS = "/usr/local/share/notification"
SYNOINFO = "/etc/synoinfo.conf"
WEBAPI = "/usr/syno/bin/synowebapi"
NOTIFY = "/usr/syno/bin/synonotify"
ACLTOOL = "/usr/syno/bin/synoacltool"

# DSM joins a template into one line and splits it after 998 characters, then
# every 997. A split inside a word or a tag damages the mail, so runs of spaces
# are placed where the splits fall.
FIRST_SPLIT, NEXT_SPLIT = 998, 997

# Mails that DSM sends without writing them to sysnotify.log.
UNLOGGED = ["disk_health_monthly_report", "TaskSchedulerResult"]

LEVELS = {"ERROR": ("#c62828", "Error"), "WARN": ("#b45309", "Warning"),
          "INFO": ("#1f6feb", "Information")}
LABELS = {"disk_health_monthly_report": ("#1f6feb", "Monthly report")}

# The script output of a task has no length limit, so nothing may follow it:
# DSM would split that markup anywhere. The mail ends with the output and these
# tags stay open; mail programs close them.
OUTPUT = "%OUTPUT%"
CLOSERS = "</td></tr></table></td></tr></table>"
# How DSM starts the output; no split may fall inside.
OUTPUT_START = len("<pre><BR>")

APPS = {"security": ("Open Security Advisor", "SYNO.SDS.SecurityScan.Instance"),
        "storage": ("Open Storage Manager", "SYNO.SDS.StorageManager.Instance"),
        "backup": ("Open Hyper Backup", "SYNO.SDS.Backup.Application"),
        "packages": ("Open Package Center", "SYNO.SDS.PkgManApp.Instance"),
        "control": ("Open Control Panel", "SYNO.SDS.AdminCenter.Application")}
APP_BY_TAG = [(r"^(SecurityScanPackage|PkgMgr)", "packages"),
              (r"^(DSMUpdate|DSMAutoUpdate|SecurityScanDSM)|DiskNotSupported$", "control")]
APP_BY_CATEGORY = {"Security Advisor": "security", "Storage": "storage",
                   "Hyper Backup": "backup", "Package Center": "packages"}

VAR = re.compile(r"%[A-Za-z0-9_]+%")
# Longest value, in characters, that the padding allows for.
MAX_VALUE = {"CONTENT": 300, "DISK_INFO": 200, "LINK": 150}
BLOCK = {"table", "tr", "td", "div", "p", "ol", "ul", "li", "br"}
VOID = {"br", "img", "hr"}


class StyleError(Exception):
    """This template cannot be styled safely."""


class Stop(Exception):
    """Stop with a message for the user."""


# ---------------------------------------------------------------- templates

Template = collections.namedtuple("Template", "tag package fields body")


def read_text(path):
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        return f.read()


def split_sections(text):
    """Return (preamble, [(tag, raw section)]); joined they equal the input."""
    parts = re.split(r"(?m)^(?=\[[A-Za-z0-9_]+\]\r?$)", text)
    pre = "" if parts and parts[0].startswith("[") else parts.pop(0)
    return pre, [(re.match(r"\[(\w+)\]", p).group(1), p) for p in parts]


def parse_stock(raw, package):
    raw = re.sub(r"(?m)^[ \t\xa0]+$", "", raw.replace("\r", ""))
    head, _, body = raw.partition("\n\n")
    fields = dict(re.findall(r"(?m)^([A-Za-z]+):[ \t]*(.*?)[ \t]*$", head))
    return Template(re.match(r"\[(\w+)\]", raw).group(1), package, fields, body.strip())


def load_stock(lang, dsm=DSM_TEXTS, packages=PKG_TEXTS):
    files = [("", os.path.join(dsm, lang, "mails"))]
    for path in sorted(glob.glob(os.path.join(packages, "*", lang, "mails"))):
        name = path.split(os.sep)[-3]
        if name != "dsm":
            files.append((name, path))
    out = {}
    for package, path in files:
        if os.path.isfile(path):
            for tag, raw in split_sections(read_text(path))[1]:
                out.setdefault(tag, parse_stock(raw, package))
    return out


def mail_language():
    try:
        m = re.search(r'(?m)^maillang="?(\w+)', read_text(SYNOINFO))
        return m.group(1) if m else "enu"
    except OSError:
        return "enu"


# ---------------------------------------------------------------- rendering

class Checker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.bad = [], []

    def handle_starttag(self, tag, attrs):
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack or self.stack.pop() != tag:
            self.bad.append(tag)


def balanced(text):
    c = Checker()
    c.feed(text)
    c.close()
    return not c.stack and not c.bad


def tidy(text):
    """Escape loose & and > and drop attributes that do nothing in a mail."""
    text = re.sub(r"&(?!#?\w+;)", "&amp;", text)
    text = re.sub(r"(?<=\s)>(?=\s)", "&gt;", text)
    return re.sub(r' (?:target|rel)=(?:"[^"]*"|[^\s>]+)', "", text)


def paragraphs(body):
    if re.search(r"<(html|head|body|style|link|script)\b", body, re.I):
        raise StyleError("the original is already a full HTML page")
    body = re.sub(r"<br\s*/?>[ \t]*\n?", "\n", body, flags=re.I)
    paras = [p.strip() for p in re.split(r"\n[ \t]*\n", body.strip()) if p.strip()]
    last = paras[-1] if paras else ""
    # "From %HOSTNAME%": header and footer say this already.
    if len(paras) > 1 and "%HOSTNAME%" in last and len(last.split()) <= 5 \
            and last[-1] not in ".!?\u3002":
        paras.pop()
    if not all(balanced(p) for p in paras):
        paras = ["\n".join(paras)]
    return paras


def render_paragraph(p):
    lines = [x.strip() for x in p.split("\n") if x.strip()]
    pairs = [re.match(r"([^:%<>]{2,40}): +(.*%\w+%.*)$", x) for x in lines]
    if len(lines) > 1 and all(pairs):
        rows = "".join(
            '<tr><td style="padding:7px 16px 7px 0;color:#52606d;vertical-align:top">%s</td>'
            '<td style="padding:7px 0">%s</td></tr>' % (tidy(m.group(1)), tidy(m.group(2)))
            for m in pairs)
        return '<table cellspacing="0" style="font-size:14px;margin:0 0 14px">%s</table>' % rows
    text = tidy("<br>".join(lines))
    text = re.sub(r"<br>(?=</?(?:ol|ul|li|div|p)\b)", "", text)
    text = re.sub(r"(</?(?:ol|ul|li|div|p)\b[^>]*>)<br>", r"\1", text)
    return '<div style="margin:0 0 14px">%s</div>' % text


def button(tag, category, url):
    if not url:
        return ""
    key = next((k for rx, k in APP_BY_TAG if re.search(rx, tag)), APP_BY_CATEGORY.get(category))
    if not key:
        return ""
    name, app = APPS[key]
    return ('<tr><td style="padding:4px 24px 24px"><a href="%s/?launchApp=%s" style="'
            'display:inline-block;padding:12px 22px;background:#1f6feb;border-radius:6px;'
            'font-size:15px;font-weight:bold;color:#fff;text-decoration:none">%s</a></td></tr>'
            % (html.escape(url.rstrip("/")), app, name))


def card(tpl, english, opts):
    level = english.fields.get("Level", "").rsplit("_", 1)[-1]
    color, label = LABELS.get(tpl.tag) or LEVELS.get(level, LEVELS["INFO"])
    title = tpl.fields.get("Title") or tpl.fields.get("Subject") or tpl.tag
    paras = paragraphs(tpl.body)
    if not paras:
        raise StyleError("the original has no text")
    output = None
    if paras[-1].endswith(OUTPUT):
        lines = paras.pop()[:-len(OUTPUT)].rstrip().split("\n")
        output = lines.pop() if lines[-1].endswith((":", "\uff1a")) else ""
        if lines and lines != [""]:
            paras.append("\n".join(lines))
    if any(OUTPUT in p for p in paras):
        raise StyleError("its output is not at the end")
    footer = (
        '<tr><td style="background:#f6f8fa;border-top:1px solid #d8dee6;padding:14px 24px;'
        'font-size:12px;color:#52606d">%s</td></tr></table></td></tr></table>'
        % html.escape(opts.footer))
    if output is not None:
        footer = ('<tr><td style="padding:0 24px 16px;font-size:13px">%s<br>%s'
                  % (tidy(output), OUTPUT))
    out = (
        '<table %s="1" width="100%%" cellspacing="0" style="background:#eef1f5"><tr>'
        '<td align="center" style="padding:24px 12px"><table width="100%%" cellspacing="0" '
        'style="max-width:600px;background:#fff;border:1px solid #d8dee6;font-family:'
        "'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1f2933\">" % MARK
        + '<tr><td style="background:%s;padding:18px 24px;color:#fff;border-bottom:5px solid %s">'
          '<span style="font-size:28px;vertical-align:middle">%s</span><span style="font-size:20px;'
          'font-weight:bold;vertical-align:middle;padding-left:10px">%%HOSTNAME%%</span></td></tr>'
          % (opts.header_color, color, html.escape(opts.logo))
        + '<tr><td style="padding:24px 24px 8px"><div style="font-size:13px;color:#52606d">'
          '<b style="color:%s">%s</b> &middot; %s</div><div style="font-size:22px;font-weight:bold;'
          'padding-top:4px">%s</div></td></tr>'
          % (color, label, tidy(tpl.fields.get("Category", "DSM")), tidy(title))
        + '<tr><td style="padding:8px 24px 6px;font-size:15px;line-height:1.5">%s</td></tr>'
          % "".join(map(render_paragraph, paras))
        + button(tpl.tag, english.fields.get("Category", ""), opts.url)
        + footer)
    # The split was only measured with ASCII, so keep the template ASCII.
    out = "".join(c if ord(c) < 128 else "&#%d;" % ord(c) for c in out)
    missing = set(VAR.findall("\n".join(paras))) - set(VAR.findall(out))
    if missing or not balanced(out if output is None else out + CLOSERS):
        raise StyleError("its HTML cannot be rebuilt safely")
    return out


def value_range(name, hostname):
    if name == "OUTPUT":
        return OUTPUT_START, OUTPUT_START
    if name == "HOSTNAME":
        return len(hostname), len(hostname)
    if name in MAX_VALUE:
        return 0, MAX_VALUE[name]
    if "URL" in name:
        return 0, 150
    if name.endswith("LIST"):
        return 0, 200
    return 0, 60


def span(text, hostname):
    lo = hi = len(text)
    for m in VAR.finditer(text):
        a, b = value_range(m.group(0).strip("%"), hostname)
        lo += a - len(m.group(0))
        hi += b - len(m.group(0))
    return lo, hi


def chunks(text):
    """Cut where extra white space stays invisible; return (separator, chunk)."""
    out, cur, sep, after_block = [], "", "", True
    for token in re.findall(r"<[^>]+>|[^<\s]+|\s+", text):
        if token.isspace():
            if cur:
                out.append((sep, cur))
            cur, sep = "", " "
            continue
        block = False
        if token[0] == "<":
            block = re.match(r"</?(\w+)", token).group(1).lower() in BLOCK
        if cur and (block or after_block):
            out.append((sep, cur))
            cur, sep = "", ""
        cur += token
        after_block = block
    if cur:
        out.append((sep, cur))
    return out


def pad(text, hostname):
    """Place spaces so that every split of DSM falls on white space."""
    out, lo, hi, split = "", 0, 0, FIRST_SPLIT
    for sep, chunk in chunks(text):
        c_lo, c_hi = span(chunk, hostname)
        # Always true here: hi <= split - 3, so spaces can start before the split.
        while hi + len(sep) + c_hi > split - 3:
            if hi - lo + len(sep) + c_hi > NEXT_SPLIT - 15:
                raise StyleError("a part is too long, or its values vary too much in length")
            fill = split + 12 - lo
            out, lo, hi = out + " " * fill, lo + fill, hi + fill
            split += NEXT_SPLIT
        out, lo, hi = out + sep + chunk, lo + len(sep) + c_lo, hi + len(sep) + c_hi
    return out


def split_points(length):
    return range(FIRST_SPLIT, length, NEXT_SPLIT)


def check_splits(text, hostname):
    """Prove it: fill in shortest and longest values and look at each split."""
    for pick in (0, 1):
        filled = VAR.sub(
            lambda m: "x" * value_range(m.group(0).strip("%"), hostname)[pick], text)
        for at in split_points(len(filled)):
            if filled[at - 2:at + 2].strip():
                raise StyleError("a line split would damage it")


def style(tpl, english, opts):
    out = pad(card(tpl, english, opts), opts.hostname)
    check_splits(out, opts.hostname)
    subject = tpl.fields.get("Subject") or tpl.fields.get("Title")
    if not subject:
        raise StyleError("the original has no subject")
    return subject, out


# ---------------------------------------------------------------- what was sent

def read_log(pattern=LOG_GLOB):
    for path in sorted(glob.glob(pattern)):
        opener = lzma.open if path.endswith(".xz") else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                yield from f
        except (OSError, lzma.LZMAError, EOFError) as e:
            print("warning: cannot read %s: %s" % (path, e), file=sys.stderr)


def count_mails(lines, since):
    seen = {}
    for line in lines:
        m = re.match(r"(\d{4}-\d\d-\d\d)T.*SYSNOTIFY: \[(\w+)\] was sent to (.*)", line)
        if m and m.group(1) >= since and "mail" in re.split(r"[,\s]+", m.group(3)):
            n, last = seen.get(m.group(2), (0, ""))
            seen[m.group(2)] = (n + 1, max(last, m.group(1)))
    return seen


def channels(db=RULES_DB):
    """Map tag -> channel types that are switched on now; None if unknown."""
    if not os.path.isfile(db):
        return None
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        rows = con.execute(
            "SELECT g.tag, t.type FROM template_rule r JOIN tag g USING(tag_id) "
            "JOIN profile_v2 p ON p.template_id = r.template_id "
            "JOIN target t ON t.target_id = p.target_id WHERE r.enabled = 1").fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    out = collections.defaultdict(set)
    for tag, kind in rows:
        out[tag].add(kind)
    return dict(out)


# ---------------------------------------------------------------- the DSM file

def digest(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def write_atomic(path, data, mode=0o644):
    st = os.stat(path) if os.path.exists(path) else None
    fd, tmp = tempfile.mkstemp(prefix=".dsm-mail-styler-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, (st.st_mode & 0o7777) if st else mode)
        if st and os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def merge(text, new):
    """Replace or append sections; every other byte stays as it is."""
    pre, sections = split_sections(text)
    todo, out = dict(new), [pre]
    for tag, raw in sections:
        out.append(todo.pop(tag) + "\n" if tag in todo else raw)
    for raw in todo.values():
        if "".join(out) and not "".join(out).endswith("\n\n"):
            out.append("\n" if "".join(out).endswith("\n") else "\n\n")
        out.append(raw + "\n")
    return "".join(out)


def drop(text, tags):
    pre, sections = split_sections(text)
    return pre + "".join(raw for tag, raw in sections if tag not in tags)


class Backups:
    def __init__(self, folder):
        self.folder = folder

    def all(self):
        out = []
        for meta in sorted(glob.glob(os.path.join(self.folder, "*", "meta.json"))):
            with open(meta, encoding="utf-8") as f:
                out.append(dict(json.load(f), id=os.path.basename(os.path.dirname(meta))))
        return out

    def save(self, before, after, action, tags):
        base = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        folder = os.path.join(self.folder, base)
        os.makedirs(folder)
        if before is not None:
            write_atomic(os.path.join(folder, "mails"), before)
            if read_bytes(os.path.join(folder, "mails")) != before:
                raise Stop("The backup could not be verified. Nothing was changed.")
        self._meta(base, {"action": action, "tags": sorted(tags), "existed": before is not None,
                          "before": digest(before), "after": digest(after), "undone": False})
        return base

    def _meta(self, name, meta):
        write_atomic(os.path.join(self.folder, name, "meta.json"),
                     (json.dumps(meta, indent=2) + "\n").encode())

    def content(self, item):
        if not item["existed"]:
            return None
        data = read_bytes(os.path.join(self.folder, item["id"], "mails"))
        if digest(data) != item["before"]:
            raise Stop("Backup %s is damaged or incomplete. Nothing was changed." % item["id"])
        return data

    def mark_undone(self, item):
        meta = {k: v for k, v in item.items() if k != "id"}
        self._meta(item["id"], dict(meta, undone=True))


def put(path, data):
    if data is None:
        if os.path.exists(path):
            os.unlink(path)
    else:
        write_atomic(path, data)


def dsm_reads(tag):
    """What DSM itself returns for a tag; None when that cannot be checked."""
    if not os.access(WEBAPI, os.X_OK):
        return None
    run = subprocess.run(
        [WEBAPI, "--exec", "api=SYNO.Core.Notification.Advance.CustomizedData",
         "method=get", "version=1", 'tag="%s"' % tag],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    text = run.stdout.decode("utf-8", "replace")
    try:
        return json.loads(text[text.index("{"):])["data"]["content"]
    except (ValueError, KeyError, TypeError):
        return ""


def change(opts, new_text, action, tags, expect=None):
    """Back up, write, let DSM read it back; restore if that fails."""
    before = read_bytes(opts.file)
    after = new_text.encode("utf-8", "surrogateescape")
    if before == after:
        print("Nothing to change.")
        return
    store = Backups(opts.backup_dir)
    name = store.save(before, after, action, tags)
    print("Backup: %s" % os.path.join(opts.backup_dir, name))
    put(opts.file, after)
    checked = True
    try:
        for tag, content in (expect or {}).items():
            got = dsm_reads(tag) if opts.file == CUSTOM_FILE else None
            if got is None:
                checked = False
            elif got.strip() != content.strip():
                raise Stop("DSM did not read %s back as written. The old file is restored." % tag)
    except BaseException as e:
        put(opts.file, before)
        store.mark_undone(dict(next(b for b in store.all() if b["id"] == name)))
        if isinstance(e, Exception) and not isinstance(e, Stop):
            raise Stop("The check through DSM failed (%s). The old file is restored." % e)
        raise
    print("Written: %s%s" % (opts.file, "" if checked else " (not checked through DSM)"))
    print("Undo with: %s undo" % os.path.basename(sys.argv[0]))


# ---------------------------------------------------------------- safety

def acl_writers(path):
    """Who, besides root and administrators, a Synology ACL lets change path."""
    if not os.access(ACLTOOL, os.X_OK):
        return []
    run = subprocess.run([ACLTOOL, "-get", path], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, timeout=30)
    out = []
    for kind, name, perm in re.findall(r"\] (\w+):([^:\n]*):allow:([^:\n]*):",
                                       run.stdout.decode("utf-8", "replace")):
        # An entry without a name belongs to a deleted account.
        if not set(perm) & set("wpdDCo") or kind == "owner" or (kind, name) in (
                ("user", ""), ("user", "root"), ("group", "administrators")):
            continue
        if kind == "user" and is_admin(name):
            continue
        out.append("%s:%s" % (kind, name))
    return out


def is_admin(name):
    run = subprocess.run(["id", "-Gn", name], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    return "administrators" in run.stdout.decode("utf-8", "replace").split()


def unsafe(path):
    """The first of path and its folders that others than root may change, or None."""
    while os.path.dirname(path) != "/":
        st = os.stat(path)
        if (st.st_mode & stat.S_IWOTH or st.st_uid != 0
                or (st.st_mode & stat.S_IWGRP and st.st_gid != 0) or acl_writers(path)):
            return path
        path = os.path.dirname(path)
    return None


# ---------------------------------------------------------------- commands

class Nas:
    """Everything the commands need to know, read once."""

    def __init__(self, opts):
        self.opts = opts
        self.stock = load_stock(opts.lang)
        if not self.stock:
            raise Stop("No DSM mail templates found for language '%s'. Is this a Synology NAS "
                       "with DSM 7?" % opts.lang)
        self.english = self.stock if opts.lang == "enu" else load_stock("enu")
        self.channels = channels()
        self.text = (read_bytes(opts.file) or b"").decode("utf-8", "surrogateescape")
        self.custom = dict(split_sections(self.text)[1])

    def state(self, tag):
        if tag not in self.custom:
            return "plain"
        return "styled" if MARK in self.custom[tag] else "edited"

    def on(self, tag):
        return None if self.channels is None else self.channels.get(tag, set())

    def blocked(self, tag):
        """Why this mail is left alone, or None."""
        o = self.opts
        if tag not in self.stock:
            return "no DSM template with this name"
        on = self.on(tag)
        if on is None and not o.include_webhook:
            return "cannot tell if it uses a webhook (--include-webhook to style anyway)"
        if on and "webhook" in on and not o.include_webhook:
            return "also goes to a webhook, which may reject the layout (--include-webhook)"
        if self.state(tag) == "edited" and not o.overwrite:
            return "edited by hand (--overwrite to replace)"
        if self.stock[tag].package and not o.include_packages:
            return "belongs to %s, untested (--include-packages)" % self.stock[tag].package
        return None

    def style(self, tag):
        tpl = self.stock[tag]
        return style(tpl, self.english.get(tag, tpl), self.opts)

    def subject(self, tag):
        f = self.stock[tag].fields if tag in self.stock else {}
        return f.get("Subject") or f.get("Title") or "-"


def frequent(nas, opts):
    since = (dt.date.today() - dt.timedelta(days=opts.days)).isoformat()
    sent = count_mails(read_log(opts.log), since)
    rows = [(n, last, tag) for tag, (n, last) in sent.items() if n >= opts.min]
    return sorted(rows, key=lambda r: (-r[0], r[2])), since


def note(nas, tag):
    on = nas.on(tag)
    # A task has its own mail setting, so DSM has no rule for its result.
    if on is not None and "mail" not in on and (on or tag not in UNLOGGED):
        return "mail is switched off now"
    if nas.state(tag) == "styled":
        return "styled"
    return nas.blocked(tag) or "can be styled"


def cmd_list(nas, opts):
    rows, since = frequent(nas, opts)
    print("Mails sent at least %d time(s) since %s\n" % (opts.min, since))
    for n, last, tag in rows:
        print("%5d  %s  %-32s %s\n                   %s" % (n, last, tag, note(nas, tag), nas.subject(tag)))
    if not rows:
        print("  none found in %s" % opts.log)
    for tag in UNLOGGED:
        if tag in nas.stock and tag not in [r[2] for r in rows]:
            print("    ?  not logged  %-32s %s\n                   %s" % (tag, note(nas, tag), nas.subject(tag)))
    print("\nDSM drops some repeated log lines, so counts can be low. A few mails are never logged.")


def ask(question, choices):
    try:
        answer = input(question).strip().lower()
    except EOFError:
        raise Stop("\nNo answer. Nothing was changed.")
    return answer if answer in choices else ""


def styled(nas, tags):
    new, expect = {}, {}
    for tag in tags:
        why = nas.blocked(tag)
        if why:
            print("skip  %s: %s" % (tag, why))
            continue
        try:
            subject, content = nas.style(tag)
        except StyleError as e:
            print("skip  %s: %s" % (tag, e))
            continue
        new[tag] = "[%s]\nSubject: %s\n%s\n" % (tag, subject, content)
        expect[tag] = content
        print("style %s" % tag)
    return new, expect


def cmd_apply(nas, opts):
    tags = list(dict.fromkeys(opts.tags))
    if not tags:
        rows, _ = frequent(nas, opts)
        candidates = [(t, "%d sent, last %s" % (n, last)) for n, last, t in rows]
        candidates += [(t, "sent by DSM, not logged") for t in UNLOGGED if t not in dict(candidates)]
        offers = [(t, info) for t, info in candidates if note(nas, t) == "can be styled"]
        if not offers:
            print("No frequently sent mail is left to style. 'list' shows why.")
            return
        every = opts.yes
        for tag, info in offers:
            if not every:
                a = ask("%s\n  %s (%s)\n  Style it? [y]es [n]o [a]ll [q]uit: "
                        % (nas.subject(tag), tag, info), ("y", "a", "q"))
                if a == "q":
                    break
                every = a == "a"
                if not a:
                    continue
            tags.append(tag)
    new, expect = styled(nas, tags)
    if not new:
        print("Nothing was changed.")
        return
    if not opts.url:
        print("note: no --url given, so the mails get no button")
    if not opts.yes and ask("Install %d template(s)? [y/N]: " % len(new), ("y",)) != "y":
        print("Nothing was changed.")
        return
    change(opts, merge(nas.text, new), "apply", new, expect)


def cmd_remove(nas, opts):
    tags = [t for t in opts.tags if nas.state(t) == "styled"]
    for t in opts.tags:
        if t not in tags:
            print("skip  %s: not styled by this script" % t)
    if not tags:
        print("Nothing was changed.")
        return
    if not opts.yes and ask("Return %s to the DSM default? [y/N]: " % ", ".join(tags), ("y",)) != "y":
        print("Nothing was changed.")
        return
    change(opts, drop(nas.text, tags), "remove", tags)


def cmd_backups(_, opts):
    items = Backups(opts.backup_dir).all()
    for b in items:
        print("%s  %-9s %s%s" % (b["id"], b["action"], ", ".join(b["tags"]), "  (undone)" if b["undone"] else ""))
    if not items:
        print("No backups in %s" % opts.backup_dir)


def cmd_undo(_, opts):
    store = Backups(opts.backup_dir)
    items = [b for b in store.all() if not b["undone"] and b["action"] != "pre-undo"]
    if opts.id:
        items = [b for b in store.all() if b["id"] == opts.id]
    if not items:
        raise Stop("Nothing to undo.")
    item = items[-1]
    old, now = store.content(item), read_bytes(opts.file)
    if not opts.id and digest(now) != item["after"] and not opts.force:
        raise Stop("The mail file changed after this script wrote it, for example in DSM's message "
                   "editor. Undo would drop that change. Use --force to do it anyway.")
    print("Undo '%s' of %s (%s)" % (item["action"], ", ".join(item["tags"]), item["id"]))
    if not opts.yes and ask("Restore the file from before that? [y/N]: ", ("y",)) != "y":
        print("Nothing was changed.")
        return
    store.save(now, old, "pre-undo", item["tags"])
    put(opts.file, old)
    if read_bytes(opts.file) != old:
        raise Stop("The restored file differs from the backup. Check %s." % opts.file)
    for b in store.all():
        if b["action"] != "pre-undo" and b["id"] >= item["id"] and not b["undone"]:
            store.mark_undone(b)
    print("Restored. The replaced file is kept as a backup too.")


def sample(tpl, hostname):
    fixed = {"%HOSTNAME%": html.escape(hostname), "%OSNAME%": "DSM", "%HTTP_URL%": "https://example.com/"}
    return {v: fixed.get(v, "TEST") for v in VAR.findall(tpl.body + " ".join(tpl.fields.values()))}


def cmd_preview(nas, opts):
    tags = opts.tags or (sorted(nas.stock) if opts.all else
                         [t for _, _, t in frequent(nas, opts)[0]] + UNLOGGED)
    done, failed = [], collections.Counter()
    for tag in dict.fromkeys(tags):
        if tag not in nas.stock:
            print("skip  %s: no DSM template with this name" % tag)
            continue
        try:
            subject, content = nas.style(tag)
        except StyleError as e:
            failed[str(e)] += 1
            if not opts.all:
                print("skip  %s: %s" % (tag, e))
            continue
        values = sample(nas.stock[tag], opts.hostname)
        fill = lambda s: VAR.sub(lambda m: values.get(m.group(0), m.group(0)), s)
        mail = fill(content)
        if not balanced(mail):
            mail += CLOSERS
        for at in reversed(split_points(len(mail))):
            mail = mail[:at] + "\n" + mail[at:]
        # The policy below cannot stop <meta http-equiv="refresh">.
        mail = re.sub(r"(?i)<(?=meta\b)", "&lt;", mail)
        done.append("<section><h2>%s</h2><p>%s</p>%s</section>" % (html.escape(fill(subject)), tag, mail))
    page = ('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
            'content="default-src \'none\'; style-src \'unsafe-inline\'; '
            'form-action \'none\'">'
            '<meta name="viewport" content="width=device-width">'
            "<title>DSM mail preview</title><style>body{margin:0;font-family:sans-serif}main{display:grid;"
            "grid-template-columns:repeat(auto-fit,minmax(min(100%%,520px),1fr));gap:28px;padding:20px}"
            "h2{font-size:15px;margin:0}p{margin:0 0 8px;font-size:12px;color:#52606d}</style><main>%s</main>"
            % "".join(done))
    with open(opts.output, "w", encoding="utf-8") as f:
        f.write(page)
    print("%d preview(s) in %s" % (len(done), opts.output))
    for why, n in failed.most_common():
        print("%d skipped: %s" % (n, why))


def cmd_test(nas, opts):
    tag = opts.tag
    if tag not in nas.stock:
        raise Stop("No DSM template named %s." % tag)
    on = nas.on(tag)
    if (on is None or "webhook" in on) and not opts.include_webhook:
        raise Stop("This event also goes to a webhook, or that cannot be checked. "
                   "Use --include-webhook to send the test anyway.")
    values = sample(nas.stock[tag], opts.hostname)
    values.pop("%HOSTNAME%", None)
    values.pop("%OSNAME%", None)
    subject = nas.subject(tag)
    print("This sends a real DSM notification to every mail address set up in DSM%s:\n  %s"
          % (", channels: " + ", ".join(sorted(on)) if on else "", subject))
    if not set(values) & set(VAR.findall(subject)):
        print("The subject has no room for the word TEST, so it will look like a real alert.")
    if not opts.yes and ask("Send it? [y/N]: ", ("y",)) != "y":
        print("Nothing was sent.")
        return
    run = subprocess.run([NOTIFY, tag, json.dumps(values)])
    if run.returncode:
        raise Stop("synonotify failed with exit code %d." % run.returncode)
    print("Sent. Check the mail for split words and odd characters.")


def parser():
    p = argparse.ArgumentParser(description="Style the notification mails your Synology NAS really sends.",
                                epilog="Options of a command: %(prog)s COMMAND --help")
    p.add_argument("--version", action="version", version=VERSION)
    c = argparse.ArgumentParser(add_help=False)
    c.add_argument("--config", default=os.path.join(HERE, "config.json"), help="JSON file with defaults")
    c.add_argument("--url", help="DSM address for the buttons, e.g. https://nas.example.com")
    c.add_argument("--logo", help="emoji or short text in the header")
    c.add_argument("--header-color", help="header background, e.g. #1f3a5f")
    c.add_argument("--footer", help="footer text")
    c.add_argument("--lang", help="template language (default: DSM's mail language)")
    c.add_argument("--backup-dir", help="where backups go (default: backups/ next to the script)")
    c.add_argument("--days", type=int, help="how far to look back (default 365)")
    c.add_argument("--min", type=int, help="how often a mail was sent to count as frequent (default 2)")
    c.add_argument("--include-webhook", action="store_true", help="also mails that go to a webhook")
    c.add_argument("--include-packages", action="store_true", help="also mails of packages (untested)")
    c.add_argument("--overwrite", action="store_true", help="also templates edited by hand")
    c.add_argument("--file", default=CUSTOM_FILE, help=argparse.SUPPRESS)
    c.add_argument("--log", default=LOG_GLOB, help=argparse.SUPPRESS)
    c.add_argument("--yes", action="store_true", help="do not ask")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.add_parser("list", parents=[c], help="show which mails were sent, and how often")
    s = sub.add_parser("preview", parents=[c], help="write an HTML preview, change nothing")
    s.add_argument("tags", nargs="*", metavar="TEMPLATE")
    s.add_argument("--all", action="store_true", help="every template on this NAS")
    s.add_argument("-o", "--output", default="preview.html")
    s = sub.add_parser("apply", parents=[c], help="offer the frequent mails, back up and install")
    s.add_argument("tags", nargs="*", metavar="TEMPLATE")
    s = sub.add_parser("remove", parents=[c], help="return single mails to the DSM default")
    s.add_argument("tags", nargs="+", metavar="TEMPLATE")
    s = sub.add_parser("test", parents=[c], help="send one test notification")
    s.add_argument("tag", metavar="TEMPLATE")
    sub.add_parser("backups", parents=[c], help="list the backups")
    s = sub.add_parser("undo", parents=[c], help="undo the last change, or restore a backup")
    s.add_argument("id", nargs="?", metavar="BACKUP")
    s.add_argument("--force", action="store_true", help="also if the file changed since")
    return p


DEFAULTS = {"url": "", "logo": "\U0001F4E6", "header_color": "#1f3a5f", "lang": "", "days": 365, "min": 2,
            "backup_dir": os.path.join(HERE, "backups"),
            "footer": "Sent automatically by %HOSTNAME%. Change notifications in DSM under "
                      "Control Panel > Notification."}


def settings(opts):
    config = {}
    if os.path.isfile(opts.config):
        with open(opts.config, encoding="utf-8") as f:
            try:
                config = json.load(f)
            except ValueError as e:
                raise Stop("%s is not valid JSON: %s" % (opts.config, e))
    unknown = set(config) - set(DEFAULTS)
    if unknown:
        raise Stop("Unknown setting in %s: %s" % (opts.config, ", ".join(sorted(unknown))))
    for key, default in DEFAULTS.items():
        if getattr(opts, key) is None:
            setattr(opts, key, config.get(key, default))
    if opts.url and not re.match(r"https?://[^\s\"'<>%]+$", opts.url):
        raise Stop("--url must be a plain http(s) address.")
    if not re.match(r"#[0-9a-fA-F]{3,6}$", opts.header_color):
        raise Stop("--header-color must look like #1f3a5f.")
    opts.lang = opts.lang or mail_language()
    opts.hostname = socket.gethostname()
    return opts


COMMANDS = {"list": cmd_list, "preview": cmd_preview, "apply": cmd_apply, "remove": cmd_remove,
            "test": cmd_test, "backups": cmd_backups, "undo": cmd_undo}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["--version"]:
        print(BANNER, flush=True)
    opts = parser().parse_args(argv)
    if not opts.command:
        parser().print_help()
        return 0
    try:
        settings(opts)
        if opts.file == CUSTOM_FILE and os.geteuid() != 0:
            raise Stop("Run this as root on the NAS (sudo).")
        found = unsafe(os.path.abspath(__file__)) if opts.file == CUSTOM_FILE else None
        if found:
            print("WARNING: other users may be able to change %s, and this script runs as root."
                  % found, file=sys.stderr)
        nas = None if opts.command in ("backups", "undo") else Nas(opts)
        COMMANDS[opts.command](nas, opts)
    except Stop as e:
        print(e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
