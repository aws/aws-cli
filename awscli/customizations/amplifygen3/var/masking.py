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
"""Display-time masking for variables in the ``aws amplifygen3 var`` family.

Single render path used by every subcommand that emits a Variable
value (``download``, ``get``, ``list``). The :data:`MASK_TOKEN`
substitution is structural: :func:`mask_value` is single-arg by
design so there is no "disable masking" toggle for callers to pass.

The sensitivity predicate consults the wire's ``Type`` field
(matching the Smithy ``EnvVarType`` enum), defaulting to
non-sensitive when ``Type`` is missing so a malformed or partial
input falls back to rendering the literal value rather than silently
losing it.
"""

MASK_TOKEN = '******'


def mask_value(variable):
    """Return the display string for a Variable.

    Returns :data:`MASK_TOKEN` when the variable is sensitive
    (``variable['Type'] == 'SENSITIVE'``), the empty string when the
    variable's ``Value`` is ``None`` (matching the wire's
    ``EnvVarOutput`` shape, where SENSITIVE entries omit ``Value``
    and the ``VariableBackend`` adapter normalizes other missing
    values to ``None``), and the literal value otherwise.

    The function is intentionally single-arg so display paths cannot
    pass a flag to bypass masking.
    """
    if variable.get('Type') == 'SENSITIVE':
        return MASK_TOKEN
    value = variable.get('Value')
    if value is None:
        return ''
    return value


def masked_entry(variable):
    """Return the structured-output entry for a Variable.

    The machine-readable counterpart of :func:`mask_value`, shared by
    ``var get`` and ``var list`` so both mask identically.

    Built field by field rather than by copying the backend dict: a
    sensitive entry's real ``Value`` must never reach structured output,
    and passing the dict through would leak it the moment the wire began
    populating ``Value`` for SENSITIVE entries. ``Value`` is always
    :func:`mask_value`'s result -- the same string the text view prints
    -- and ``Type`` travels alongside so a caller can distinguish a
    masked secret from a literal ``******``.

    ``Scope`` travels too, because it is not cosmetic: an auth config
    may only reference a variable that is both ``BACKEND`` and
    ``SENSITIVE``, and the structured output is the only place a
    caller can check that.

    ``Comment`` is the note ``var set --comment`` stored, exactly as stored.
    A variable with none has no ``Comment`` key, rather than a null one.
    """
    entry = {
        'Key': variable['Key'],
        'Value': mask_value(variable),
        'Type': variable.get('Type'),
    }
    if variable.get('Comment'):
        entry['Comment'] = variable['Comment']
    entry['Scope'] = variable.get('Scope')
    return entry
