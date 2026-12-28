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
"""What psql prints for the db edges' result-set options, for test doubles.

:func:`unaligned` writes results the way psql does under
:func:`amplifygen3.backend_core.dbexec_core.result_set_args` (byte for byte: the
``FIXTURE_*`` captures in ``test_dbexec_core.py`` come from real psql 16 and
18), so a mocked ``run_sql`` can answer ``db query`` as psql would.
"""


def _option(psql_args, name):
    prefix = name + "="
    for arg in psql_args:
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    raise AssertionError(f"psql args carry no -P {name}: {psql_args!r}")


def unaligned(psql_args, *results):
    """psql's stdout for ``results`` under ``psql_args``.

    Each result is a command tag (``"BEGIN"``) or ``(columns, rows)``, with
    None for NULL.
    """
    record_sep = _option(psql_args, "recordsep")
    title = _option(psql_args, "title")
    null = _option(psql_args, "null")
    out = []
    for result in results:
        if isinstance(result, str):
            out.append(result + "\n")
            continue
        columns, rows = result
        out.append(title + record_sep + "\0".join(columns))
        if columns:
            for row in rows:
                out.append(
                    record_sep
                    + "\0".join(null if v is None else v for v in row)
                )
        count = len(rows)
        out.append(f"{record_sep}({count} row{'s' if count != 1 else ''})\n")
    return "".join(out)


def from_csv(psql_args, csv_text):
    """``csv_text`` (a header + rows) as psql prints it under ``psql_args``:
    itself for ``--csv``, else one result set in :func:`unaligned` form."""
    if "--csv" in psql_args:
        return csv_text
    lines = csv_text.splitlines()
    columns = lines[0].split(",") if lines else []
    rows = [line.split(",") for line in lines[1:]]
    return unaligned(psql_args, (columns, rows))
