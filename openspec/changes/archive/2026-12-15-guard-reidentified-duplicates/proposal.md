## Why

The activity identity of a row depends on all rows of its notice. If a parser change adds, removes or changes one row, every row of that notice gets a new identity. The connector then creates an activity that Ghostfolio already holds. No error is reported. An offline replay proved this.

## What Changes

- Before the connector creates an activity, it checks for an active connector-owned activity with the same content and an identity that the current run does not produce.
- If it finds one, it reports `possible_duplicate`, creates nothing for that row, and exits 1.
- Independent rows of the run are still imported.
- The operator resolves a real second identical execution by recording it manually in Ghostfolio. For the same execution under a new identity, the operator adds nothing; a connector release fixes the identity.
- Simulation reports the same code.

| Scope | Case | Treatment |
| --- | --- | --- |
| In | Same content, stale connector identity | `possible_duplicate`, no creation. |
| In | Unchanged notice, repeat run | Duplicate count as today. |
| In | Identical rows inside one notice | Rank behavior as today. |
| Out | Change of the identity key | A later change. |
| Out | Migration of existing identity markers | A later change. |

## Non-goals

The connector never deletes or edits the existing activity.

## Capabilities

### Modified Capabilities

- `notice-import` adds the stale-identity duplicate guard to "No duplicate activity".

## Impact

The change affects duplicate selection before creation and the run summary. It uses the existing Ghostfolio activity read. It adds no setting.
