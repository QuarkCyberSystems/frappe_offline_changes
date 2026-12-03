"""Offline changes on Unified Case Management records and case workflows.

The settings name the field that holds a record's Context and the field that names the person a duplicate
was merged into; who reads and writes a person stays decided by Unified Case Management itself. These tests
check that the two fit: field officers of one delegation working offline on the same synthetic person, one
of another delegation, a right withdrawn and a person merged while a device was away.

A case visit is created through a business action. The tests register their own, `record_visit` below, the
way an app does in its hooks, and hold the hooks to it: the results then do not depend on what another
installed app registers for the same records.

They need the `ucm` app and skip without it, so this app's suite runs on Frappe alone.
"""

import unittest
import uuid
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from frappe_offline_changes import install
from frappe_offline_changes.api.changes import submit
from frappe_offline_changes.offline_changes import processing

try:
	from ucm.api.case_entry import new_case
	from ucm.api.case_view import add_activity
	from ucm.api.tasks import add_task
	from ucm.permissions import clear_cache, sharing
	from ucm.tests.utils import make_activity_type, make_context, make_person, make_service, make_user
	from ucm.ucm import merge
except ImportError:
	clear_cache = None

REVIEWER = "Offline Change Reviewer"
# What an app's hooks.py would hold. The reviewers come from the Offline Review Scope list
HOOKS = {
	"offline_changes": {
		"Activity": {
			"create": [f"{__name__}.record_visit"],
			"create_scope": [f"{__name__}.visit_scope"],
		}
	},
	"offline_change_reviewer_scopes": [],
}


def record_visit(
	case: str,
	activity_type: str,
	date: str,
	description: str | None = None,
	persons: list | None = None,
	service_type: str | None = None,
	follow_up_task: str | None = None,
	follow_up_team: str | None = None,
) -> str:
	"""A case visit as one action: the case form's own, and the follow-up task with it. Both are written in
	the caller's transaction, so a task that cannot be assigned takes the visit back with it."""
	activity = add_activity(
		case=case,
		activity_type=activity_type,
		date=date,
		description=description,
		persons=persons,
		service_type=service_type,
	)
	if follow_up_team:
		add_task("Case", case, follow_up_task, team=follow_up_team)
	return activity


def visit_scope(values: dict) -> tuple[str, str] | None:
	"""The Context that reviews a visit while it waits: the one the sender records in on this case. None for
	a case the sender cannot read, so the answer does not say whether the case exists."""
	case = values.get("case")
	if not isinstance(case, str) or not frappe.db.exists("Case", case):
		return None
	doc = frappe.get_doc("Case", case)
	if not frappe.has_permission("Case", "read", doc):
		return None
	try:
		return "Context", sharing.acting_context(doc)
	except frappe.PermissionError:
		return None


@unittest.skipUnless(clear_cache, "Unified Case Management is not installed")
class TestOnUnifiedCaseManagement(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.a, cls.b = make_context("TOA"), make_context("TOB")
		cls.officer, cls.colleague = (
			make_user(f"offline.{n}.a@example.org", [(cls.a, "Write")]) for n in (1, 2)
		)
		cls.elsewhere = make_user("offline.1.b@example.org", [(cls.b, "Write")])
		cls.manager_a = make_user("offline.dm.a@example.org", [(cls.a, "Write")])
		cls.manager_b = make_user("offline.dm.b@example.org", [(cls.b, "Write")])
		for manager, context in ((cls.manager_a, cls.a), (cls.manager_b, cls.b)):
			frappe.get_doc("User", manager).add_roles(sharing.DATA_MANAGER, REVIEWER)
			# A Data Manager is a member of a Data Manager team of the delegation: the role alone is not enough
			frappe.db.set_value("Team", {"team_name": f"Contexts of {manager}"}, "team_is_data_manager", 1)
			frappe.get_doc(
				{
					"doctype": "Offline Review Scope",
					"user": manager,
					"scope_doctype": "Context",
					"scope_name": context,
				}
			).insert()

	@classmethod
	def tearDownClass(cls):
		clear_cache()
		super().tearDownClass()

	def setUp(self):
		self.enterContext(self.patch_hooks(HOOKS))
		self.act_as("Administrator")
		settings = frappe.get_single("Offline Change Settings")
		settings.enabled, settings.reviewers_see_unscoped = 1, 0
		settings.set(
			"doctypes",
			[
				{
					"reference_doctype": "Person",
					"allow_create": 1,
					"allow_update": 1,
					"scope_field": "context_tech_id",
					"replaced_by_field": "person_merged_tech_id",
				}
			],
		)
		settings.save()
		frappe.db.delete("Conflict Rule")
		install.add_rules()
		self.person = make_person(self.a, "Amina Test Diallo")
		self.addCleanup(self.act_as, "Administrator")

	def act_as(self, user):
		frappe.set_user(user)
		clear_cache()

	def read(self, name=None):
		"""The copy a device takes of the person while connected."""
		return frappe.get_doc("Person", name or self.person.name)

	def update(self, copy, **fields):
		return {
			"change_id": str(uuid.uuid4()),
			"operation": "Update",
			"doctype": "Person",
			"name": copy.name,
			"base_modified": str(copy.modified),
			"fields": {
				fieldname: {"from": copy.get(fieldname), "to": value} for fieldname, value in fields.items()
			},
		}

	def send(self, user, *changes):
		self.act_as(user)
		batch = submit(changes=list(changes), device_id=f"tablet of {user}")
		processing.process_batch(batch["batch_id"])
		self.act_as("Administrator")
		return [frappe.get_doc("Offline Change", {"change_id": change["change_id"]}) for change in changes]

	def now(self, fieldname, name=None):
		return frappe.db.get_value("Person", name or self.person.name, fieldname)

	def tracing_visit(self):
		settings = frappe.get_single("Offline Change Settings")
		settings.append(
			"doctypes",
			{
				"reference_doctype": "Activity",
				"allow_create": 1,
				"allow_update": 1,
				"scope_field": "context_tech_id",
			},
		)
		settings.save()
		case = new_case(person=self.person.name, title="Synthetic tracing case")
		return {
			"change_id": str(uuid.uuid4()),
			"operation": "Create",
			"doctype": "Activity",
			"name": str(uuid.uuid7()),
			"values": {
				"case": case,
				"activity_type": make_activity_type(),
				"date": "2026-11-19",
				"persons": [self.person.name],
				"service_type": make_service(),
				"description": "A former neighbour provided an unverified lead.",
			},
		}

	def test_case_visit_replay_and_later_correction(self):
		visit = self.tracing_visit()
		team = frappe.db.get_value("Team", {"team_name": f"Contexts of {self.colleague}"})
		visit["values"].update(follow_up_task="Allegation of arrest", follow_up_team=team)
		(created,) = self.send(self.officer, visit)
		self.assertEqual(created.status, "Applied", created.message)
		self.assertEqual((created.scope_doctype, created.scope_name), ("Context", self.a))
		doc = frappe.get_doc("Activity", created.applied_to)
		self.assertEqual(
			(doc.owner, doc.activity_description), (self.officer, visit["values"]["description"])
		)
		(replayed,) = self.send(self.officer, visit)
		self.assertEqual((replayed.name, replayed.applied_to), (created.name, doc.name))
		tasks = frappe.get_all(
			"ToDo",
			filters={
				"reference_type": "Case",
				"reference_name": visit["values"]["case"],
				"description": "Allegation of arrest",
			},
			fields=["ucm_team", "assigned_by"],
			as_list=True,
		)
		self.assertEqual([tuple(row) for row in tasks], [(team, self.officer)])
		links = {"activity_tech_id": doc.name, "case_tech_id": visit["values"]["case"]}
		self.assertEqual(frappe.db.count("Activity Case", links), 1)
		self.assertEqual(frappe.db.count("Activity Detail", {**links, "person_tech_id": self.person.name}), 1)
		(updated,) = self.send(
			self.officer,
			{
				"change_id": str(uuid.uuid4()),
				"operation": "Update",
				"doctype": "Activity",
				"name": visit["name"],
				"base_modified": str(doc.modified),
				"fields": {
					"activity_description": {
						"from": doc.activity_description,
						"to": "Lead verified on follow-up.",
					}
				},
			},
		)
		self.assertEqual((updated.status, updated.applied_to), ("Applied", doc.name), updated.message)
		self.assertEqual(doc.reload().activity_description, "Lead verified on follow-up.")

	def test_case_visit_rolls_back_and_can_be_reviewed(self):
		visit = self.tracing_visit()
		attempts = []

		def sharing_failed(activity, case, contexts):
			attempts.append(activity)
			links = {"activity_tech_id": activity, "case_tech_id": case}
			self.assertEqual(frappe.db.count("Activity Case", links), 1)
			self.assertEqual(
				frappe.db.count("Activity Detail", {**links, "person_tech_id": self.person.name}), 1
			)
			raise frappe.ValidationError("Simulated sharing failure")

		with patch("ucm.api.case_view.share_back", side_effect=sharing_failed):
			(failed,) = self.send(self.officer, visit)
		self.assertEqual(
			(failed.status, failed.message, failed.scope_name),
			("Failed", "Simulated sharing failure", self.a),
		)
		self.assertFalse(failed.applied_to)
		(activity,) = attempts
		self.assertFalse(frappe.db.exists("Activity", activity))
		for doctype in ("Activity Case", "Activity Detail"):
			self.assertFalse(frappe.db.exists(doctype, {"activity_tech_id": activity}))
		self.act_as(self.manager_a)
		with patch("ucm.api.case_view.share_back", side_effect=sharing_failed):
			with self.assertRaisesRegex(frappe.ValidationError, "Simulated sharing failure"):
				failed.resolve()
		self.assertFalse(frappe.db.exists("Activity", attempts[-1]))
		self.assertEqual(failed.reload().status, "Failed")
		self.assertTrue(failed.resolve())
		self.assertEqual(failed.status, "Resolved")
		self.assertEqual(frappe.db.count("Activity Detail", {"activity_tech_id": failed.applied_to}), 1)

	def test_case_visit_with_unreachable_team_keeps_all_the_work_on_the_receipt(self):
		visit = self.tracing_visit()
		team = frappe.db.get_value("Team", {"team_name": f"Contexts of {self.elsewhere}"})
		visit["values"].update(follow_up_task="Allegation of arrest", follow_up_team=team)
		tables = ("Activity", "Activity Case", "Activity Detail", "ToDo")
		before = [frappe.db.count(doctype) for doctype in tables]
		(failed,) = self.send(self.officer, visit)
		self.assertEqual(failed.status, "Failed", failed.message)
		self.assertIn("team", failed.message)
		self.assertEqual(frappe.parse_json(failed.payload)["values"], visit["values"])
		self.assertEqual([frappe.db.count(doctype) for doctype in tables], before)

	def test_case_visit_requires_access_and_case_inputs(self):
		visit = self.tracing_visit()
		count = frappe.db.count("Activity")
		(refused,) = self.send(self.elsewhere, visit)
		self.assertEqual(refused.status, "Refused", refused.message)
		self.assertFalse(refused.scope_name)
		raw = {
			**visit,
			"change_id": str(uuid.uuid4()),
			"values": {"context_tech_id": self.a, "activity_name": "Unlinked visit"},
		}
		(failed,) = self.send(self.officer, raw)
		self.assertEqual(failed.status, "Failed", failed.message)
		self.assertIn("case", failed.message)
		self.assertFalse(failed.scope_name)
		self.assertEqual(frappe.db.count("Activity"), count)

	def test_two_officers_change_different_fields_of_a_person(self):
		first = self.update(self.read(), person_mobile_phone="+41 22 555 01 01")
		second = self.update(self.read(), person_remark="Met at the registration point")
		(applied,) = self.send(self.officer, first)
		(merged,) = self.send(self.colleague, second)
		self.assertEqual((applied.status, applied.situation), ("Applied", "Unchanged"), applied.message)
		self.assertEqual(
			(merged.status, merged.situation), ("Applied", "Different fields changed"), merged.message
		)
		self.assertEqual(self.now("person_mobile_phone"), "+41 22 555 01 01")
		self.assertEqual(self.now("person_remark"), "Met at the registration point")
		# The change is filed under the person's delegation, read from the person
		self.assertEqual((merged.scope_doctype, merged.scope_name), ("Context", self.a))

	def test_two_officers_change_the_same_field(self):
		first = self.update(self.read(), person_mobile_phone="+41 22 555 01 01")
		second = self.update(self.read(), person_mobile_phone="+41 22 555 02 02")
		self.send(self.officer, first)
		(change,) = self.send(self.colleague, second)
		self.assertEqual((change.status, change.situation), ("Applied", "Same field changed"), change.message)
		self.assertEqual(self.now("person_mobile_phone"), "+41 22 555 02 02")
		self.assertEqual(
			(change.has_lost_values, change.field_changes[0].server_value), (1, "+41 22 555 01 01")
		)

	def test_a_name_in_conflict_waits_for_the_data_manager_of_the_delegation(self):
		frappe.get_doc(
			{
				"doctype": "Conflict Rule",
				"situation": "Same field changed",
				"outcome": "Hold for review",
				"reference_doctype": "Person",
				"fieldname": "person_name",
			}
		).insert()
		first = self.update(self.read(), person_name="Amina Test Dialo")
		second = self.update(
			self.read(), person_name="Aminata Test Diallo", person_remark="Name as on her card"
		)
		self.send(self.officer, first)
		(change,) = self.send(self.colleague, second)
		self.assertEqual(change.status, "Held", change.message)
		self.assertEqual((self.now("person_name"), self.now("person_remark")), ("Amina Test Dialo", None))

		# Seen by the Data Manager of the person's delegation, and by no other delegation's
		self.assertTrue(frappe.has_permission("Offline Change", "write", change, user=self.manager_a))
		self.assertFalse(frappe.has_permission("Offline Change", "read", change, user=self.manager_b))
		for manager, listed in ((self.manager_a, [change.name]), (self.manager_b, [])):
			self.act_as(manager)
			self.assertEqual(
				frappe.get_list("Offline Change", filters={"name": change.name}, pluck="name"), listed
			)

		self.act_as(self.manager_a)
		change = frappe.get_doc("Offline Change", change.name)
		next(row for row in change.field_changes if row.conflict).resolution = "Device"
		self.assertTrue(change.resolve())
		self.act_as("Administrator")
		self.assertEqual(
			(self.now("person_name"), self.now("person_remark")),
			("Aminata Test Diallo", "Name as on her card"),
		)

	def test_an_officer_of_another_delegation_changes_nothing(self):
		copy = self.read()
		(change,) = self.send(self.elsewhere, self.update(copy, person_remark="Seen from elsewhere"))
		self.assertEqual((change.status, change.situation), ("Refused", "No access"), change.message)
		self.assertIsNone(self.now("person_remark"))
		# Refused, and still filed under the person's own delegation: its Data Manager sees the attempt
		self.assertEqual(change.scope_name, self.a)
		self.assertTrue(frappe.has_permission("Offline Change", "read", change, user=self.manager_a))
		self.assertFalse(frappe.has_permission("Offline Change", "read", change, user=self.manager_b))

	def test_a_right_withdrawn_while_offline_is_withdrawn(self):
		device = self.update(self.read(), person_remark="Captured before the right was withdrawn")
		team = frappe.db.get_value("Team", {"team_name": f"Contexts of {self.officer}"})
		profile = frappe.db.get_value(
			"Team Security Profile", {"team_tech_id": team, "context_tech_id": self.a}
		)
		frappe.delete_doc("Team Security Profile", profile, force=True)
		clear_cache()
		try:
			(change,) = self.send(self.officer, device)
			self.assertEqual((change.status, change.situation), ("Refused", "No access"), change.message)
			self.assertIsNone(self.now("person_remark"))
			self.assertEqual(change.field_changes[0].device_value, "Captured before the right was withdrawn")
		finally:
			make_user(self.officer, [(self.a, "Write")])

	def test_a_change_follows_a_person_merged_while_offline(self):
		duplicate = make_person(self.a, "Amina Test Diallo")
		device = self.update(self.read(duplicate.name), person_remark="Captured on the duplicate")
		self.act_as(self.manager_a)
		merge.merge(self.person.name, duplicate.name)
		(change,) = self.send(self.officer, device)
		self.assertEqual(
			(change.status, change.situation, change.applied_to),
			("Applied", "Record replaced on server", self.person.name),
			change.message,
		)
		self.assertEqual(self.now("person_remark"), "Captured on the duplicate")
		self.assertIsNone(self.now("person_remark", duplicate.name))

	def test_a_person_registered_offline_keeps_the_name_the_device_gave(self):
		name = str(uuid.uuid7())
		create = {
			"change_id": str(uuid.uuid4()),
			"operation": "Create",
			"doctype": "Person",
			"name": name,
			"values": {"person_name": "Moussa Test Keita", "context_tech_id": self.a},
		}
		later = {
			"change_id": str(uuid.uuid4()),
			"operation": "Update",
			"doctype": "Person",
			"name": name,
			"fields": {"person_remark": {"from": None, "to": "Registered at the border point"}},
		}
		created, updated = self.send(self.officer, create, later)
		self.assertEqual(
			(created.status, created.applied_to, created.scope_name),
			("Applied", name, self.a),
			created.message,
		)
		self.assertEqual(updated.status, "Applied", updated.message)
		self.assertEqual(
			frappe.db.get_value("Person", name, ["person_name", "person_remark", "owner"]),
			("Moussa Test Keita", "Registered at the border point", self.officer),
		)
		# In a delegation the officer does not work in, the person is not registered
		elsewhere = {
			**create,
			"change_id": str(uuid.uuid4()),
			"name": str(uuid.uuid7()),
			"values": {**create["values"], "context_tech_id": self.b},
		}
		(refused,) = self.send(self.officer, elsewhere)
		self.assertIn(refused.status, ("Refused", "Failed"), refused.message)
		self.assertFalse(frappe.db.exists("Person", elsewhere["name"]))

	def test_a_delegation_holds_what_the_others_let_through(self):
		frappe.get_doc(
			{
				"doctype": "Conflict Rule",
				"situation": "Same field changed",
				"outcome": "Hold for review",
				"scope_doctype": "Context",
				"scope_name": self.b,
			}
		).insert()
		in_b = make_person(self.b, "Karim Test Haddad")
		for person, user in ((self.person, self.officer), (in_b, self.elsewhere)):
			device = self.update(self.read(person.name), person_mobile_phone="+41 22 555 03 03")
			frappe.get_doc("Person", person.name).update({"person_mobile_phone": "+41 22 555 04 04"}).save()
			(change,) = self.send(user, device)
			self.assertEqual(change.status, "Held" if person is in_b else "Applied", change.message)
