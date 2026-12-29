---
sidebar_position: 64
slug: /runbooks/ce-backup-and-restore
title: Back up an install and restore it onto a new box
description: "Runbook: every piece of state a Community Edition install keeps on disk, how to snapshot each one, why the secrets must be archived separately from the data, and how to bring the whole install up on different hardware so the same tenants, workflows, stored files and secrets come back."
---

# Back up an install and restore it onto a new box

Last reviewed: 2026-12-28

Community Edition 1.1.5 does not ship a backup tool or backup script —
there is no backup command in the CE extract. The complete manual
procedure — every piece of state an install keeps on disk, how to copy
each piece, why the secrets are archived separately from the data, and
how to bring the whole install up on different hardware so the same
tenants, workflows, stored files and secrets come back — is documented
on the Community Edition backup and restore page:

[Backup and restore (Community Edition 1.1.5)](https://github.com/modtim/MOD_CORE_CE/blob/main/docs/BACKUP-AND-RESTORE.md)

Follow that page as written. A built-in backup tool is planned for a
later Community Edition release; until it ships, the manual procedure on
that page is the only backup method CE 1.1.5 has.