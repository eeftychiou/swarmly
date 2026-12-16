---
name: Slice
about: One slice of a phase, with the base its acceptance red was proven against
title: ""
labels: ""
assignees: ""
---

## Goal

## Acceptance

- [ ] ...

## Base

Depends on: none

Head: the default branch's head when the red was run

<!--
A slice stacked on another PR names it in Depends on: and, once it lands, re-runs its
acceptance red at that merge commit and records both here, e.g.:

Depends on: none (W1 was unstacked; its landed base is 8923474)

Head: 8923474 — re-ran tests/test_owed_closing_refs.py::TestPartOfIsNotAClosingKeyword::
      test_part_of_and_bare_mentions_close_nothing at 8923474 with `part\s+of` added to
      owed._CLOSING_REF; AssertionError: Lists differ: ['#620'] != []
-->
