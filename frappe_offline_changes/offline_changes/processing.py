"""Applying what a device captured offline.

A change is one record and one operation. For an update the device sends, per field, the value it started
from and the new one, so each field is judged on its own against the value the server holds now:

        server = started from   nobody else changed it: the device's value is applied
        server = device         both sides made the same change: nothing to do
        device = started from   the client left the field alone: keep the server value
        otherwise               a conflict on this field

What follows is decided by the Conflict Rules, except three outcomes that are never rules: a change the
user may not make is refused, a change that fails the record's own validation is kept as failed, and a
deletion of a record changed since is held. A change is applied whole or not at all: one field held for
review holds the others with it, so a record is never left half changed.

A change is applied as the user who sent it (the background job runs as that user), with the rights that
user has when it arrives, not those of the day it was captured. A reviewer resolving a held change applies
it with their own.

What a device sends (`payload`):

        {"values": {...}}                                    a record to create
        {"fields": {fieldname: {"from": ..., "to": ...}},    an update: the record's own fields
         "rows": {table_field: {"added": [{...}],            and its child tables
                                "changed": {row_name: {fieldname: {"from": ..., "to": ...}}},
                                "removed": [row_name]}}}
"""

from hashlib import sha256
from inspect import signature
from time import monotonic

import frappe
from frappe import _
from frappe.model import child_table_fields, default_fields, no_value_fields, numeric_fieldtypes, table_fields
from frappe.utils import cast_fieldtype, cstr, flt, get_datetime, now_datetime
from frappe.utils.messages import clear_messages
from frappe.utils.typing_validations import validate_argument_types

from frappe_offline_changes.offline_changes.doctype.conflict_rule.conflict_rule import HOLD, find_rule
from frappe_offline_changes.utils.extensions import extension, replaced_by, scope_of
from frappe_offline_changes.utils.transaction import change_savepoint

# A change in one of these statuses still waits: for the job, or for a reviewer
OPEN = ("Received", "Held", "Refused", "Failed")
REVIEWABLE = ("Held", "Refused", "Failed")

UNCHANGED = "Unchanged"
DIFFERENT_FIELDS = "Different fields changed"
SAME_FIELD = "Same field changed"
DELETED_ON_SERVER = "Changed on device, deleted on server"
REPLACED = "Record replaced on server"
DELETED_ON_DEVICE = "Deleted on device, changed on server"
NEW = "New record"
NO_ACCESS = "No access"


def enqueue_processing():
	# Even opening the Redis queue can fail. Register the entire wake-up after commit.
	frappe.db.after_commit.add(_wake_worker)


def _wake_worker():
	try:
		frappe.enqueue("frappe_offline_changes.offline_changes.processing.drain_queue")
	except Exception:
		frappe.logger("frappe_offline_changes").exception(
			"Could not wake worker; scheduled recovery will retry"
		)


def process_batch(batch_id: str):
	"""Entry point for batch jobs enqueued before the upgrade."""
	drain_queue()


def process_waiting(names: list[str]):
	"""Entry point for dependency jobs enqueued before the upgrade."""
	drain_queue()


def drain_queue():
	"""Claim the oldest ready change, regardless of which submission woke the worker.

	The locking read waits for the head of the queue. Skipping locked rows here would
	let a later receipt overtake an earlier one. Bound the transaction per job.
	"""
	session_user = frappe.session.user
	deadline = monotonic() + 5
	try:
		for _ in range(25):
			name = frappe.db.get_value(
				"Offline Change",
				{"status": "Received"},
				order_by="receipt_number asc, received_on asc, batch_index asc, creation asc, name asc",
				for_update=True,
			)
			if not name:
				return
			change = frappe.get_doc("Offline Change", name, for_update=True)
			# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- stored authenticated sender
			frappe.set_user(change.user)
			process(change)
			if monotonic() >= deadline:
				break
		enqueue_processing()
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
		raise frappe.RetryBackgroundJobError from error
	finally:
		# nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser -- restore job identity
		frappe.set_user(session_user)


def process(change):
	"""Apply one received change as the session user, and record what became of it."""
	change.flags.resuming_dependency = bool(change.depends_on)
	change.depends_on = None
	try:
		with change_savepoint():
			_apply(change)
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		# Let the job roll back. Scheduled recovery can claim this receipt again.
		raise
	except frappe.PermissionError as error:
		change.situation = NO_ACCESS
		_stop(change, "Refused", cstr(error) or _("You may not make this change"))
	except Exception as error:
		_stop(change, "Failed", cstr(error))
	finally:
		# What the record's own validation said is kept on the change, not shown to whoever runs the job
		clear_messages()
	_save(change)
	if change.status == "Applied" and change.operation == "Create":
		release_dependents(change)


def resolve(change) -> bool:
	"""Apply a waiting change as the reviewer, with the reviewer's choices.

	False when the server's values moved again and a conflict has no choice yet: the rows are brought up to
	date and nothing is applied."""
	with change_savepoint():
		_apply(change, reviewing=True)
		if change.status == "Resolved":
			change.resolved_by, change.resolved_on = frappe.session.user, now_datetime()
		_save(change)
		if change.status == "Resolved" and change.operation == "Create":
			release_dependents(change)
		return change.status == "Resolved"


def _validate_pairs(fields):
	if not isinstance(fields, dict):
		frappe.throw(_("Changed fields must be supplied by name."))
	for fieldname, pair in fields.items():
		if not isinstance(pair, dict) or not {"from", "to"} <= pair.keys():
			frappe.throw(_("Field {0} needs both a from value and a to value.").format(fieldname))


def validate_update(payload):
	_validate_pairs(payload.get("fields", {}))
	tables = payload.get("rows", {})
	if not isinstance(tables, dict):
		frappe.throw(_("Child tables must be supplied by name."))
	for fieldname, operations in tables.items():
		if not isinstance(operations, dict) or operations.keys() - {"added", "changed", "removed"}:
			frappe.throw(_("Invalid row operations for table {0}.").format(fieldname))
		added = operations.get("added", [])
		changed = operations.get("changed", {})
		removed = operations.get("removed", [])
		if not isinstance(added, list) or not all(isinstance(row, dict) for row in added):
			frappe.throw(_("Added rows in {0} must be a list of records.").format(fieldname))
		if not isinstance(changed, dict) or not isinstance(removed, (list, dict)):
			frappe.throw(_("Changed and removed rows in {0} must identify their rows.").format(fieldname))
		if not all(isinstance(name, str) and name for name in removed):
			frappe.throw(_("A removed row in {0} has no row name.").format(fieldname))
		if isinstance(removed, dict) and not all(isinstance(row, dict) for row in removed.values()):
			frappe.throw(_("Removed row snapshots in {0} must be records.").format(fieldname))
		names = [row["name"] for row in added if row.get("name") is not None]
		if not all(isinstance(name, str) and name for name in names):
			frappe.throw(_("An added row in {0} has an invalid row name.").format(fieldname))
		if len(names) != len(set(names)) or set(names).intersection(changed.keys() | set(removed)):
			frappe.throw(_("An added row in {0} is named more than once.").format(fieldname))
		if changed.keys() & set(removed):
			frappe.throw(_("A row in {0} cannot be changed and removed together.").format(fieldname))
		for fields in changed.values():
			_validate_pairs(fields)


def field_rows(doctype: str, payload: dict) -> list[dict]:
	"""The rows of a change: one per field the device changed, in the record and in its child tables."""
	validate_update(payload)
	meta = frappe.get_meta(doctype)
	rows = [_field_row(meta, fieldname, pair) for fieldname, pair in (payload.get("fields") or {}).items()]
	for table_field, operations in (payload.get("rows") or {}).items():
		table = meta.get_field(table_field)
		child = frappe.get_meta(table.options) if table and table.fieldtype in table_fields else None
		for row_name, fields in (operations.get("changed") or {}).items():
			rows += [
				_field_row(child, fieldname, pair, table_field, row_name)
				for fieldname, pair in fields.items()
			]
	return rows


def _field_row(meta, fieldname, pair, table_field=None, row_name=None) -> dict:
	df = meta.get_field(fieldname) if meta else None
	return {
		"fieldname": fieldname,
		"label": df.label if df and df.label else fieldname,
		"table_field": table_field,
		"row_name": row_name,
		"base_value": _text(pair.get("from")),
		"device_value": _text(pair.get("to")),
	}


def _apply(change, reviewing=False):
	payload = frappe.parse_json(change.payload or "{}")
	name = change.reference_name
	if change.operation != "Create":
		created = _created_offline(change.reference_doctype, name)
		if created and created.name != change.name:
			if created.status == "Rejected":
				frappe.throw(_("The offline creation this change depends on was rejected"))
			if created.status in OPEN:
				return _hold(
					change, _("The record this change is for has not been created yet"), created.name
				)
			# A record the server named itself is found under that name, not the device's
			name = created.applied_to or name
	{"Create": _create, "Update": _update, "Delete": _delete}[change.operation](
		change, payload, name, reviewing
	)


def _create(change, payload, name, reviewing):
	doctype = change.reference_doctype
	values = payload.get("values") or {}
	change.situation = NEW
	if name and frappe.db.exists(doctype, name):
		frappe.throw(_("A record named {0} already exists").format(name))
	creator = extension(doctype, "create")
	if creator:
		doc = _run_create_action(doctype, creator, payload)
		_set_scope(change, doc.name)
	else:
		meta = frappe.get_meta(doctype)
		values = _record_values(meta, values)
		_set_scope(change, None, values)
		waits_for = _point_links(meta, values)
		if waits_for:
			return _hold(change, _("A record this one refers to has not been created yet"), waits_for)
		doc = frappe.get_doc({"doctype": doctype, **values})
		if name:
			doc.name = name
		custom = extension(doctype, "apply")
		if custom:
			custom(doc=doc, values=values, rows={}, change=change)
		else:
			doc.insert()
	after_create = extension(doctype, "after_create")
	if after_create:
		after_create(doc=doc, change=change)
	change.applied_to = doc.name
	_stop(change, "Resolved" if reviewing else "Applied")


def _run_create_action(doctype, creator, payload):
	values = payload["values"]
	if payload.get("rows") or payload.get("fields"):
		frappe.throw(_("Send the inputs for creating {0} in values.").format(_(doctype)))
	try:
		signature(creator).bind(**values)
	except TypeError as error:
		frappe.throw(_("Invalid inputs for creating {0}: {1}").format(_(doctype), error))
	# Whitelisted functions normally validate argument types only in a request or a test.
	created = validate_argument_types(creator)(**values)
	if not isinstance(created, str) or not created:
		frappe.throw(_("The creation action for {0} must return the saved record name.").format(_(doctype)))
	return frappe.get_doc(doctype, created)


def _delete(change, payload, name, reviewing):
	doctype = change.reference_doctype
	if not frappe.db.exists(doctype, name):
		change.situation = change.situation or UNCHANGED
		return _stop(change, "Resolved" if reviewing else "Applied", _("The record was already deleted"))
	doc = frappe.get_doc(doctype, name, for_update=True)
	_set_scope(change, name)
	_check(change, doc)
	if not _review_version(change, doc, reviewing):
		return
	if not reviewing and _moved(change, doc):
		change.situation = DELETED_ON_DEVICE
		return _hold(change, _("The record was changed on the server after the device read it"))
	change.situation = change.situation or UNCHANGED
	frappe.delete_doc(doctype, name)
	change.applied_to = name
	_stop(change, "Resolved" if reviewing else "Applied")


def _check(change, doc):
	"""The owning app's own rule on changing this record from a device, if it has one: it raises to refuse."""
	check = extension(change.reference_doctype, "check")
	if check:
		check(doc=doc, change=change)


def _update(change, payload, name, reviewing):
	# Receipts already queued before an upgrade must meet the same contract as new ones.
	validate_update(payload)
	doctype = change.reference_doctype
	scope = _set_scope(change, name)

	successor = replaced_by(doctype, name)
	if successor:
		rule = find_rule(REPLACED, doctype, scope=scope)
		change.situation, change.rule = REPLACED, rule and rule.name
		if not reviewing and (not rule or rule.outcome == HOLD):
			if frappe.db.exists(doctype, successor):
				_review_version(change, frappe.get_doc(doctype, successor, for_update=True), False)
			return _hold(change, _("The record was replaced by {0} on the server").format(successor))
		name = successor
		scope = _set_scope(change, name)

	if not frappe.db.exists(doctype, name):
		if reviewing:
			frappe.throw(_("The record no longer exists. Reject the change."))
		rule = find_rule(DELETED_ON_SERVER, doctype, scope=scope)
		change.situation, change.rule = DELETED_ON_SERVER, rule and rule.name
		if rule and rule.outcome == "Deletion stands":
			change.has_lost_values = 1
			return _stop(
				change,
				"Rejected",
				_("The record was deleted on the server, and the rule lets the deletion stand"),
			)
		return _hold(change, _("The record was deleted on the server"))

	doc = frappe.get_doc(doctype, name, for_update=True)
	if not doc.has_permission("write"):
		raise frappe.PermissionError(_("You may not change this record"))
	_check(change, doc)
	moved = _moved(change, doc)
	structural = _structural_changes(doc, payload.get("rows", {}))
	entries = _compare(change, doc, payload)
	if not _review_version(change, doc, reviewing):
		return
	conflicts = [entry for entry in entries if entry.row.conflict]
	if not reviewing and change.flags.resuming_dependency and _applied_out_of_turn(change, name):
		return _hold(
			change, _("A later change was applied while this change waited. Review the current record.")
		)

	if not reviewing and moved and _hold_changed_removals(change, doc, payload.get("rows") or {}):
		return

	if reviewing:
		if any(not entry.row.resolution for entry in conflicts):
			return _hold(change, _("Choose a value for each field in conflict, then resolve."))
	elif conflicts:
		change.situation = SAME_FIELD
		for entry in conflicts:
			rule = find_rule(SAME_FIELD, doctype, entry.row.fieldname, scope)
			entry.row.rule, entry.decision = rule and rule.name, rule.outcome if rule else HOLD
		held = [entry for entry in conflicts if entry.decision == HOLD or entry.target is None]
		if held:
			for entry in conflicts:
				entry.row.outcome = "Held"
			change.rule = held[0].row.rule
			return _hold(change, _("A field was changed on the server after the device read it"))
		change.rule = conflicts[0].row.rule
	elif moved and change.situation != REPLACED:
		rule = find_rule(DIFFERENT_FIELDS, doctype, scope=scope)
		change.situation, change.rule = DIFFERENT_FIELDS, rule and rule.name
		needs_write = bool(structural) or any(entry.outcome == "Applied" for entry in entries)
		if needs_write and (not rule or rule.outcome == HOLD):
			return _hold(
				change, _("Other fields of the record were changed on the server after the device read it")
			)
	else:
		change.situation = change.situation or UNCHANGED

	values, rows = _chosen(entries, reviewing, structural)
	waits_for = _point_links(doc.meta, values)
	if waits_for:
		return _hold(change, _("A record this one refers to has not been created yet"), waits_for)
	_save_record(doc, values, rows, change)
	for entry in entries:
		entry.row.outcome = entry.outcome
	change.has_lost_values = int(bool(conflicts))
	change.applied_to = doc.name
	_stop(change, "Resolved" if reviewing else "Applied")


def _structural_changes(doc, tables):
	"""Plan actual additions and removals against the locked parent."""
	rows = {}
	writable = doc.get_permlevel_access("write")
	for fieldname, operations in tables.items():
		table = _table(doc.meta, fieldname)
		if table.permlevel not in writable:
			raise frappe.PermissionError(_("You may not change the field {0}").format(_(table.label)))
		added = operations.get("added", [])
		existing = {row.name for row in doc.get(fieldname)}
		removed = [name for name in operations.get("removed", []) if name in existing]
		if added or removed:
			rows[fieldname] = {"added": added, "removed": removed}
	return rows


def _hold_changed_removals(change, doc, tables):
	"""Compare a removed row with the device's snapshot before discarding the entire row."""
	for fieldname, operations in tables.items():
		removed = operations.get("removed")
		if not removed:
			continue
		_table(doc.meta, fieldname)
		disputed = []
		for row in doc.get(fieldname):
			if row.name not in removed:
				continue
			# Older devices sent only row names. A partial snapshot also needs a
			# reviewer if the parent changed, since the unseen fields could differ.
			base = removed.get(row.name) if isinstance(removed, dict) else None
			if not isinstance(base, dict) or any(
				df.fieldname not in base or not _same(row.get(df.fieldname), base[df.fieldname], df)
				for df in row.meta.fields
				if df.fieldtype not in no_value_fields + table_fields and not df.is_virtual
			):
				disputed.append(row.name)
		if disputed:
			change.situation = "Row removed on device, record changed on server"
			_hold(
				change,
				_(
					"Review the removal of rows {0} from {1}. The record changed while the device was offline."
				).format(", ".join(disputed), fieldname),
			)
			return True
	return False


def _applied_out_of_turn(change, name):
	"""An older change can become ready again after newer edits were applied."""
	queue = frappe.qb.DocType("Offline Change")
	later = (queue.receipt_number > (change.receipt_number or 0)) | (
		(queue.receipt_number == (change.receipt_number or 0)) & (queue.batch_index > change.batch_index)
	)
	return bool(
		(
			frappe.qb.from_(queue)
			.select(queue.name)
			.where(
				(queue.reference_doctype == change.reference_doctype)
				& (queue.applied_to == name)
				& (queue.operation == "Update")
				& queue.status.isin(("Applied", "Resolved"))
				& later
			)
			.limit(1)
		).run()
	)


def _review_version(change, doc, reviewing):
	"""Bind approval to the target and version seen when the change was held. A change refused or failed before it
	was compared, or refused on receipt, was seen at no version: the reviewer's resolve compares it now."""
	version = sha256(f"{doc.name}/{doc.modified}".encode()).hexdigest()
	previous = change.review_version
	change.review_version = version
	if reviewing and previous and previous != version:
		for row in change.field_changes:
			row.resolution = row.resolved_value = None
		_hold(change, _("The target record changed. Review its current values before applying."))
		return False
	return True


def _compare(change, doc, payload) -> list[frappe._dict]:
	"""Each field the device changed against the record as it stands, written on the change's rows."""
	writable = doc.get_permlevel_access("write")
	entries = []
	for row in change.field_changes:
		if row.table_field:
			meta = frappe.get_meta(_table(doc.meta, row.table_field).options)
			target = next(iter(doc.get(row.table_field, {"name": row.row_name})), None)
			pair = payload["rows"][row.table_field]["changed"][row.row_name][row.fieldname]
		else:
			meta, target, pair = doc.meta, doc, payload["fields"][row.fieldname]
		df = meta.get_field(row.fieldname)
		if not df or df.fieldtype in no_value_fields + table_fields:
			frappe.throw(_("{0} has no field {1} that can be changed").format(_(meta.name), row.fieldname))
		if df.permlevel not in writable:
			raise frappe.PermissionError(_("You may not change the field {0}").format(_(df.label)))

		base, submitted = pair["from"], pair["to"]
		server = target.get(row.fieldname) if target is not None else None
		if target is not None and _same(server, submitted, df):
			outcome, conflict = "Same", False
		elif _same(base, submitted, df):
			# A full client form may include a field the user left alone.
			outcome, conflict = "Server kept", False
		else:
			outcome, conflict = "Applied", target is None or not _same(server, base, df)
		row.conflict = int(conflict)
		row.server_value = _text(server) if target is not None else None
		entry = frappe._dict(row=row, target=target, value=submitted, decision=None, outcome=outcome)
		row.server_changed_by = doc.modified_by if row.conflict else None
		row.server_changed_on = doc.modified if row.conflict else None
		entries.append(entry)
	return entries


def _chosen(entries, reviewing, rows) -> tuple[dict, dict]:
	"""The values to write: the rule's outcome per conflict, or the reviewer's choice per field."""
	values = {}
	for entry in entries:
		row, value = entry.row, entry.value
		if reviewing and row.resolution == "Other":
			value = row.resolved_value
			entry.outcome = "Applied"
		elif (reviewing and row.resolution == "Server") or entry.decision == "Server value stays":
			entry.outcome = "Server kept"
			continue
		elif reviewing and row.resolution == "Device":
			entry.outcome = "Applied"
		elif entry.outcome != "Applied":
			continue
		if entry.target is None:
			frappe.throw(
				_("Row {0} no longer exists. Keep the server's value for its fields.").format(row.row_name)
			)
		if row.table_field:
			rows.setdefault(row.table_field, {}).setdefault("changed", {}).setdefault(row.row_name, {})[
				row.fieldname
			] = value
		else:
			values[row.fieldname] = value
	return values, rows


def _save_record(doc, values, rows, change):
	if not values and not rows:
		return
	custom = extension(doc.doctype, "apply")
	if custom:
		return custom(doc=doc, values=values, rows=rows, change=change)
	doc.update(values)
	for table_field, operations in rows.items():
		for row_name in operations.get("removed") or []:
			for row in doc.get(table_field, {"name": row_name}):
				doc.remove(row)
		for row_name, changed in (operations.get("changed") or {}).items():
			for row in doc.get(table_field, {"name": row_name}):
				row.update(changed)
		for added in operations.get("added") or []:
			child_meta = frappe.get_meta(_table(doc.meta, table_field).options)
			row = doc.append(table_field, _record_values(child_meta, added, keep_name=True))
			if row.name and frappe.db.exists(row.doctype, row.name):
				frappe.throw(_("Row {0} already exists.").format(row.name))
			# Frappe treats a supplied name as an existing row unless the row is marked new.
			row.set("__islocal", 1)
	doc.save()


def release_dependents(change):
	"""Make a dependency transition and its waiting changes durable together."""
	waiting = {"depends_on": change.name, "status": "Held"}
	if frappe.db.get_value("Offline Change", waiting, for_update=True):
		frappe.db.set_value("Offline Change", waiting, {"status": "Received", "message": None})
		enqueue_processing()


def recover_queue():
	"""Also recover dependencies completed by an older worker before this upgrade."""
	child = frappe.qb.DocType("Offline Change")
	parent = child.as_("dependency")
	completed = (
		frappe.qb.from_(child)
		.join(parent)
		.on(child.depends_on == parent.name)
		.select(parent.name)
		.distinct()
		.where((child.status == "Held") & parent.status.isin(("Applied", "Resolved", "Rejected")))
		.limit(25)
	).run(as_dict=True)
	for change in completed:
		release_dependents(change)
	drain_queue()


def _created_offline(doctype, name) -> frappe._dict | None:
	"""The change that created this record on a device, if one did."""
	if not name:
		return None
	return frappe.db.get_value(
		"Offline Change",
		{"operation": "Create", "reference_doctype": doctype, "reference_name": name},
		["name", "status", "applied_to", "user"],
		as_dict=True,
		for_update=True,
	)


def _point_links(meta, values) -> str | None:
	"""Point the links to records created offline at the names the server gave them.

	Returns the creation still waiting, if a link is to a record that does not exist yet."""
	for df in meta.get_link_fields():
		value = values.get(df.fieldname)
		created = _created_offline(df.options, value) if value and isinstance(value, str) else None
		if not created:
			continue
		if created.status == "Rejected":
			frappe.throw(_("A linked offline creation was rejected"))
		if created.status in OPEN:
			return created.name
		values[df.fieldname] = created.applied_to or value
	return None


def _set_scope(change, name, values=None) -> tuple[str, str] | None:
	# A record that is gone tells nothing more: the scope found when the change was received is kept
	scope = scope_of(change.reference_doctype, name, values) or (
		(change.scope_doctype, change.scope_name) if change.scope_name else None
	)
	change.scope_doctype, change.scope_name = scope or (None, None)
	return scope


def _table(meta, table_field):
	df = meta.get_field(table_field)
	if not df or df.fieldtype not in table_fields:
		frappe.throw(_("{0} has no table {1}").format(_(meta.name), table_field))
	return df


def _moved(change, doc) -> bool:
	"""Whether the record changed on the server after the device read it."""
	if change.base_modified:
		return get_datetime(change.base_modified) != get_datetime(doc.modified)
	# The initial insert is the only known baseline for a client that never read a server version.
	created = _created_offline(change.reference_doctype, change.reference_name)
	if not created or created.user != change.user or created.status not in ("Applied", "Resolved"):
		frappe.throw(_("The change does not say which version of the record the device read"))
	return str(created.applied_to) != str(doc.name) or get_datetime(doc.modified) != get_datetime(
		doc.creation
	)


def _same(a, b, df) -> bool:
	return _typed(a, df) == _typed(b, df)


def _typed(value, df):
	if value is None or value == "":
		return 0 if df.fieldtype in numeric_fieldtypes else None
	value = cast_fieldtype(df.fieldtype, value, show_warning=False)
	return flt(value, 9) if isinstance(value, float) else value


def _text(value) -> str:
	if value is None:
		return ""
	return frappe.as_json(value, indent=None) if isinstance(value, dict | list) else cstr(value)


def _record_values(meta, values, *, keep_name=False):
	"""Build document input from its fields. Document state and ORM flags belong to the server."""
	if not isinstance(values, dict):
		frappe.throw(_("Expected a record for {0}.").format(_(meta.name)))
	result = {}
	for key, value in values.items():
		if key == "name" and keep_name:
			result[key] = value
			continue
		if key in default_fields or key in child_table_fields or key.startswith("__"):
			continue
		df = meta.get_field(key)
		if not df or (df.fieldtype in no_value_fields and df.fieldtype not in table_fields):
			frappe.throw(_("{0} has no field {1} that can be changed").format(_(meta.name), key))
		if df.fieldtype in table_fields:
			if not isinstance(value, list):
				frappe.throw(_("Child table {0} must contain a list of records.").format(key))
			child_meta = frappe.get_meta(df.options)
			value = [_record_values(child_meta, row, keep_name=True) for row in value]
		result[key] = value
	return result


def _hold(change, message, depends_on=None):
	change.depends_on = depends_on
	_stop(change, "Held", message)


def _stop(change, status, message=None):
	change.status, change.message = status, message


def _save(change):
	# The queue is written by this module for the user whose change it is: users hold no right on the queue itself
	change.save_as_module(ignore_permissions=True)
