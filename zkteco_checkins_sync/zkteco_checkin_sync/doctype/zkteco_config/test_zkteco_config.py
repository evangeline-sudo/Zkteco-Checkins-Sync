# Copyright (c) 2025, osama.ahmed@deliverydevs.com and Contributors
# See license.txt

import importlib
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import now_datetime

from zkteco_checkins_sync import hooks as app_hooks
from zkteco_checkins_sync.zkteco_checkin_sync.doctype.zkteco_config import zkteco_config


class TestZKTecoConfig(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		cfg = frappe.get_single("ZKTeco Config")
		self._orig_config = {
			"enable_sync": cfg.enable_sync,
			"username": cfg.username,
			"password": cfg.get_password("password", raise_exception=False) if cfg.password else None,
			"server_ip": cfg.server_ip,
			"server_port": cfg.server_port,
			"seconds": cfg.seconds,
			"token": cfg.token,
		}
		self._created_checkins = []
		self._created_employees = []
		frappe.cache.delete_value("zkteco_last_sync_run")

	def tearDown(self):
		for name in self._created_checkins:
			if frappe.db.exists("Employee Checkin", name):
				frappe.delete_doc("Employee Checkin", name, force=True, ignore_permissions=True)
		for emp in self._created_employees:
			if frappe.db.exists("Employee", emp):
				frappe.delete_doc("Employee", emp, force=True, ignore_permissions=True)

		cfg = frappe.get_single("ZKTeco Config")
		for field, value in self._orig_config.items():
			cfg.set(field, value)
		cfg.flags.ignore_mandatory = True
		cfg.save(ignore_permissions=True)
		frappe.cache.delete_value("zkteco_last_sync_run")
		frappe.db.commit()
		super().tearDown()

	def _create_test_employee(self):
		existing = frappe.db.get_value("Employee", {"status": "Active"}, "name")
		if existing:
			return existing

		company = frappe.db.get_value("Company", {}, "name")
		if not company:
			company = frappe.get_doc(
				{
					"doctype": "Company",
					"company_name": "ZKTeco Test Company",
					"abbr": "ZTC",
					"default_currency": "USD",
				}
			).insert(ignore_permissions=True).name

		gender = frappe.db.get_value("Gender", {}, "name")
		if not gender:
			gender = frappe.get_doc({"doctype": "Gender", "gender": "Other"}).insert(ignore_permissions=True).name

		emp_data = {
			"doctype": "Employee",
			"first_name": "ZKTeco",
			"last_name": "Test",
			"company": company,
			"gender": gender,
			"date_of_birth": "1990-01-01",
			"date_of_joining": "2020-01-01",
			"status": "Active",
		}
		if frappe.db.has_column("Employee", "custom_id"):
			emp_data["custom_id"] = "ZKTEST001"

		emp = frappe.get_doc(emp_data).insert(ignore_permissions=True).name
		self._created_employees.append(emp)
		frappe.db.commit()
		return emp

	def test_hooks_scheduler_is_static_and_import_safe(self):
		expected = {
			"all": [
				"zkteco_checkins_sync.zkteco_checkin_sync.doctype.zkteco_config.zkteco_config.cleanup_scheduler_check"
			],
			"cron": {
				"* * * * *": [
					"zkteco_checkins_sync.zkteco_checkin_sync.doctype.zkteco_config.zkteco_config.scheduled_sync"
				]
			},
		}
		self.assertEqual(app_hooks.scheduler_events, expected)
		with patch("frappe.get_single", side_effect=RuntimeError("object is not bound")):
			reloaded = importlib.reload(app_hooks)
			self.assertEqual(reloaded.scheduler_events, expected)

	def test_zkteco_config_load_and_save(self):
		cfg = frappe.get_single("ZKTeco Config")
		cfg.enable_sync = 1
		cfg.username = "zkadmin"
		cfg.password = "zkpass"
		cfg.server_ip = "192.168.1.50"
		cfg.server_port = "8080"
		cfg.seconds = "300"
		cfg.save(ignore_permissions=True)

		reloaded = frappe.get_single("ZKTeco Config")
		self.assertEqual(reloaded.enable_sync, 1)
		self.assertEqual(reloaded.server_ip, "192.168.1.50")
		self.assertEqual(reloaded.server_port, "8080")
		self.assertEqual(reloaded.seconds, "300")

	def test_scheduled_sync_disabled_does_not_run(self):
		cfg = frappe.get_single("ZKTeco Config")
		cfg.enable_sync = 0
		cfg.save(ignore_permissions=True)

		with patch.object(zkteco_config, "sync_zkteco_transactions") as mock_sync:
			zkteco_config.scheduled_sync()
			mock_sync.assert_not_called()

	def test_scheduled_sync_respects_all_intervals(self):
		cfg = frappe.get_single("ZKTeco Config")
		cfg.enable_sync = 1
		cfg.username = "zkadmin"
		cfg.password = "zkpass"
		cfg.server_ip = "192.168.1.50"
		cfg.server_port = "8080"

		for seconds in (10, 30, 60, 120, 300, 600, 900, 1800, 3600):
			cfg.seconds = str(seconds)
			cfg.save(ignore_permissions=True)
			frappe.cache.delete_value("zkteco_last_sync_run")

			base_time = now_datetime()
			too_soon = base_time - timedelta(seconds=max(1, seconds - 10))
			due_time = base_time - timedelta(seconds=seconds)

			with patch.object(zkteco_config, "sync_zkteco_transactions") as mock_sync:
				frappe.cache.set_value("zkteco_last_sync_run", too_soon)
				zkteco_config.scheduled_sync()
				mock_sync.assert_not_called()

				frappe.cache.set_value("zkteco_last_sync_run", due_time)
				zkteco_config.scheduled_sync()
				mock_sync.assert_called_once()

	def test_sync_lock_prevents_overlapping_execution(self):
		cfg = frappe.get_single("ZKTeco Config")
		cfg.enable_sync = 1
		cfg.username = "zkadmin"
		cfg.password = "zkpass"
		cfg.server_ip = "192.168.1.50"
		cfg.server_port = "8080"
		cfg.token = "dummy-token"
		cfg.save(ignore_permissions=True)

		lock = frappe.cache.lock(frappe.cache.make_key("zkteco_sync_lock"), timeout=30)
		self.assertTrue(lock.acquire(blocking=False))
		try:
			with patch.object(zkteco_config, "fetch_zkteco_transactions") as mock_fetch:
				result = zkteco_config.sync_zkteco_transactions()
				self.assertFalse(result)
				mock_fetch.assert_not_called()
		finally:
			lock.release()

	def test_create_employee_checkin_and_duplicate_prevention(self):
		employee = self._create_test_employee()
		punch_dt = now_datetime().replace(microsecond=0)
		txn = {
			"id": 9001,
			"emp_code": employee,
			"punch_time": punch_dt.strftime("%Y-%m-%d %H:%M:%S"),
			"punch_state": "0",
			"terminal_alias": "Main_Entrance",
		}

		self.assertTrue(zkteco_config.create_employee_checkin(txn))
		created = frappe.get_all(
			"Employee Checkin",
			filters={"employee": employee, "device_id": "Main_Entrance (ZKTeco-9001)"},
			pluck="name",
		)
		self.assertEqual(len(created), 1)
		self._created_checkins.extend(created)

		# Exact duplicate transaction is recognized and not duplicated
		self.assertTrue(zkteco_config.create_employee_checkin(txn))
		self.assertEqual(
			frappe.db.count("Employee Checkin", {"employee": employee}),
			1,
		)

		# Same transaction within +-5s window is recognized by get_value filter dict
		near_txn = {**txn, "punch_time": (punch_dt + timedelta(seconds=3)).strftime("%Y-%m-%d %H:%M:%S")}
		self.assertTrue(zkteco_config.create_employee_checkin(near_txn))
		self.assertEqual(
			frappe.db.count("Employee Checkin", {"employee": employee}),
			1,
		)

		# Distinct transaction outside +-5s window creates a new checkin
		later_txn = {
			**txn,
			"id": 9002,
			"punch_state": "1",
			"punch_time": (punch_dt + timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S"),
		}
		self.assertTrue(zkteco_config.create_employee_checkin(later_txn))
		later_created = frappe.get_all(
			"Employee Checkin",
			filters={"employee": employee, "device_id": "Main_Entrance (ZKTeco-9002)"},
			pluck="name",
		)
		self.assertEqual(len(later_created), 1)
		self._created_checkins.extend(later_created)
		self.assertEqual(frappe.db.count("Employee Checkin", {"employee": employee}), 2)
