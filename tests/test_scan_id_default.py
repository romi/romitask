#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Unit tests for the default ``scan_id`` behaviour of ``RomiTask``."""

import unittest

import luigi

from romitask.task import RomiTask, ScanConfiguration


class _DummyTask(RomiTask):
    """A ``RomiTask`` subclass with no extra parameters, for tests only."""

    upstream_task = None

    def run(self):  # pragma: no cover - never executed in tests
        pass


class TestRomiTaskScanIdDefault(unittest.TestCase):
    """Test that ``scan_id`` defaults to the globally-configured scan."""

    def setUp(self):
        """Create a dummy DB and configure ``ScanConfiguration.scan``."""
        from plantdb.commons.test_database import dummy_db
        self.db = dummy_db(with_scan=True)
        self.db.connect()
        self.scan = self.db.get_scan("myscan_001")
        config = {
            "ScanConfiguration": {
                "scan": str(self.scan.db.basedir / self.scan.id),
            }
        }
        luigi.configuration.get_config().read_dict(config)

    def tearDown(self):
        """Disconnect from the dummy DB."""
        self.db.disconnect()

    def test_scan_id_defaults_to_configured_scan(self):
        """An unset ``scan_id`` uses the globally configured scan."""
        task = _DummyTask()
        self.assertEqual(str(task.scan_id), self.scan.id)

    def test_explicit_scan_id_is_kept(self):
        """An explicit ``scan_id`` is not overwritten by the default."""
        task = _DummyTask(scan_id="other_scan")
        self.assertEqual(str(task.scan_id), "other_scan")


if __name__ == "__main__":
    unittest.main()
