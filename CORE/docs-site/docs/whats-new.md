---
sidebar_position: 0
slug: /whats-new
title: What's New
description: What changed in MOD Core Community Edition 1.1.5, in plain language.
dashboard_route: '#changelog'
---

# What's new in 1.1.5

Released 2026-12-29. This page lists what changed in this release. It is the same text as the
`CHANGELOG.md` file that ships with MOD Core CE. You can also open **What's New** in the
dashboard sidebar.

### Changed

- The update script no longer stops partway through, leaving the platform drained, when the worker helper's permission step fails. It logs a warning and carries on.
- The host-exec paths used by the installer and the update script can be overridden with environment variables. The defaults are unchanged.
- The Plan's concurrent-process limit and the license widget show "no limit" in this edition instead of a huge number.

### Fixed

- A fresh install no longer stops right after the deployment-mode question, and no longer stops on an unset variable in the domain setup step.
- The encrypted store service no longer points at a temporary install folder, so it keeps working after a reboot.
- The identity token is kept across a reboot and a restore redeploy.
- Sending email in this edition no longer fails with "message too large" on every message: a size, recipient or attachment limit of 0 now means no limit.
- Audit records for very long request paths are no longer lost. The event name column is wider and one bad record can no longer drop the whole batch.

### Preview

- Dorothy (Chat) and Scarecrow (Agents) are in preview in this release. They are new, they change often, and things will break. Do not rely on them for work you cannot redo, and expect rough edges and breaking changes between releases.

## Older releases

Older releases are listed in `CHANGELOG.md` in the repository root.