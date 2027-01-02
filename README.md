# DSM Mail Styler

Gives the plain notification mails of a Synology NAS a clean HTML design, and only those your NAS really sends. It reads the notification log, offers the mails that come often, makes a backup and installs the design. Every change can be undone.

Independent project, not affiliated with or endorsed by Synology. It changes a file that Synology does not document (the one behind **Control Panel > Notification > Edit Message**), so use it at your own risk.

| Warning | Error | Monthly report |
|---|---|---|
| ![Styled mail: security risks detected](docs/mail-warning.png) | ![Styled mail: storage pool degraded](docs/mail-error.png) | ![Styled mail: monthly drive health report](docs/mail-report.png) |

<details>
<summary>All 16 samples</summary>

![Overview of 16 styled mails](docs/all-samples.png)

</details>

[See the same samples as a web page](https://magicdude4eva.github.io/dsm-mail-styler/preview.html). The NAS name and all values are made up. `preview` makes such a page from the mails of your own NAS.

## What you get

- Header with a logo and the name of your NAS, and a footer.
- A colour for the severity DSM gives the event: red for errors, amber for warnings, blue for information.
- A button that opens the right DSM app, if you set the address of your NAS.
- Synology's own wording. The script reads the templates on your NAS, in your mail language. This repo contains only the texts in the samples above, which belong to Synology.

## Requirements

- DSM 7 with root access over SSH. Python 3 comes with DSM; nothing needs to be installed.
- Tested on one NAS only: a DS1019+ with DSM 7.4.1 and English mails. See [What is not tested](#what-is-not-tested).

## Setup

Log in to the NAS over SSH and run:

```bash
curl -fsSL https://github.com/magicdude4eva/dsm-mail-styler/releases/latest/download/install.sh | sudo sh
```

It asks where to install and offers the current folder, or another one if that does not fit. It creates the folder if needed, asks for the address of your NAS, downloads the script and lists the mails your NAS sends. It changes no mail. You can read [install.sh](install.sh) first. Run it again to update to the latest [release](https://github.com/magicdude4eva/dsm-mail-styler/releases): your settings and backups are kept.

By hand: download `dsm_mail_styler.py` from the [latest release](https://github.com/magicdude4eva/dsm-mail-styler/releases/latest) and put it in a folder on a volume that only administrators can write to, because the script runs as root. Setup and script warn if someone else can, by permission bits or by a Synology ACL. For your own defaults, copy [config.example.json](config.example.json) to `config.json` next to it.

Settings in `config.json`, all optional:

| Setting | Meaning |
|---|---|
| `url` | Address of DSM for the buttons. Without it there are no buttons. |
| `logo` | Emoji or short text. Images are not supported: many mail programs block them. |
| `header_color`, `footer` | Look of header and footer. |
| `days`, `min` | How far to look back (365) and how often counts as frequent (2). |
| `lang` | Template language. Default: the mail language set in DSM. |
| `backup_dir` | Default: `backups/` next to the script. |

## Check it yourself

The script runs as root, so read it first. It is one Python file without dependencies.

Each release is built by [a workflow in this repo](.github/workflows/release.yml) after the tests pass, and its files cannot be replaced afterwards. To check that a file is the one that workflow published, run this on a computer with the [GitHub CLI](https://cli.github.com/):

```bash
gh attestation verify dsm_mail_styler.py --repo magicdude4eva/dsm-mail-styler
```

On the NAS, compare the output of this with `SHA256SUMS` of the release:

```bash
sha256sum dsm_mail_styler.py
```

This shows where a file comes from, not that it is harmless. A new release can contain anything its publisher puts in it, so look at what changed before you update.

## Use

Run these in the folder of the script.

See what your NAS sends:

```bash
sudo python3 dsm_mail_styler.py list
```

Look at the result first. This changes nothing and writes `preview.html`:

```bash
sudo python3 dsm_mail_styler.py preview
```

Pick the mails to style. The script asks for each one, then once more before it writes:

```bash
sudo python3 dsm_mail_styler.py apply
```

Send yourself a test. This is a real notification, with TEST in place of the values:

```bash
sudo python3 dsm_mail_styler.py test disk_health_monthly_report
```

Undo the last change. Repeat it to go further back:

```bash
sudo python3 dsm_mail_styler.py undo
```

Also: `apply TEMPLATE...` for named mails, `remove TEMPLATE...` to return single mails to the DSM default, `backups` to list backups and `undo BACKUP` to restore one. `--yes` skips the questions.

## Safety

- Before each change the whole file is backed up and the backup is checked. Undo makes a backup too.
- After writing, the script lets DSM read each template back. If the result differs, the old file is restored.
- Other customised mails in the file stay exactly as they are. Mails you edited by hand are skipped, unless you add `--overwrite`.
- Undo stops if the file was changed since, for example in DSM's message editor (`--force` overrides).
- **Mails that also go to a webhook are skipped.** DSM may send the edited text there too, and a service such as Telegram can reject the whole message because of its layout. `--include-webhook` overrides this.

## Good to know

- **Don't edit a styled mail in DSM's message editor.** DSM joins a template into one line and splits it after 998 characters, then every 997. That puts a space into words or breaks the layout. The script places runs of spaces where the splits fall, and the editor may remove them.
- Very long values can still be split. The script allows for 60 characters per value, and 150 to 300 for lists, links and reports.
- The Task Scheduler result has script output of any length. The styled mail ends with it and has no footer, so no split can hit the layout behind the output.
- DSM drops repeated log lines, so counts can be low. Some mails are never logged; the two known so far, the monthly drive health report and the Task Scheduler result, are always offered.
- A DSM update might replace the file. Run `apply` again if mails turn plain.
- Some templates are refused: those without a mail text, those that are already full HTML pages, and a few with too many long values.

## What is not tested

- Other DSM versions, models and mail languages. Languages without spaces between words may be refused.
- Mails of packages such as Hyper Backup. They need `--include-packages`.
- Whether the real monthly drive report uses a customised template. Test mails do.
- Mail programs other than Thunderbird.
- The automatic restore when DSM reads a template back differently. It has only run in a simulated test.

## Development

```bash
python3 -m unittest discover -s tests
```

To release, set `VERSION`, push to `main`, then push the tag `v` plus that version.

## License

[MIT](LICENSE)
