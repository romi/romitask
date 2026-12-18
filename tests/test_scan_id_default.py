#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Unit tests for the default ``scan_id`` behaviour of ``RomiTask``."""

import unittest

import luigi
from luigi.parameter import MissingParameterException

from romitask.task import RomiTask, ScanConfiguration


class _DummyTask(RomiTask):
    """A ``RomiTask`` subclass with no extra parameters, for tests only."""

    upstream_task = None

    def run(self):  # pragma: no cover - never executed in tests
        pass


class _NoScanDummyTask(RomiTask):
    """A ``RomiTask`` subclass only instantiated once, for a caching-free test."""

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


class TestRomiTaskScanResolutionRegression(unittest.TestCase):
    """Regression tests for the scan-resolution introduced by commit a5f1a09.

    Uses direct class-attribute configuration (as p3v's ``test_task.py`` does)
    rather than the luigi config file, which caches across tests in-process.
    """

    def setUp(self):
        """Create a dummy DB and configure ``ScanConfiguration.scan``/``.db``."""
        from plantdb.commons.test_database import dummy_db
        self.db = dummy_db(with_scan=True)
        self.db.connect()
        ScanConfiguration.scan = self.db.get_scan("myscan_001")
        ScanConfiguration.db = self.db
        self.scan = ScanConfiguration.scan

    def tearDown(self):
        """Clean up after test."""
        del ScanConfiguration.scan
        del ScanConfiguration.db
        self.db.disconnect()

    def test_constructor_without_configured_scan_does_not_raise(self):
        """Constructing a task with no configured scan must not raise.

        Regression: ``RomiTask.__init__`` used to force ``ScanConfiguration().scan``
        unconditionally, raising ``MissingParameterException`` when no scan was
        configured (e.g. constructing a task purely to test its helpers).
        """
        from unittest import mock

        with mock.patch("romitask.task.ScanConfiguration") as sc:
            type(sc.return_value).scan = mock.PropertyMock(
                side_effect=MissingParameterException)
            task = _NoScanDummyTask()
        self.assertEqual(str(task.scan_id), "")

    def test_output_resolves_scan_from_configured_scan_db(self):
        """``RomiTask.output()`` with an auto-filled ``scan_id`` must resolve the scan.

        Regression: an auto-filled ``scan_id`` used to route ``output()`` through the
        module-level ``db`` global (``None`` outside a pipeline run), raising
        ``AttributeError: 'NoneType' object has no attribute 'get_scan'``.
        """
        from unittest import mock

        task = _DummyTask()
        self.assertEqual(str(task.scan_id), self.scan.id)
        with mock.patch("romitask.task.FilesetTarget") as FT:
            task.output()
        self.assertEqual(FT.call_count, 1)
        resolved_scan = FT.call_args[0][0]
        self.assertIsNotNone(resolved_scan)
        self.assertEqual(resolved_scan.id, self.scan.id)


if __name__ == "__main__":
    unittest.main()
