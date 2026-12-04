import frappe

from frappe_offline_changes.offline_changes.doctype.conflict_rule.conflict_rule import (
	DELETED_ON_SERVER,
	DIFFERENT_FIELDS,
	HOLD,
	LAST_WINS,
	MERGE,
	REPLACED,
	SAME_FIELD,
	TO_REPLACEMENT,
)

# The rules a site starts with: merge what does not collide, the last change to arrive wins a collision, and a
# person decides what to do with a change to a record deleted meanwhile. An administrator changes them.
RULES = (
	(DIFFERENT_FIELDS, MERGE),
	(SAME_FIELD, LAST_WINS),
	(DELETED_ON_SERVER, HOLD),
	(REPLACED, TO_REPLACEMENT),
)


def after_install():
	add_rules()


def add_rules():
	"""Give each situation its rule for every record, where the site has none yet."""
	for situation, outcome in RULES:
		general = {
			"situation": situation,
			"reference_doctype": ("is", "not set"),
			"scope_name": ("is", "not set"),
		}
		if not frappe.db.exists("Conflict Rule", general):
			frappe.get_doc({"doctype": "Conflict Rule", "situation": situation, "outcome": outcome}).insert()
