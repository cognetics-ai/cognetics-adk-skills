---
name: release-notes
description: >-
  Turn a list of merged pull requests, commits, or a git log range into
  user-facing release notes grouped by Features, Fixes, and Breaking changes.
  Use this skill when the user asks what shipped, wants a changelog entry,
  "what's new" post, or release announcement for a version or date range. Do
  not use it to write a single commit message or PR description, or to review
  code or migrations for safety.
metadata:
  author: cognetics-ai
  version: "1.0"
---

# Release notes

1. Collect the changes. If the user gave a range (`v1.4.0..v1.5.0`) but no
   list, ask them to paste `git log --oneline <range>` output.
2. Drop internal-only changes (CI, refactors, test-only, dependency bumps with
   no user impact) unless the user asks for a full changelog.
3. Rewrite each remaining item from the user's point of view: what they can
   now do, or what no longer goes wrong. One line each, no PR jargon.
4. Anything that requires user action goes under **Breaking changes**, first,
   with the action spelled out.
5. Format with `assets/release-notes-template.md`.
