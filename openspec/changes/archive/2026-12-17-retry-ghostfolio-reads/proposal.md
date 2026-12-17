# Retry Ghostfolio reads

## Why

The cash account read timed out after 60 seconds. The failure named the
last notice, even though the run had started the cash phase.

## What Changes

Retry Ghostfolio reads and token exchange after a timeout or connection
error. Give the cash account read the same time limit as the account list.
Report a cash access failure in the cash phase.

## Non-goals

Keep the rules for all Bourse Direct operations and financial writes.
