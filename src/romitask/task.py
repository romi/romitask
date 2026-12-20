#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# romitask - Task handling tools for the ROMI project
#
# Copyright (C) 2018-2019 Sony Computer Science Laboratories
# Authors: D. Colliaux, T. Wintz, P. Hanappe
#
# This file is part of romitask.
#
# romitask is free software: you can redistribute it
# and/or modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation, either
# version 3 of the License, or (at your option) any later version.
#
# romitask is distributed in the hope that it will be
# useful, but WITHOUT ANY WARRANTY; without even the implied
# warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with romitask.  If not, see
# <https://www.gnu.org/licenses/>.
# ------------------------------------------------------------------------------

"""
# Task Management System for ROMI Project

A comprehensive task management framework that provides base classes and utilities for defining, executing, and managing data processing tasks in the ROMI (RObot for MIcrofarm) project.
This module implements a dependency-aware task system with database integration for managing plant imaging and analysis workflows.

## Key Features

- Task dependency management through upstream task declarations
- File and dataset existence verification
- Database-integrated file management system
- Parameter handling with serialization support
- Task hierarchy support with base classes for:
    * Generic tasks (RomiTask)
    * File processing tasks (FileByFileTask)
    * Dataset verification tasks
    * File existence checking
- Clean-up utilities for managing task outputs
- Virtual plant object handling
- Error handling and failure management

## Usage Examples

```python
>>> # Creating a simple task
>>> class MyProcessingTask(RomiTask):
...     upstream_task = "PreviousTask"
...
...     def requires(self):
...         return {"previous": self.upstream_task()}
...
...     def run(self):
...         # Task implementation
...         pass

>>> # Using the file management system
>>> class MyFileTask(FileByFileTask):
...     query = "SELECT * FROM files"
...     type = "process"
...
...     def f(self, file):
...         # Process individual file
...         return processed_data
```
"""

import concurrent.futures
import glob
import json
import os.path
from json import JSONDecodeError
from pathlib import Path
from shutil import rmtree
from typing import Iterable

import luigi
from luigi.parameter import MissingParameterException
from tqdm import tqdm

import plantdb.commons.fsdb.core
from plantdb.commons.fsdb.core import FSDB
from plantdb.commons.fsdb.exceptions import FilesetExistsError
from plantdb.commons.fsdb.exceptions import NotAnFSDBError
from plantdb.commons.fsdb.validation import _is_fsdb
from plantdb.commons.io import read_json
from plantdb.commons.io import write_json
from romitask.log import get_logger
from romitask.utils import ask_confirmation

logger = get_logger(__name__)
db = None


def _lazy_fsdb() -> bool:
    """Use lazy FSDB scan loading by default, disable with ``ROMI_DB_LAZY=0``."""
    return os.getenv("ROMI_DB_LAZY", "1") != "0"


def _no_auth_fsdb() -> bool:
    """Use the no-authentication FSDB session manager by default, disable with ``ROMI_DB_NOAUTH=0``."""
    return os.getenv("ROMI_DB_NOAUTH", "1") != "0"


class FSDBParameter(luigi.Parameter):
    """A custom Luigi Parameter for handling FSDB objects.

    This parameter class extends Luigi's basic Parameter to support passing FSDB
    objects directly as parameters to Luigi tasks.
    """

    def parse(self, db_path):
        """Parse the parameter value.

        If the value is a string, attempt to reconstruct an FSDB object.
        Otherwise, return the value directly.

        Parameters
        ----------
        db_path : plantdb.commons.fsdb.FSDB
            The value to be parsed, either a string path or an FSDB object.

        Returns
        -------
        plantdb.commons.fsdb.FSDB
            An FSDB object if the input was a string path to a valid FSDB,
            otherwise the unmodified input value.
        """
        if db_path is None:
            return None
        if isinstance(db_path, str):
            # Try to interpret the string as a path to an FSDB
            db_path = Path(db_path)

        if not db_path.exists():
            raise ValueError(f"Given path {db_path} does not exist")
        if not db_path.is_dir():
            raise NotADirectoryError(f"Given path {db_path} is not a directory")
        if not _is_fsdb(db_path):
            raise NotAnFSDBError(f"Given path {db_path} is not an FSDB")

        db = FSDB(db_path, no_auth=_no_auth_fsdb(), lazy=_lazy_fsdb())
        db.connect()
        return db

    def serialize(self, db):
        """Serialize the parameter value to a string.

        For FSDB objects, converts to a string representation of the base directory path.
        For other values, uses the default string conversion.

        Parameters
        ----------
        db : plantdb.commons.fsdb.FSDB
            The value to be serialized, preferably an FSDB object.

        Returns
        -------
        str
            String representation of the value, which for FSDB objects is the path.
        """
        if db is not None:
            return str(db.path())
        else:
            return None


class ScanParameter(luigi.Parameter):
    """Register a ``luigi.Parameter`` object to access `plantdb.commons.fsdb.Scan` class.

    Override the default implementation methods ``parse`` & ``serialize``.

    Notes
    -----
    The ``parse`` method connect to the given path to a ``plantdb.commons.fsdb.FSDB`` database.
    """

    def parse(self, scan_path):
        """Convert the scan path to a ``plantdb.commons.fsdb.Scan`` object.

        Override the default implementation method for specialized parsing.

        Parameters
        ----------
        scan_path : str
            The value to parse, here the path to an ``plantdb.commons.fsdb.Scan`` dataset.

        Returns
        -------
        plantdb.commons.fsdb.Scan
            The object corresponding to given path.

        Notes
        -----
        Uses given path, e.g. ``/db/root/path/scan_id``, to defines:
          - the database root dir with ``/db/root/path``
          - the scan dataset id with ``scan_id``

        If the given scan dataset id does not exist, it is created.
        """
        from plantdb.commons.fsdb.core import FSDB
        global db
        path = scan_path.rstrip('/')
        path = path.split('/')
        # Defines the database root dir
        db_path = '/'.join(path[:-1])
        # Defines the scan dataset id
        scan_id = path[-1]
        # create & connect to `db` if not defined:
        if db is None:  # TODO: cannot change DB during run...
            no_auth = _no_auth_fsdb()
            db = FSDB(db_path, no_auth=no_auth, lazy=_lazy_fsdb())
            db.connect()
            if not no_auth:
                db.login(username=os.getenv("ROMI_DB_USER"), password=os.getenv("ROMI_DB_PASSWORD"))
        # Get the scan dataset object or create one & return it
        if db.scan_exists(scan_id):
            scan = db.get_scan(scan_id)
        else:
            scan = db.create_scan(scan_id)
        return scan

    def serialize(self, scan):
        """Converts ``plantdb.commons.fsdb.Scan`` in its path.

        Opposite of ``parse()``.

        Parameters
        ----------
        scan : plantdb.commons.fsdb.Scan
            The value to serialize, here a ``plantdb.commons.fsdb.Scan`` object.

        Returns
        -------
        str
            The path to the corresponding ``plantdb.commons.fsdb.Scan`` object.
        """
        db_path = scan.db.basedir
        scan_id = scan.id
        return str(db_path / scan_id)


class FSDBConfiguration(luigi.Config):
    """Configuration for a ``plantdb.commons.fsdb.FSBD`` database.

    Attributes
    ----------
    scan : plantdb.commons.fsdb.FSBD
        The database to use for configuration.

    Examples
    --------
    >>> from romitask.task import FSDBConfiguration
    >>> from plantdb.commons.test_database import dummy_db
    >>> # - First, let's create a dummy FSDB database to play with:
    >>> db = dummy_db()
    >>> db.connect()
    >>> db_cfg = FSDBConfiguration(db)
    >>> type(db_cfg.db)
    plantdb.commons.fsdb.FSDB
    """
    db = FSDBParameter()


class ScanConfiguration(luigi.Config):
    """Configuration for a ``plantdb.commons.fsdb.Scan`` scan dataset.

    Attributes
    ----------
    scan : plantdb.commons.fsdb.Scan
        The scan dataset to use for configuration.

    Examples
    --------
    >>> from romitask.task import ScanConfiguration
    >>> from plantdb.commons.test_database import dummy_db
    >>> # - First, let's create a dummy FSDB database to play with:
    >>> db = dummy_db()
    >>> db.connect()
    >>> scan = db.create_scan("007")  # Add a `Scan` named `007` to the `FSDB` instance
    >>> scan_cfg = ScanConfiguration(scan)
    >>> type(scan_cfg.scan)
    plantdb.commons.fsdb.Scan
    """
    scan: plantdb.commons.fsdb.core.Scan = ScanParameter()


class FilesetTarget(luigi.Target):
    """Subclass ``luigi.Target`` for ``Fileset`` as defined in romitask ``plantdb.commons.fsdb.FSDB`` API.

    A ``FilesetTarget`` is used by ``luigi.Task`` (or subclass) methods:
     * ``requires`` to assert the existence of the ``Fileset`` prior to starting the task;
     * ``output`` to create a ``Fileset`` after running a task.

    Attributes
    ----------
    db : plantdb.commons.fsdb.FSDB
        An ``FSDB`` database instance.
    scan : plantdb.commons.fsdb.Scan
        A ``Scan`` dataset instance within ``db``.
    fileset_id : str
        Name of the target ``Fileset`` instance within ``scan``.

    Notes
    -----
    A luigi ``Target`` subclass requires to implement the ``exists`` method.

    Examples
    --------
    >>> from romitask.task import FilesetTarget
    >>> from plantdb.commons.fsdb import FSDB
    >>> from plantdb.commons.test_database import dummy_db
    >>> # - First, let's create a dummy FSDB database to play with:
    >>> db = dummy_db()
    >>> db.connect()
    >>> scan = db.create_scan("007")  # Add a `Scan` named `007` to the `FSDB` instance
    >>> fs = scan.create_fileset("required_fs")  # Add a `Fileset` named `required_fs` to the `Scan` instance

    >>> # - Now let's use `FilesetTarget` to check if a given `Fileset` exists in the FSDB (as used in Tasks `require` methods):
    >>> fst = FilesetTarget(scan, "required_fs")
    >>> fst.exists()  # `Fileset` exist but is empty
    False

    >>> # - Add a dummy test file to the `Fileset`:
    >>> fs.create_file('dummy_test_file')
    >>> fst.exists()  # `Fileset` exist and is not empty
    True

    >>> # - Now let's use `FilesetTarget` to create a new `Fileset` (as used in Tasks `output` methods):
    >>> out_fst = FilesetTarget(scan, "output_fs")
    >>> out_fs = out_fst.create()
    >>> type(out_fs)
    plantdb.commons.fsdb.Fileset
    >>> print(out_fs.id)
    'output_fs'

    """

    def __init__(self, scan, fileset_id):
        """FilesetTarget constructor.

        Parameters
        ----------
        scan : plantdb.commons.fsdb.Scan
            The ``Scan`` dataset instance where to find/create the ``Fileset``.
        fileset_id : str
            Name of the target ``Fileset``.

        """
        self.db = scan.db
        self.scan = scan
        self.fileset_id = fileset_id

    def create(self):
        """Creates a ``Fileset`` using the ``plantdb`` FSDB API.

        The name of the created ``Fileset`` is given by ``self.fileset_id``.

        Returns
        -------
        plantdb.commons.fsdb.Fileset
            The created `Fileset` instance.
        """
        return self.scan.create_fileset(self.fileset_id)

    def exists(self):
        """Assert the target ``Fileset`` exists.

        Returns
        -------
        bool
            ``True`` if the target fileset exists and is not empty, else ``False``.
        """
        return self.scan.fileset_exists(self.fileset_id) and len(self.scan.get_fileset(self.fileset_id).get_files()) > 0

    def get(self):
        """Returns the target ``Fileset`` instance.

        Returns
        -------
        plantdb.commons.fsdb.Fileset
            The fetched ``Fileset`` instance.
        """
        return self.scan.get_fileset(self.fileset_id)


class RomiTask(luigi.Task):
    """ROMI implementation of a ``luigi.Task``, working with the ``plantdb.commons.db.DB`` API.

    Attributes
    ----------
    upstream_task : luigi.TaskParameter
        The upstream task.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) to use to get, or create, the ``FilesetTarget``.
        If unspecified (default), the current active scan will be used.

    Notes
    -----
    The task parameters are exported automatically as fileset metadata.

    The task name is also exported automatically as fileset metadata, under a 'task_name' entry.
    """
    upstream_task = luigi.TaskParameter()
    scan_id = luigi.Parameter(default="")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only default the scan_id once luigi has merged config-file & CLI values
        # (beforehand an unset `scan_id` would clobber a config value such as
        # `[ModelFilesetExists] scan_id = "models"` with the active scan id).
        if not self.scan_id:  # unset → use the globally configured scan
            try:
                self.scan_id = ScanConfiguration().scan.id
                # Keep luigi's parameter dict in sync so `to_str_params()` /
                # `output()` see the resolved value (post-super assignment alone
                # only sets the attribute, not `param_kwargs`).
                self.param_kwargs["scan_id"] = self.scan_id
            except MissingParameterException:
                pass  # no globally configured scan → keep the default ""

    def requires(self):
        """Specify dependencies to other Task object.

        This method will be overridden by the classes inheriting ``RomiTask``.

        Returns
        -------
        luigi.TaskParameter
            The upstream task.
        """
        return self.upstream_task()

    def input_file(self, file_id=None, suffix=None):
        """Helper method to get a file from the input fileset.

        Parameters
        ----------
        file_id : str, optional
            Name of the input file. Defaults to ``None``.
        suffix : str, optional
            A suffix of the input file name. Defaults to ``None``.

        Returns
        -------
        plantdb.commons.db.File
            The input file.
        """
        return self.upstream_task().output_file(file_id, suffix=suffix, create=False)

    def output(self):
        """Defines the returned ``Target``, for a ``RomiTask`` it is a ``FileSetTarget``.

        The fileset ID being the task ID.

        Returns
        -------
        FilesetTarget
            A set of file(s) in the ???

        Notes
        -----
        The task parameters are exported automatically as fileset metadata, under a 'task_params' entry.

        The task name is also exported automatically as fileset metadata, under a 'task_name' entry.
        """
        # Get the `Fileset` id from the `task_id` attribute generated by `luigi.Task`
        # Can be overriding in inheriting class as for the `Visualization` task
        # This will be used as DIRECTORY NAME!
        fileset_id = self.task_id

        if str(self.scan_id) == "":
            fs_target = FilesetTarget(ScanConfiguration().scan, fileset_id)
        else:
            # Resolve the DB from the globally-configured scan (its scan's own DB),
            # falling back to the module-level pipeline `db` set by the runner.
            try:
                _db = ScanConfiguration().scan.db
            except MissingParameterException:
                _db = db
            fs_target = FilesetTarget(_db.get_scan(self.scan_id), fileset_id)

        try:
            fs = fs_target.create()  # create the fileset
        except FilesetExistsError:
            fs = fs_target.get()  # get the fileset
        # Export all the task parameters as a dictionary:
        params = dict(self.to_str_params(only_significant=False, only_public=False))

        # Try to fix empty "scan_id":
        if params["scan_id"] == "":
            params["scan_id"] = fs.get_scan().get_id()

        # Check if it needs JSON parsing:
        for k in params.keys():
            try:
                params[k] = json.loads(params[k])
            except KeyError:
                continue
            except JSONDecodeError:
                continue

        # Save the task parameter as fileset metadata under "task_params":
        fs.set_metadata("task_params", params)
        # Save the task name as fileset metadata under "task_name":
        fs.set_metadata("task_name", self.get_task_name())
        return fs_target

    def output_file(self, file_id=None, suffix=None, create=True):
        """Helper method to create & get a file from the output fileset.

        Parameters
        ----------
        file_id : str, optional
            Name of the output file. Defaults to ``None``.
        suffix : str, optional
            Add a suffix to the output file name. Defaults to ``None``.
        create : bool, optional
            Define if the output file should be created. Defaults to ``True``

        Returns
        -------
        plantdb.commons.fsdb.File
            The (created) output file.
        """
        if file_id is None:
            file_id = self.get_task_name()
        if suffix is not None:
            file_id += suffix

        try:
            f = self.output().get().create_file(file_id)
        except IOError:
            f = self.output().get().get_file(file_id)
        return f

    def get_task_name(self):
        """Helper method to get the name of the current task.

        Returns
        -------
        str
            The name of the current task.
        """
        return self.get_task_family().split('.')[-1]


class DatasetExists(RomiTask):
    """A task that require a given dataset id (scan name) to exist.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter
        The dataset id (scan name) that should exist.

    See Also
    --------
    romitask.task.RomiTask
    """
    upstream_task = None  # override default attribute from ``RomiTask``
    scan_id = luigi.Parameter()

    def requires(self):
        """Require nothing."""
        return []

    def output(self):
        """Returns nothing."""
        return None

    def complete(self):
        """Indicate the task as complete."""
        return False  # there is no output

    def run(self):
        """Check the dataset exist.

        Raises
        ------
        OSError
            If the `scan_id` does not exist.
        """
        db = ScanConfiguration().scan.db
        if db.get_scan(self.scan_id) is None:
            raise OSError(f"Scan {self.scan_id} does not exist!")
        return


class FilesetExists(RomiTask):
    """A task that require a given fileset id to exist.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) where to get the ``Fileset``.
    fileset_id : luigi.Parameter
        The name of the fileset that should exist.

    See Also
    --------
    romitask.task.RomiTask
    """
    upstream_task = None  # override default attribute from ``RomiTask``
    fileset_id = luigi.Parameter()

    def requires(self):
        """Require nothing."""
        return []

    def output(self):
        """The output of the task is the fileset."""
        self.task_id = self.fileset_id  # name the task using the fileset
        return super().output()

    def run(self):
        """Check the fileset exist.

        Raises
        ------
        OSError
            If the `fileset_id` does not exist.
        """
        if self.output().get() is None:
            raise OSError(f"Fileset {self.fileset_id} does not exist!")
        return


class ImagesFilesetExists(FilesetExists):
    """Task to assert the presence of a fileset containing the *images*.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) where to get the ``Fileset``.
    fileset_id : luigi.Parameter
        Name of the fileset containing the images.
        Defaults to `'images'`.
    """
    fileset_id = luigi.Parameter(default="images")


class ModelFilesetExists(FilesetExists):
    """Task to assert the presence of a fileset containing the *trained weight model* for CNN prediction.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) where to get the ``Fileset``.
    fileset_id : luigi.Parameter
        Name of the fileset containing the trained weight model.
        Defaults to `'models'`.
    """
    fileset_id = luigi.Parameter(default="models")


class Segmentation2DGroundTruthFilesetExists(FilesetExists):
    """Task to assert the presence of a fileset containing the *ground-truth images* for CNN training.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) where to get the ``Fileset``.
    fileset_id : luigi.Parameter
        Name of the fileset containing the ground-truth images.
        Defaults to `'Segmentation2DGroundTruth'`.
    """
    fileset_id = luigi.Parameter(default="Segmentation2DGroundTruth")


class FileExists(RomiTask):
    """A task that require a given file id to exist.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The dataset id (scan name) where to get the ``Fileset``.
    fileset_id : luigi.Parameter
        Name of the fileset where to find the file.
    file_id : luigi.Parameter
        Name of the file that should exist.

    See Also
    --------
    romitask.task.RomiTask
    """
    upstream_task = None  # override default attribute from ``RomiTask``
    fileset_id = luigi.Parameter()
    file_id = luigi.Parameter()

    def requires(self):
        """Require nothing."""
        return []

    def output(self):
        """The output of the task is the fileset."""
        self.task_id = self.fileset_id  # name the task using the fileset
        return super().output()

    def output_file(self, file_id=None, create=False):
        """The output file should exist."""
        if file_id is None:
            file_id = self.file_id
        return super().output_file(file_id, create=False)

    def run(self):
        """Check the fileset and files exist.

        Raises
        ------
        OSError
            If the `fileset_id` does not exist.
        OSError
            If the `file_id` does not exist.
        """
        if self.output().get() is None:
            raise OSError(f"Fileset {self.fileset_id} does not exist")
        if self.output().get().get_file(self.file_id) is None:
            raise OSError(f"File {self.fileset_id}/{self.file_id} does not exist")
        return


class VirtualPlantObj(FileExists):
    """The VirtualPlantObj task returns a 3D plant model file.

    The 3D model should be stored as '.obj' and '.mtl' files.

    Use as follows, using ``VirtualScan`` as an example:

    .. code-block::

        [VirtualScan]
        obj_fileset = "VirtualPlantObj"

    This example will seek for the default file with ID VirtualPlant in the fileset
    VirtualPlant in the active scan directory.

    These default values can be overriden as follows:

    .. code-block::

        [VirtualPlantObj]
        scan_id = "AnotherScan"
        fileset_id = "AnotherFileset"
        fileset_id_prefix = "AnotherFilesetPrefix"
        file_id = "FileID"

        [VirtualScan]
        obj_fileset = "VirtualPlantObj"

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id: luigi.Parameter, optional
        The scan id where to look for the fileset.
        If unspecified (default), the current active scan will be used.
    fileset_id: luigi.Parameter, optional
        The ID of the fileset to use.
        Defaults to "VirtualPlant".
    fileset_id_prefix: luigi.Parameter, optional
        If the ID of the fileset cannot be provided, a prefix can be an alternative to search for a fileset id.
        Defaults to "VirtualPlant".
    file_id : luigi.Parameter, optional
        The ID of the file to use.
        Defaults to "VirtualPlant".

    """
    scan_id = luigi.Parameter(default="")
    fileset_id = luigi.Parameter(default="VirtualPlant")
    fileset_id_prefix = luigi.Parameter(default="VirtualPlant")
    file_id = luigi.Parameter(default="VirtualPlant")

    def output(self):
        """Return the fileset containing the model files."""
        if self.scan_id == "":
            scan = ScanConfiguration().scan
        else:
            scan = db.get_scan(self.scan_id)

        t = FilesetTarget(scan, self.fileset_id)
        if not t.exists():  # backup solution : search for a fileset id beginning with a specific prefix
            filesets_with_prefix = [f for f in scan.get_filesets() if f.id.startswith(self.fileset_id_prefix)]
            if len(filesets_with_prefix) == 0:
                raise FileNotFoundError(f"Fileset with {self.fileset_id_prefix} prefix does not exist")
            elif len(filesets_with_prefix) > 1:
                raise ValueError(f"Two or more Filesets with {self.fileset_id_prefix} prefix found")
            else:
                self.fileset_id = filesets_with_prefix[0].id
                t = FilesetTarget(scan, self.fileset_id)

        fs = t.get()

        params = dict(self.to_str_params(only_significant=False, only_public=False))
        for k in params.keys():
            try:
                params[k] = json.loads(params[k])
            except KeyError:
                continue
            except JSONDecodeError:
                continue
        fs.set_metadata("task_params", params)

        self.task_id = self.fileset_id
        return t


class FileByFileTask(RomiTask):
    """Abstract task to sequentially apply a function to each ``File`` of a ``Fileset``.

    Attributes
    ----------
    upstream_task : luigi.TaskParameter
        The upstream task.
    scan_id : luigi.Parameter, optional
        The scan id to use to get or create the ``FilesetTarget``.
        If unspecified (default), the current active scan will be used.
    query : luigi.DictParameter, optional
        A filtering dictionary to apply on input ```Fileset`` metadata.
        Key(s) and value(s) must be found in metadata to select the ``File``.
        By default, no filtering is performed, all inputs are used.
    type : None
        ???
    reader : None
        ???
    writer : None
        ???

    Notes
    -----
    Input `File`s metadata are copied to the target/output `File`s metadata.

    """
    query = luigi.DictParameter(default={})
    type = None  # ???
    reader = None  # ???
    writer = None  # ???

    def f(self, f, outfs):
        """Function applied to every file in the fileset must return a file object.

        Parameters
        ----------
        f: plantdb.commons.fsdb.FSDB.File
            Input file.
        outfs: plantdb.commons.fsdb.FSDB.Fileset
            Output fileset.

        Returns
        -------
        plantdb.commons.fsdb.FSDB.File
            Tis file must be created in `outfs`.
        """
        raise NotImplementedError

    def run(self):
        """Run the task on every `File`s from a `Fileset` that fulfill the ``query``."""
        input_fileset = self.input().get()
        output_fileset = self.output().get()

        in_files = input_fileset.get_files(query=self.query)
        logger.debug(f"Got {len(in_files)} input files:")
        logger.debug(f"{', '.join([f.id for f in in_files])}")
        logger.debug(f"Got a filtering query: '{self.query}'.")

        for fi in tqdm(in_files, unit="file"):
            outfi = self.f(fi, output_fileset)
            if outfi is not None:
                m = fi.get_metadata()
                outm = outfi.get_metadata()
                outfi.set_metadata({**m, **outm})
        return


class ParallelFileTask(RomiTask):
    """Abstract task to parallelly apply a function to each ``File`` of a ``Fileset``.

    Attributes
    ----------
    upstream_task : luigi.TaskParameter
        The upstream task.
    scan_id : luigi.Parameter, optional
        The scan id to use to get or create the ``FilesetTarget``.
        If unspecified (default), the current active scan will be used.
    query : luigi.DictParameter, optional
        A filtering dictionary to apply on input ```Fileset`` metadata.
        Key(s) and value(s) must be found in metadata to select the ``File``.
        By default, no filtering is performed, all inputs are used.
    n_workers : luigi.IntParameter, optional
        Number of worker threads to use for parallel processing.
        Defaults to ``-1``, which uses the default ``ThreadPoolExecutor`` behavior.
    parallel : luigi.BoolParameter, optional
        Flag to enable/disable parallel processing.
        Defaults to ``True``.

    Notes
    -----
    Input `File`s metadata are copied to the target/output `File`s metadata.
    This task runs the processing in parallel using ``ThreadPoolExecutor``.

    """
    query = luigi.DictParameter(default={})
    n_workers = luigi.IntParameter(default=-1)
    parallel = luigi.BoolParameter(default=True)

    def f(self, f, outfs):
        """Function applied to every file in the fileset must return a file object.

        Parameters
        ----------
        f: plantdb.commons.fsdb.FSDB.File
            Input file.
        outfs: plantdb.commons.fsdb.FSDB.Fileset
            Output fileset.

        Returns
        -------
        plantdb.commons.fsdb.FSDB.File
            This file must be created in `outfs`.
        """
        raise NotImplementedError

    def run(self, input_fileset, output_fileset):
        """Run the task on every `File`s from a `Fileset` that fulfill the ``query`` in parallel."""
        in_files = input_fileset.get_files(query=self.query)
        logger.debug(f"Got {len(in_files)} input files:")
        logger.debug(f"{', '.join([f.id for f in in_files])}")
        logger.debug(f"Got a filtering query: '{self.query}'.")

        # Helper function for parallel processing
        def _process_file(fi):
            outfi = self.f(fi, output_fileset)
            if outfi is not None:
                m = fi.get_metadata()
                outm = outfi.get_metadata()
                outfi.set_metadata({**m, **outm})
            return outfi

        self.n_workers = None if self.n_workers == -1 else self.n_workers
        self.parallel = self.n_workers != 1
        if not self.parallel:
            # Sequential processing when parallel is disabled
            for fi in tqdm(in_files, unit="file"):
                _process_file(fi)
        else:
            # Parallel processing
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.n_workers) as executor:
                list(tqdm(executor.map(_process_file, in_files),
                          total=len(in_files), unit="file"))

        return


@RomiTask.event_handler(luigi.Event.FAILURE)
def mourn_failure(task, exception):
    """In the case of failure of a task, remove the corresponding fileset from the database.

    Parameters
    ----------
    task : RomiTask
        The task which has failed.
    exception : Exception
        The exception raised by the failure.
    """
    # Log the failure:
    logger.critical(exception)
    # Delete the task fileset:
    # output_fileset = task.output().get()
    # scan = task.output().get().scan
    # scan.delete_fileset(output_fileset.id)


class DummyTask(RomiTask):
    """A dummy task.

    Does nothing and requires nothing.

    Attributes
    ----------
    upstream_task : None
        No upstream task is required.
    scan_id : luigi.Parameter, optional
        The scan id to use to get or create the ``FilesetTarget``.

    See Also
    --------
    romitask.task.RomiTask
    """
    upstream_task = None  # override from RomiTask

    def requires(self):
        """Require nothing."""
        return []

    def run(self):
        """Do nothing."""
        logger.info("Dummy task started.")
        logger.info(f"Got a scan named '{self.scan_id}'...")
        logger.info("Dummy task done.")
        return


#: list of original image metadata (to keep in Clean task):
#: * "pose" is added by the PlantImager or VirtualPlantImager
#: * "approximate_pose" is added by the PlantImager
#: * "channel" is added by the PlantImager or VirtualPlantImager
#: * "shot_id" is added by the PlantImager or VirtualPlantImager
#: * "camera" is added by the VirtualPlantImager and is used by `Voxels`
IMAGES_MD = ["pose", "approximate_pose", "channel", "shot_id", "camera"]


class Clean(RomiTask):
    """Cleanup a scan, keeping only the "images" fileset and removing all computed pipelines.

    Attributes
    ----------
    upstream_task : luigi.TaskParameter
        The upstream task.
    scan_id : luigi.Parameter, optional
        The scan id to use to get or create the ``FilesetTarget``.
    no_confirm : luigi.BoolParameter
        Do not ask for confirmation of the cleaning in the command prompt.
        Default to ``False``.
    keep_metadata : luigi.listParameter
        list of metadata to keep (retain) in the `images` fileset metadata.
        Default to ``IMAGES_MD``.
    keep_task : luigi.ListParameter, optional
        Task names to keep along with all their upstream dependencies.
        If specified, these tasks and all their anterior tasks will be preserved.
        Default to empty list (keep nothing).

    See Also
    --------
    romitask.task.RomiTask
    romitask.task.IMAGES_MD
    """
    upstream_task = None  # override default attribute from ``RomiTask``
    no_confirm = luigi.BoolParameter(default=False)
    keep_metadata = luigi.ListParameter(default=[])
    keep_pipeline_cfg = luigi.BoolParameter(default=True)
    keep_task = luigi.ListParameter(default=[])

    def requires(self):
        """No requirements here."""
        return []

    def output(self):
        """Override inherited method to avoid ``FilesetTarget``."""
        return None  # we do not want the cleaning task to add a Fileset!

    def complete(self):
        """Indicate the task as complete."""
        return False  # there is no output

    @staticmethod
    def _merge_metadata_keep_list(user_keep: Iterable[str]) -> set[str]:
        """Merge the user‑provided metadata keys with the default set required for image files.

        Parameters
        ----------
        user_keep:
            Iterable of metadata keys supplied via the ``keep_metadata`` task
            parameter.

        Returns
        -------
        set[str]
            The union of ``user_keep`` and :data:`~romitask.task.IMAGES_MD`.
        """
        return set(user_keep).union(IMAGES_MD)

    @staticmethod
    def _parse_pipeline_toml(scan: "Scan") -> dict[str, str]:
        """Parse the pipeline.toml configuration file to extract task dependencies.

        Parameters
        ----------
        scan:
            The active scan.

        Returns
        -------
        dict[str, str]
            Dictionary mapping task names to their upstream task names.
            For example: {"Masks": "Undistort", "Voxels": "Masks", ...}
        """
        import tomlkit
        from romitask.task_defaults import update_config_with_defaults
        from romitask.modules import MODULES

        backup_path = Path(scan.path()) / "pipeline.toml"

        if not backup_path.is_file():
            logger.warning("No pipeline.toml found at %s", backup_path)
            return {}

        task_dependencies = {}
        try:
            config = tomlkit.load(open(backup_path))
            # Update the loaded config undefined task values with default task values from classes implementation
            config = update_config_with_defaults(config, MODULES)

            for task_name, task_config in config.items():
                # Collect any keys that start with "upstream_"
                upstream_keys = [k for k in task_config.keys() if k.startswith("upstream_")]
                if isinstance(task_config, dict) and upstream_keys:
                    if len(upstream_keys) == 1:
                        if task_config[upstream_keys[0]] is not None:
                            # If only one upstream key, store its value directly.
                            task_dependencies[task_name] = task_config[upstream_keys[0]]
                    else:
                        # If multiple, store a list of all upstream values.
                        task_dependencies[task_name] = [task_config[key] for key in upstream_keys if task_config[key] is not None]
            logger.info("Parsed pipeline dependencies: %s", task_dependencies)
            return task_dependencies
        except Exception as e:
            logger.error("Failed to parse pipeline.toml: %s", e)
            return {}

    @staticmethod
    def _compute_task_hierarchy(task_name: str, dependencies: dict[str, str]) -> set[str]:
        """Compute all upstream tasks (ancestors) for a given task.

        Parameters
        ----------
        task_name:
            The task name for which to compute the hierarchy.
        dependencies:
            Dictionary mapping task names to their upstream task names.

        Returns
        -------
        set[str]
            Set of all task names that should be preserved, including the input task
            and all its ancestors up to the root.
        """
        import networkx as nx

        # Build a directed graph from the dependencies
        G = nx.DiGraph()

        # Add all edges (task -> upstream_task)
        for task, upstream in dependencies.items():
            if not task or not upstream:
                continue
            if isinstance(upstream, str):
                G.add_edge(upstream, task)
            elif isinstance(upstream, list):
                [G.add_edge(up, task) for up in upstream]

        # Check if the task exists in the graph
        if task_name not in G:
            logger.warning("Task %r not found in dependency graph", task_name)
            return set()

        # Find all ancestors (upstream tasks) of the given task
        try:
            ancestors = nx.ancestors(G, task_name)
            # Include the task itself
            preserved_tasks = ancestors | {task_name}
        except nx.NetworkXError as e:
            logger.error("Error computing ancestors for %r: %s", task_name, e)
            preserved_tasks = {task_name}

        logger.info("Tasks to preserve for %r: %s", task_name, preserved_tasks)
        return preserved_tasks

    @staticmethod
    def _filesets_to_remove(scan: "Scan", exclude: set[str]) -> list[str]:
        """Return the list of fileset IDs that should be deleted.

        Parameters
        ----------
        scan:
            The active `plantdb.commons.fsdb.Scan` instance.
        exclude:
            Set of fileset IDs that must be kept (e.g. ``{"images"}``).

        Returns
        -------
        list[str]
            Fileset IDs that are *not* in ``exclude`` and do not start with
            ``"VirtualPlant"``.
        """
        return [
            fs.id
            for fs in scan.get_filesets()
            if fs.id not in exclude and not fs.id.startswith("VirtualPlant")
        ]

    @staticmethod
    def _delete_filesets(scan: "Scan", fileset_ids: Iterable[str]) -> None:
        """Delete the given filesets from the scan, logging each operation.

        Parameters
        ----------
        scan:
            The active scan.
        fileset_ids:
            Iterable of fileset IDs to delete.
        """
        for fs_id in tqdm(fileset_ids, unit="fileset"):
            logger.info("Deleting fileset %r...", fs_id)
            scan.delete_fileset(fs_id)

    @staticmethod
    def _clean_images_metadata(images_fs: "Fileset", keep_keys: set[str]) -> None:
        """Keep only the whitelisted metadata keys for every file in the ``images`` fileset.

        Parameters
        ----------
        images_fs:
            The ``images`` fileset.
        keep_keys:
            Set of metadata keys that must be retained.
        """
        logger.info("Cleaning metadata of the 'images' fileset...")
        for file_ in tqdm(images_fs.get_files(), unit="file"):
            original_md = file_.get_metadata()
            cleaned_md = {k: v for k, v in original_md.items() if k in keep_keys}
            # Clear existing metadata before writing the cleaned version
            file_.metadata = {}
            file_.set_metadata(cleaned_md)

    @staticmethod
    def _clean_orphan_json_files(metadata_dir: Path, known_fileset: list[str]) -> None:
        """Remove JSON files related to orphan filesets.

        Orphan filesets are defined as those unknown to the scan `files.json`.

        Parameters
        ----------
        metadata_dir: pathlib.Path
            The path to the ``metadata`` directory of the scan.
        known_fileset: list[str]
            The list of known fileset, _i.e._ those to keep, resolve to their name with a '.json' extension.
        """
        pattern = str(metadata_dir / "*.json")
        # List the fileset metadata to remove:
        json2keep = {"metadata.json"} | {f"{fs}.json" for fs in known_fileset}
        json_files = [
            f for f in glob.glob(pattern) if Path(f).name not in json2keep
        ]

        if json_files:
            logger.info("Found %d orphan JSON metadata files.", len(json_files))

        # Perform fileset metadata cleanup:
        for file_path in json_files:
            try:
                Path(file_path).unlink(missing_ok=False)
                logger.warning("Deleted orphan JSON file: %s", file_path)
            except FileNotFoundError:
                logger.error("Failed to delete JSON file (not found): %s", file_path)

    @staticmethod
    def _clean_orphan_directories(metadata_dir: Path, known_fileset: list[str]) -> None:
        """Remove orphan fileset directories.

        Orphan filesets are defined as those unknown to the scan `files.json`.

        Parameters
        ----------
        metadata_dir: pathlib.Path
            The path to the ``metadata`` directory of the scan.
        known_fileset: list[str]
            The list of known fileset, _i.e._ those to keep, resolve to their name.
        """
        # List the fileset directories to remove:
        subdirs = {
                      d for d in os.listdir(metadata_dir) if (metadata_dir / d).is_dir()
                  } - set(known_fileset)

        if subdirs:
            logger.info("Found %d orphan metadata directories.", len(subdirs))

        # Perform fileset directories cleanup:
        for subdir in subdirs:
            dir_path = metadata_dir / subdir
            try:
                rmtree(dir_path, ignore_errors=True)
                logger.info("Deleted orphan metadata directory: %s", subdir)
            except FileNotFoundError:
                logger.error("Failed to delete directory (not found): %s", subdir)

    @staticmethod
    def _remove_pipeline_backup(scan: "Scan") -> None:
        """Delete the optional ``pipeline.toml`` backup file if it exists.

        Parameters
        ----------
        scan:
            The active scan.
        """
        backup_path = Path(scan.path()) / "pipeline.toml"
        if backup_path.is_file():
            try:
                backup_path.unlink()
                logger.info("Deleted backup pipeline config: %s", backup_path)
            except FileNotFoundError:
                logger.warning("Backup pipeline config vanished before removal: %s", backup_path)
        else:
            logger.info("No backup pipeline config found.")

    @staticmethod
    def _confirm(prompt: str = "Confirm? [y/N] ", default: str = "n") -> bool:
        """Wrap the generic confirmation helper for easier testing/mocking."""
        return ask_confirmation(prompt, default)

    def run(self):
        """Execute the cleaning workflow."""
        scan = ScanConfiguration().scan
        logger.info(f"Cleaning task started for scan '{scan.id}'...")

        # - Create the list of metadata to keep (retain) to a set and add the ones defined in `IMAGES_MD`
        metadata_whitelist = self._merge_metadata_keep_list(self.keep_metadata)

        # - Compute the set of filesets to preserve
        filesets_to_preserve = {"images"}  # Always keep images

        tasks_to_preserve = set()
        if self.keep_task:
            # Parse the pipeline configuration to get task dependencies
            task_dependencies = self._parse_pipeline_toml(scan)

            if task_dependencies:
                # Union the full hierarchy of each task to preserve
                for task_name in self.keep_task:
                    tasks_to_preserve |= self._compute_task_hierarchy(
                        task_name, task_dependencies
                    )

                # Fileset IDs carry task-specific suffixes and a task may have
                # several filesets (repeated runs). Keep only the most recently
                # created fileset of each preserved task.
                for task_name in tasks_to_preserve:
                    matching = [
                        fs_id
                        for fs_id in scan.list_filesets()
                        if fs_id.startswith(task_name)
                    ]
                    if matching:
                        filesets_to_preserve.add(max(
                            matching,
                            key=lambda fs_id: (scan.path() / fs_id).stat().st_mtime,
                        ))

                logger.info(
                    "Preserving tasks %r and their ancestors: %s",
                    self.keep_task,
                    sorted(tasks_to_preserve),
                )
            else:
                logger.warning(
                    "Could not parse task dependencies, only keeping %r",
                    self.keep_task,
                )
                filesets_to_preserve.update(self.keep_task)

        # - Handle the necessity to confirm prior to dataset & metadata cleaning.
        if not self.no_confirm:
            del_msg = (
                f"This will delete all filesets except: {filesets_to_preserve} "
                "and 'VirtualPlant' filesets."
            )
            logger.warning(del_msg)
            if not self._confirm():
                logger.info("User aborted the cleaning operation.")
                return

        # - Delete unwanted filesets.
        filesets_to_remove = self._filesets_to_remove(scan, exclude=filesets_to_preserve)
        if filesets_to_remove:
            self._delete_filesets(scan, filesets_to_remove)
        else:
            logger.info("No filesets to delete (preserved: %s).", filesets_to_preserve)

        # - Clean the metadata of the ``images`` fileset if Colmap task is not preserved.
        # Colmap is the only task that writes to the 'images' metadata.
        if 'Colmap' not in tasks_to_preserve:
            images_fs = scan.get_fileset("images")
            if images_fs is None:
                logger.warning("Could not locate the 'images' fileset in scan %s.", scan.id)
            else:
                self._clean_images_metadata(images_fs, metadata_whitelist)

        # - Clean orphan metadata files and directories.
        with open(scan.path() / "files.json", "r") as f:
            json_data = json.load(f)["filesets"]
            known_fs = [fs['id'] for fs in json_data]
        metadata_dir = Path(scan.path()) / "metadata"
        self._clean_orphan_json_files(metadata_dir, known_fs)
        self._clean_orphan_directories(metadata_dir, known_fs)

        # - Optionally remove the pipeline backup.
        if not self.keep_pipeline_cfg:
            self._remove_pipeline_backup(scan)

        logger.info("Cleaning task finished for scan %r.", scan.id)
        return

class RetryTracker(RomiTask):
    """Tracks retry counts for tasks by storing them in a JSON file.

    This class extends RomiTask to provide tracking of retry attempts for other tasks.
    It maintains a JSON file that maps task IDs to their retry counts, allowing the system
    to keep track of how many times a task has been attempted.

    Parameters
    ----------
    task_id : str
        Identifier of the task for which to track retry attempts.
    retry_count : int
        The current retry attempt number for the specified task.

    Attributes
    ----------
    task_id : luigi.Parameter
        The parameter storing the identifier of the task being tracked.
    retry_count : luigi.IntParameter
        The parameter storing the number of retry attempts for the task.

    Notes
    -----
    The retry information is stored in a JSON file named 'retry_tracker.json' in the
    output directory assigned to this task. If the file exists, it is read and updated;
    if not, a new tracking dictionary is created.
    """
    upstream_task = None
    task_id = luigi.Parameter()
    retry_count = luigi.IntParameter()

    def requires(self):
        """Nothing required."""
        return []

    def output(self):
        """Define the output target for the retry tracker file."""
        self.task_id = self.__class__.__name__  # name the task using the class's name
        return super().output()

    def run(self):
        """Execute the retry tracking operation.

        Creates or updates a JSON file with information about task retries.
        Maps the task_id to its retry count in a dictionary stored as JSON.
        """
        # Get the path for retry tracker file or create it if it doesn't exist
        outfile = self.output_file(f'retry_tracker', create=True)

        try:
            # Attempt to load existing retry tracking data
            retry_dict = read_json(outfile)
        except:
            # If file doesn't exist or isn't valid JSON, initialize empty dictionary
            retry_dict = {}

        # Update the retry count for the current task
        retry_dict[self.task_id] = self.retry_count
        # Save the updated tracking dictionary back to the JSON file
        write_json(outfile, retry_dict)
        logger.info(f"Tracked retry {self.retry_count} for {self.task_id}.")
