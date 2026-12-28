# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
"""What pg_dump prints for a local backend's database, for test doubles.

``WITH_EVENT_TRIGGERS`` is pg_dump 17's plain-format dump of a local stack's
database, with ``db dump``'s arguments for a dump that names no schema or table
(:func:`amplifygen3.backend_core.dbexec_core.build_dump_args`) and ``--restrict-key=fixturekey``.
Beside the backend's own event triggers, the database held two more, made as
its superuser for the shapes pg_dump writes: one with a quoted name, disabled
and commented, and one enabled ALWAYS. Its customer objects hold text that looks like
an event trigger's entry: COPY rows, a table comment, a function body, a quoted
table name and a large object, along with a ``'C:\\'`` literal, a dollar sign in
a string and in a column name, a ``BEGIN ATOMIC`` body and a materialized view.

``WITHOUT_EVENT_TRIGGERS`` is what pg_restore wrote from the same database's
custom-format archive (``pg_dump -Fc``, same arguments), restoring every entry
of ``pg_restore -l`` but the ``EVENT TRIGGER`` and ``COMMENT - EVENT TRIGGER``
lines (``pg_restore -L <list> -f -``). Restoring the full list gives the plain
dump byte for byte.

``RESTORABLE`` is ``WITHOUT_EVENT_TRIGGERS`` cut further by hand, as the login
``LOGIN`` would restore it: each ``DEFAULT ACL`` entry of another role is
removed whole, from its header to the next comment block, and the
``extensions`` schema's ``CREATE SCHEMA`` reads ``CREATE SCHEMA IF NOT EXISTS``,
without its ``OWNER TO`` line. The three files end in one newline, not
pg_dump's two.
"""

from pathlib import Path

_TESTDATA = Path(__file__).parent / "testdata"

WITH_EVENT_TRIGGERS = (_TESTDATA / "pg_dump_local_backend.sql").read_text(
    encoding="utf-8"
)
WITHOUT_EVENT_TRIGGERS = (
    _TESTDATA / "pg_dump_local_backend_no_event_triggers.sql"
).read_text(encoding="utf-8")
RESTORABLE = (_TESTDATA / "pg_dump_local_backend_restorable.sql").read_text(
    encoding="utf-8"
)
# The login the database's dump ran as, and the one its customer restores as.
LOGIN = "amplify_admin"
