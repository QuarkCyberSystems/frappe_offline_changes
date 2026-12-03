# Offline Changes

Any authenticated API client can POST a JSON batch of record changes to this Frappe app. A field application reconnecting after a visit, a backend service, and an integration script all use the same endpoint. The server queues each change and applies the configured conflict rules with the authenticated user's permissions.

## What it does

- **Receives** changes in batches, each change being one record and one operation: create, update or delete.
- **Records** every change in a queue before applying it. The queue is the record of what each client sent and what became of it.
- **Compares** an update field by field. The client sends, for each field, the value it started from and the new one, so two people who changed different fields of a record are merged without anyone's help.
- **Decides** a conflict by rules an administrator edits: which value wins, or whether a person chooses.
- **Applies** a change as the user who sent it, with the rights that user has when it arrives. Access lost while offline is access lost.
- **Keeps** every value that lost until a reviewer has seen it.

## Situations and outcomes

| Situation | Outcome on a new site | An administrator may choose instead |
|---|---|---|
| Record unchanged since the client read it | Applied | Not a rule |
| Different fields changed on each side | Merged | Held for review |
| Same field changed to different values | The last to arrive wins, the other value kept | The server's value stays, or held for review |
| Changed on the client, deleted on the server | Held for review | The deletion stands |
| Changed on the client, replaced on the server by another record | Applied to the replacement | Held for review |
| Deleted on the client, changed on the server | Held for review | Not a rule |
| The user may no longer make the change | Refused, kept for a reviewer | Not a rule |
| The record's own validation refuses the change | Failed, kept for a reviewer | Not a rule |
| A change already received | Ignored, its first outcome returned | Not a rule |

A change is applied whole or not at all: one field held for review holds the others with it.

## Requirements

- Frappe 16
- Python 3.14

## Installation

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch develop
bench --site $SITE install-app frappe_offline_changes
```

## Configuration

**Offline Change Settings** (System Manager):

- *Receive Changes Captured Offline* switches the app on. It is off after installation.
- *DocTypes That May Be Changed Offline* lists each DocType, and whether a client may create, update or delete its records. A change for any other DocType is refused and kept. Two optional fields per DocType tell the app about its records without any code:
  - *Scope Field*: the link field that names the business unit a record belongs to. The scope narrows a rule and decides which reviewers see a change.
  - *Replaced-By Field*: the link field that names the record that took this one's place, a duplicate merged into another for example. A change to the replaced record follows it.
- *Reviewers See Changes Without a Scope*: left off, a change whose record belongs to no business unit is seen by System Managers only.
- *Changes per Batch* limits one call.
- *Days Applied Values Are Kept*: after this, the values of a change that was applied are removed from the queue. The record's own history keeps them.

**Conflict Rule** (System Manager): one rule per situation is created at installation. A rule may be narrowed to a DocType, to one of its fields, and to a scope. The narrowest rule that fits decides: a rule for the record's scope first, then a rule for the field, then for the DocType.

**Offline Change Reviewer** is the role of the people who resolve, reject and close changes in the **Offline Change** list.

**Offline Review Scope** (System Manager) lists which reviewer handles which scope. A reviewer sees the changes of the scopes listed for them and no other. System Managers see every change.

## Change submission API

The caller authenticates as a Frappe user. Only `changes` is required at the top level. An optional `source_id` labels the batch origin in the audit queue. Existing callers can use `device_id` as an alias.

`POST /api/method/frappe_offline_changes.api.changes.submit`

```json
{
  "changes": [
    {
      "change_id": "018f3c5e-7a10-7c3e-9b1d-2f4a6c8e0b12",
      "operation": "Update",
      "doctype": "ToDo",
      "name": "a1b2c3d4e5",
      "base_modified": "2026-11-17 09:12:44.120000",
      "captured_on": "2026-11-18T13:03:10Z",
      "fields": { "priority": { "from": "Medium", "to": "High" } }
    }
  ]
}
```

- `change_id` is generated on the client. A batch sent twice is applied once.
- `captured_on` is when the change was made, in ISO 8601. Give its UTC offset (or `Z`): a device's time zone may not be the site's, and the server puts the time on the site's clock. A time without an offset is taken as the site's time.
- `base_modified` is the record's `modified` when the client read it. Leave it empty for a record the client created and has not sent yet.
- `scope`, optional, is the business unit the client believes the record belongs to. The server reads the scope from the record and uses this only when nothing is left of the record.
- A creation sends `values` in place of `fields`. Where the DocType is named by UUID the client's name is kept; elsewhere the server names the record, and later changes sent under the client's name find it.
- The call returns at once with the batch id. The server assigns each accepted batch a receipt number. Workers claim ready changes in receipt order across clients, then in the order sent within a batch. A retry of a pending change wakes the worker. A scheduled job also checks for unfinished work every five minutes. When an offline creation completes, dependent changes become eligible again.

Each updated field, including a child-row field, supplies both `from` and `to`. Use JSON `null` to explicitly clear a value. An incomplete pair invalidates the batch. If the client leaves a field at its original value, the server keeps any later edit to it. When both sides already agree, the engine acknowledges the change without saving the record again. A submitted child-row name on an addition to an existing record can be used in a subsequent edit.

For a record created offline, a client can queue another change before learning the server’s version. A subsequent save by the same user, including from another session, counts as a new version. A versionless deletion then waits for review.

For example, a Contact update can include these `rows`. The row names identify three different email entries.

```json
{
  "email_ids": {
    "added": [{"name": "new-email-id", "email_id": "field@example.org"}],
    "changed": {"work-email-id": {"email_id": {"from": "old@example.org", "to": "new@example.org"}}},
    "removed": ["retired-email-id"]
  }
}
```

Clients may send `removed` as an object mapping each row name to its original field values. This lets the server merge a removal when another field on the parent changed. If the row itself changed, the whole update waits for review. The original list of row names is also accepted. With names alone or an incomplete snapshot, a change to the parent requires review before a surviving row can be removed. Review decisions are tied to the target record version. If the record changes again, the reviewer sees refreshed values and must confirm again.

`POST /api/method/frappe_offline_changes.api.changes.status` with `{"change_ids": [...]}` returns, for the user's own changes, the status (`Received`, `Applied`, `Held`, `Refused`, `Failed`, `Resolved`, `Rejected`), the reason, the record's name and the outcome per field.

### Recording a case visit in Unified Case Management

Enable **Create** on **Activity** in Offline Change Settings. A client can send a tracing visit as one change. Use the case, activity type, service type and person IDs from the field worker’s bundle. The following IDs are placeholders.

```json
{
  "changes": [{
    "change_id": "1bd38900-3bf0-41eb-83d0-0b7c5fb1dc43",
    "operation": "Create",
    "doctype": "Activity",
    "values": {
      "case": "<case ID>",
      "activity_type": "<activity type ID>",
      "service_type": "<service type ID>",
      "date": "2026-11-19",
      "persons": ["<case member ID>"],
      "description": "A former neighbour provided a lead during the visit.",
      "follow_up_task": "Allegation of arrest",
      "follow_up_team": "<detention team ID>"
    }
  }]
}
```

The app that answers the `create` hook for Activity runs the case form’s own `add_activity` action as the sender: for Unified Case Management, a small connector app does, so that UCM itself is not changed. The activity, case link, history for each selected person and applicable sharing records are written together. A client can also include a follow-up task and its team as shown. The action checks that the sender may assign the task on the case and that a team member can read it. If assignment fails, the receipt retains the whole visit for review. Omit both follow-up fields for a visit without a task. Send the same `change_id` after a connection failure to retrieve the original outcome. The status response gives the saved Activity name. Clients that previously queued separate Activity and Activity Case creations must send the case action inputs above.

## For the app that owns a DocType

This app knows no DocType but its own. Where the scope and the replacement are fields of the record, the settings above are enough and the owning app changes nothing. Where they are not, or where the app already knows who reviews what, it answers through hooks, described in [`utils/extensions.py`](frappe_offline_changes/utils/extensions.py). A hook is asked before the settings:

| Hook | Question |
|---|---|
| `scope` | Which business unit does this record belong to. Narrows a rule, and decides which reviewers see a change |
| `replaced_by` | Has this record been replaced by another, a duplicate merged for example |
| `create` | Which business action accepts the named `values` and returns the saved record name. It must perform its database writes in the caller’s transaction and enforce the acting user’s permissions |
| `create_scope` | Which scope should review the action while it is waiting or if it fails. The resolver receives the action’s `values` and checks the sender’s access |
| `check` | May this change be made to an existing record, by the app's own rule: asked before an update or a deletion, it raises `frappe.PermissionError` to refuse. Frappe's permissions still apply after it |
| `apply` | How is a change saved, where the document API is not the right entry point |
| `after_create` | What follows a creation |
| `offline_change_reviewer_scopes` | Which scopes does this reviewer handle, in place of the Offline Review Scope list |

A DocType with neither hook nor setting has no scope, is never replaced, and is saved through the document API with Frappe's permissions.

## Development

```bash
cd apps/frappe_offline_changes
pre-commit install
bench --site $SITE run-tests --app frappe_offline_changes
```

Four kinds of test, from the code outwards:

| What | Where | Needs |
|---|---|---|
| Every situation, rule and reviewer action, called directly and rolled back | `tests/test_changes.py` | Frappe alone: the records are its own ToDo, Contact and Language |
| The same app on Unified Case Management persons: delegations, a right withdrawn, a person merged | `tests/test_ucm.py` | The `ucm` app; skipped without it |
| Devices over HTTP, through the web server and the background worker | `tests/test_http.py` | The site served and a worker running; skipped otherwise |
| A reviewer at the review screen, in a browser | `e2e/run.sh <site>` | A development site being served, and a Python with Playwright (`E2E_PYTHON`) |

The last two commit what they create, since other processes must see it, and remove it afterwards. `tests/device.py` is the device they use: it speaks HTTP only, and is the shortest example of what an offline app sends. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Translations

Every user-facing string is translatable. Generate the template with `bench generate-pot-file --app frappe_offline_changes`; translations live in `frappe_offline_changes/locale/<lang>.po`.

## Security

A queue row holds values of the record it concerns. It is visible to System Managers and to the reviewers of the record's scope, never to the user who sent it, who asks for the outcome through the `status` call. The scope is read on the server, from the record or from what Frappe kept of a deleted one, so a device cannot route a change to other reviewers. Report a vulnerability privately: see [SECURITY.md](SECURITY.md).
