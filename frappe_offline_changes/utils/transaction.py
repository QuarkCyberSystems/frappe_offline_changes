"""Savepoints for receipts and changes inside a longer Frappe transaction."""

from contextlib import contextmanager

import frappe
from frappe.utils import CallbackManager

_CALLBACKS = ("before_commit", "after_commit", "before_rollback", "after_rollback")


@contextmanager
def change_savepoint():
	"""Keep a failed operation's deferred jobs and notifications out of the enclosing commit.

	Frappe's SQL savepoints leave its transaction callbacks in memory. Give each operation
	its own callback queues. A successful operation joins the enclosing transaction in order.
	"""
	db = frappe.db
	name = "offline_" + frappe.generate_hash(length=16)
	parent = {key: getattr(db, key) for key in _CALLBACKS}
	callbacks = {key: CallbackManager() for key in _CALLBACKS}
	# Frappe batches notifications and webhooks behind a single commit callback.
	logs = {}
	for key in ("_realtime_log", "_webhook_queue"):
		queue = getattr(frappe.local, key, None)
		logs[key] = (queue, len(queue) if queue is not None else 0)
	saving = list(frappe.flags.currently_saving or [])

	db.savepoint(name)
	for key in _CALLBACKS:
		setattr(db, key, callbacks[key])
	try:
		try:
			yield
		finally:
			for key in _CALLBACKS:
				setattr(db, key, parent[key])
	except frappe.QueryDeadlockError, frappe.QueryTimeoutError:
		# The database may have aborted the whole transaction. Its owner handles rollback.
		for key in ("before_rollback", "after_rollback"):
			parent[key].add(callbacks[key].run)
		raise
	except Exception:
		callbacks["before_rollback"].run()
		db.rollback(save_point=name)
		callbacks["after_rollback"].run()
		frappe.flags.currently_saving = saving
		for key, (queue, length) in logs.items():
			if queue is not None:
				del queue[length:]
				setattr(frappe.local, key, queue)
			elif hasattr(frappe.local, key):
				delattr(frappe.local, key)
		db.release_savepoint(name)
		raise
	else:
		db.release_savepoint(name)
		for key in _CALLBACKS:
			parent[key].add(callbacks[key].run)
