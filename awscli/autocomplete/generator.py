# Copyright 2018 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Generates auto completion index."""

import os

from awscli import clidriver
from awscli.autocomplete import db
from awscli.autocomplete.local import indexer
from awscli.autocomplete.serverside.indexer import APICallIndexer


def generate_index(filename, fs=None):
    """Generates the default auto-complete index"""
    from awscli.localfs import LocalFS

    # Build-time (scripts/gen-ac-index); no session. The index is a file
    # the CLI ships, so this writer is the one place that may write into
    # the internal data folder: use a policy without internal roots.
    fs = fs if fs is not None else LocalFS()
    filename = os.path.abspath(filename)
    index_dir = os.path.dirname(filename)
    if not fs.is_dir(index_dir):
        fs.makedirs(index_dir, exist_ok=False)

    # Using a temporary name so if the index already exists, we'll
    # only replace the entire file once we successfully regenerate the
    # index.
    temp_name = f'{filename}.temp'
    try:
        _do_generate_index(
            fs.for_native(temp_name, write=True, consumer='sqlite3')
        )
    except BaseException:
        if fs.exists(temp_name):
            fs.remove(temp_name)
        raise

    # LOCALFS-GAP: LocalFS.rename has os.replace semantics; os.rename
    # fails on Windows when the target exists. Kept os.rename.
    os.rename(temp_name, filename)
    return filename


def _do_generate_index(filename):
    db_connection = db.DatabaseConnection(filename)
    indexers = [
        indexer.ModelIndexer(db_connection),
        APICallIndexer(db_connection),
    ]
    driver = clidriver.create_clidriver()
    index_gen = IndexGenerator(indexers=indexers)
    try:
        db_connection.execute('BEGIN')
        index_gen.generate_index(driver)
        db_connection.execute('COMMIT')
    finally:
        db_connection.close()


class IndexGenerator:
    """Generates auto completion index.

    This will generate an auto completion index for all the low level
    indexer used by the CLI.  This object primarily delegates to other
    objects that do the actual heavy lifting of generating auto completion
    indices.

    """

    def __init__(self, indexers):
        self._indexers = indexers

    def generate_index(self, clidriver):
        for index_builder in self._indexers:
            index_builder.generate_index(clidriver)
