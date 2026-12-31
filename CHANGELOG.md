# Changelog

## Unreleased

- More than one person on one connector: a `people` section in
  `vault_connector.yaml` gives each person their own addresses
  (`/<prefix>/mcp`), password and code, tools, rules, daily notes, allowed
  Reminders lists and calendars, and iCloud account. `set-password`,
  `totp-setup` and `revoke-all` take `--person`. `auth.db` and `undo.db` are
  upgraded in place and existing sign-ins keep working. Held edits are confirmed
  only by the person who caused them, the edit limit is counted per person, and
  open items record `owner` and `assigned_by`. Calendar names given to
  `calendar_create` now match exactly first, and a name that fits more than one
  calendar is refused. Setup: `docs/vault-connector-setup.md`, section 9.
- Connector fixes: open item file names stay within the file system limit;
  hidden files and folders cannot be read; overdue reminders are listed first;
  audit lines are valid JSON and carry the person, the sign-in and the endpoint;
  the hold on edits after a mail read survives token renewals and restarts.
- A nightly change log: `python -m src.brain.connector.change_log` writes one
  note per day with every change made through the connector, by person, and the
  notes that changed outside it. Job template:
  `ops/com.example.tandem.change-log.plist.example`.
- `doctor --connector` renders every person's instructions the way the connector
  does and checks every person's daily note template.

Fixes from an audit of December 2026. What you may notice:

- Sign-in: after five wrong codes with the right password nobody can sign in as
  that person for up to 15 minutes. The mail login checks the server's
  certificate.
- Calendar: a repeating event is changed only as a whole and only when
  `whole_series` is set. A time without an offset is local time, not UTC.
  An event that ends before it starts is refused. `humans_meetings` finds
  meetings again, and says when the calendar could not be read.
- Vault: a search leaves out the other person's daily notes unless you name the
  folder, and chats cannot change the daily note templates. When no line has the
  words as you typed them, a search lists the lines, or else the notes, that hold
  every word, and says so.
  A path with no note is answered with where a note of that name is, and
  `field_name` alone finds the notes that have the field.
- Mail and reminders: the newest mail and the reminders completed last are listed
  first, and a list that was cut says so. The answer after archiving names the
  sender and the subject.
- Backup: each backup has its own success stamp. The nightly one stops when most
  notes are gone, instead of recording the loss; `--allow-mass-deletion` lets it
  through once.
- Tasks: a task that only looks like another one is created, with a note that
  names the other one.
- Findings: one with the same title is stored again after 24 hours.
- People: a `people.yaml` that cannot be read is an error and is never
  overwritten; impossible dates and unknown festivals are refused; two people
  with the same name get a note each.
- Housing: a saved search says which source could not be searched, apartments
  are found on Kleinanzeigen, and an unknown city is refused.
- Garmin: stored weights in grams are changed to kilograms once, at the first
  start. An older version refuses to start with that database afterwards.
  Averages in `garmin_trends` keep one decimal.
- Charts: no text is cut off or printed over other text.
- Tool gateway: a tool that changes something has more time, and a timeout says
  that the change may have been made. Clients without approvals are not offered
  tools that need one.
- CI scans every commit for secrets, and `make hooks-install` adds a check of
  the author address before a push. Run it again in an existing clone.

## Release 1: the first public release

- The vault connector: a Streamable HTTP MCP server that gives the Claude app
  on a phone or a browser your Obsidian vault and, optionally, Apple Reminders,
  iCloud Calendar, Mail and Contacts. It runs on your own Mac behind a
  Cloudflare Tunnel, with its own OAuth sign-in (password plus a one-time code
  from an authenticator app), fixed edit rules, an approval step for larger
  edits, an undo store and a monthly audit log. Setup: `docs/vault-connector-setup.md`.
- Everything personal comes from your private folder (`user/`, set by
  `USER_DIR`): the vault layout and time zone from `profile.yaml`, the
  connector's settings from `vault_connector.yaml`, its rules from
  `connector_instructions.yaml`. The shipped files hold placeholders only.
- `init-vault` starts a vault from `templates/vault/`; `render-launchd` writes
  the connector's launchd jobs with your paths; `doctor --connector` checks a
  connector-only install.
- `make scan` checks the tracked files for personal values: public rules for
  everyone, plus your own private terms when `user/private_terms.txt` or
  `tools/pii_blocklist.txt` exists.
- A broken connector install never stops the agent daemon: its doctor checks
  report warnings, even when they crash.
- MIT licence, `SECURITY.md` and `CONTRIBUTING.md`.
