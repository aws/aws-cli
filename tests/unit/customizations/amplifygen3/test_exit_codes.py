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
import inspect
import os
import re
import unittest

from botocore.exceptions import ClientError

import awscli
from awscli import constants as cli_constants
from awscli.customizations.amplifygen3 import exceptions as amplify_exceptions
from awscli.customizations.amplifygen3 import exit_codes
from awscli.customizations.amplifygen3.api import PermissionModeValidationError
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    AmplifyQuotaExceededError,
    AmplifyResourceConflictError,
    AmplifyResourceNotFoundError,
    AmplifyServiceError,
    AmplifyThrottledError,
    AuthError,
    ConfigError,
    DeploymentFailedError,
    GitConnectionError,
    GitLabConnectionError,
    InternalCLIError,
    NetworkError,
    OperationFailedError,
    ReportedFailure,
    SelectionCancelled,
    UnexpectedResponseError,
    UnknownOutcomeError,
    ValidationError,
    translate_client_error,
)
from awscli.customizations.amplifygen3.exit_codes import (
    CLIENT_ERROR_RC,
    CONFIGURATION_ERROR_RC,
    DELETING_RC,
    GENERAL_ERROR_RC,
    IN_PROGRESS_RC,
    PARAM_VALIDATION_ERROR_RC,
    SERVICE_CONFLICT_RC,
    SERVICE_FAILURE_RC,
    SERVICE_NOT_AUTHORIZED_RC,
    SERVICE_NOT_FOUND_RC,
    SERVICE_QUOTA_RC,
    SERVICE_THROTTLED_RC,
    SERVICE_VALIDATION_RC,
    UNKNOWN_OUTCOME_RC,
    UNREACHABLE_RC,
)
from awscli.customizations.amplifygen3.integration.utils import (
    _UsageError as _IntegrationUsageError,
)

#: Codes that report a non-terminal state rather than a failure. Held
#: apart from :data:`CLIENT_SIDE` / :data:`SERVICE_SIDE` because they are
#: not attached to an exception class at all -- a command returns one on
#: a successful run.
_STATE_CODES = {IN_PROGRESS_RC, DELETING_RC}

#: The code when the CLI raises the error itself, before or without any
#: service call.
CLIENT_SIDE = {
    AmplifyError: GENERAL_ERROR_RC,
    NetworkError: UNREACHABLE_RC,
    UnknownOutcomeError: UNKNOWN_OUTCOME_RC,
    ValidationError: PARAM_VALIDATION_ERROR_RC,
    PermissionModeValidationError: PARAM_VALIDATION_ERROR_RC,
    _IntegrationUsageError: PARAM_VALIDATION_ERROR_RC,
    ConfigError: CONFIGURATION_ERROR_RC,
    AuthError: CONFIGURATION_ERROR_RC,
    GitConnectionError: CONFIGURATION_ERROR_RC,
    GitLabConnectionError: CONFIGURATION_ERROR_RC,
    AmplifyResourceNotFoundError: SERVICE_NOT_FOUND_RC,
    AmplifyResourceConflictError: SERVICE_CONFLICT_RC,
    AmplifyQuotaExceededError: SERVICE_QUOTA_RC,
    AmplifyThrottledError: SERVICE_THROTTLED_RC,
    AmplifyServiceError: SERVICE_FAILURE_RC,
    SelectionCancelled: GENERAL_ERROR_RC,
    # Telemetry categories, not new exit codes: each stays on the
    # unclassified code, as the bare AmplifyError raises they replaced.
    InternalCLIError: GENERAL_ERROR_RC,
    UnexpectedResponseError: GENERAL_ERROR_RC,
    OperationFailedError: GENERAL_ERROR_RC,
    DeploymentFailedError: GENERAL_ERROR_RC,
}

#: The code when the service returned the error. Classes that only ever
#: arrive from the wire repeat their own code; classes that are purely
#: client-side conditions fall back to the documented catch-all.
SERVICE_SIDE = {
    AmplifyError: CLIENT_ERROR_RC,
    NetworkError: CLIENT_ERROR_RC,
    # A transport failure never carries a wire code, so the service-side
    # switch is unreachable for it; the inherited catch-all applies.
    UnknownOutcomeError: CLIENT_ERROR_RC,
    ConfigError: CLIENT_ERROR_RC,
    GitConnectionError: CLIENT_ERROR_RC,
    GitLabConnectionError: CLIENT_ERROR_RC,
    ValidationError: SERVICE_VALIDATION_RC,
    AuthError: SERVICE_NOT_AUTHORIZED_RC,
    AmplifyResourceNotFoundError: SERVICE_NOT_FOUND_RC,
    AmplifyResourceConflictError: SERVICE_CONFLICT_RC,
    AmplifyQuotaExceededError: SERVICE_QUOTA_RC,
    AmplifyThrottledError: SERVICE_THROTTLED_RC,
    AmplifyServiceError: SERVICE_FAILURE_RC,
    SelectionCancelled: CLIENT_ERROR_RC,
    InternalCLIError: CLIENT_ERROR_RC,
    UnexpectedResponseError: CLIENT_ERROR_RC,
    OperationFailedError: CLIENT_ERROR_RC,
    DeploymentFailedError: CLIENT_ERROR_RC,
}

#: Not an error class with a code of its own: a ``ReportedFailure`` ends
#: the command with the code of the failure it reports, set per instance.
_CARRIES_ITS_OWN_CODE = {ReportedFailure}

RETURN_CODES_DOC = os.path.join(
    os.path.dirname(awscli.__file__), 'topics', 'return-codes.rst'
)


def _wire_error(code, status=400):
    return ClientError(
        {
            'Error': {'Code': code, 'Message': 'the service said no'},
            'ResponseMetadata': {
                'HTTPStatusCode': status,
                'RequestId': 'req-1',
            },
        },
        'SomeOperation',
    )


class TestClientSideCodes(unittest.TestCase):
    def test_every_class_matches_the_contract(self):
        for cls, expected in CLIENT_SIDE.items():
            with self.subTest(cls=cls.__name__):
                self.assertEqual(cls('boom').exit_code, expected)

    def test_every_amplify_exception_is_in_the_contract(self):
        """A new exception class must be given a code deliberately."""
        declared = {
            cls
            for cls in vars(amplify_exceptions).values()
            if inspect.isclass(cls)
            and issubclass(cls, BaseException)
            and cls.__module__ == amplify_exceptions.__name__
            and cls not in _CARRIES_ITS_OWN_CODE
        }
        self.assertEqual(
            declared - set(CLIENT_SIDE),
            set(),
            'exception classes with no agreed client-side code',
        )
        self.assertEqual(
            declared - set(SERVICE_SIDE),
            set(),
            'exception classes with no agreed service-side code',
        )


class TestServiceSideCodes(unittest.TestCase):
    def test_every_class_declares_its_service_code(self):
        for cls, expected in SERVICE_SIDE.items():
            with self.subTest(cls=cls.__name__):
                self.assertEqual(cls.service_exit_code, expected)

    def test_every_modeled_wire_code_lands_on_a_service_code(self):
        service_codes = set(SERVICE_SIDE.values())
        for wire_code in amplify_exceptions._ERROR_CLASS_BY_WIRE_CODE:
            with self.subTest(wire_code=wire_code):
                error = translate_client_error(_wire_error(wire_code))
                self.assertIn(error.exit_code, service_codes)

    def test_an_unnamed_service_error_keeps_the_documented_code(self):
        """Bounds the break: only conditions we named move off 254.

        No ``x-amzn-errortype`` header means botocore sets ``Error.Code``
        to the stringified status, so this is the unmodeled-failure path.
        """
        error = translate_client_error(_wire_error('418', 418))
        self.assertIsInstance(error, AmplifyError)
        self.assertEqual(error.exit_code, CLIENT_ERROR_RC)


class TestProvenanceDecides(unittest.TestCase):
    """The split is on whether the request reached the service.

    ``wire_code`` and ``status`` are set only by ``from_client_error``,
    so they are exactly that. This is what lets the two classes that are
    raised both locally and from the wire keep one class each.
    """

    def test_validation_differs_by_origin(self):
        self.assertEqual(
            ValidationError('bad flag').exit_code, PARAM_VALIDATION_ERROR_RC
        )
        from_wire = translate_client_error(_wire_error('ValidationException'))
        self.assertIsInstance(from_wire, ValidationError)
        self.assertEqual(from_wire.exit_code, SERVICE_VALIDATION_RC)

    def test_authorization_differs_by_origin(self):
        """253 means we cannot authenticate you; 250 means you are denied."""
        self.assertEqual(
            AuthError('no credentials').exit_code, CONFIGURATION_ERROR_RC
        )
        from_wire = translate_client_error(
            _wire_error('AccessDeniedException', 403)
        )
        self.assertIsInstance(from_wire, AuthError)
        self.assertEqual(from_wire.exit_code, SERVICE_NOT_AUTHORIZED_RC)

    def test_rewording_keeps_the_service_origin(self):
        """with_message copies wire_code, so the code comes along."""
        error = translate_client_error(_wire_error('ValidationException'))
        self.assertEqual(
            error.with_message('reworded').exit_code, SERVICE_VALIDATION_RC
        )

    def test_a_locally_built_error_uses_the_client_side_code(self):
        for cls, expected in CLIENT_SIDE.items():
            with self.subTest(cls=cls.__name__):
                self.assertEqual(cls('boom').exit_code, expected)


class TestRegistryInvariants(unittest.TestCase):
    def _all_codes(self):
        return {
            name: value
            for name, value in vars(exit_codes).items()
            if name.endswith('_RC') and isinstance(value, int)
        }

    def test_codes_are_distinct(self):
        codes = self._all_codes()
        self.assertEqual(
            len(set(codes.values())), len(codes), f'colliding: {codes}'
        )

    def test_codes_avoid_the_signal_range(self):
        """126-165 belong to the shell; 130 already means interrupted."""
        for name, value in self._all_codes().items():
            with self.subTest(constant=name):
                self.assertFalse(126 <= value <= 165)

    def test_codes_are_valid_exit_statuses(self):
        for name, value in self._all_codes().items():
            with self.subTest(constant=name):
                self.assertTrue(0 <= value <= 255)

    def test_interrupt_code_is_not_reused(self):
        self.assertNotIn(
            AmplifyBaseCommand.INTERRUPT_EXIT_CODE, self._all_codes().values()
        )

    def test_amplify_does_not_use_1(self):
        """The CLI documents 1 as specific to s3 commands."""
        self.assertNotIn(1, self._all_codes().values())
        self.assertNotIn(1, CLIENT_SIDE.values())
        self.assertNotIn(1, SERVICE_SIDE.values())

    def test_reexported_cli_codes_are_not_shadowed(self):
        """Same name must not mean two different numbers."""
        for name in (
            'PARAM_VALIDATION_ERROR_RC',
            'CONFIGURATION_ERROR_RC',
            'CLIENT_ERROR_RC',
            'GENERAL_ERROR_RC',
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    getattr(exit_codes, name),
                    getattr(cli_constants, name),
                )

    def test_the_codes_we_reuse_are_documented(self):
        """The four borrowed codes must really be in the published doc."""
        with open(RETURN_CODES_DOC) as f:
            documented = {
                int(m) for m in re.findall(r'^\* ``(\d+)``', f.read(), re.M)
            }
        for code in (
            PARAM_VALIDATION_ERROR_RC,
            CONFIGURATION_ERROR_RC,
            CLIENT_ERROR_RC,
            GENERAL_ERROR_RC,
            AmplifyBaseCommand.INTERRUPT_EXIT_CODE,
        ):
            with self.subTest(code=code):
                self.assertIn(code, documented)

    def test_every_code_is_documented(self):
        with open(RETURN_CODES_DOC) as f:
            documented = {
                int(m) for m in re.findall(r'^\* ``(\d+)``', f.read(), re.M)
            }
        for name, value in self._all_codes().items():
            with self.subTest(constant=name):
                self.assertIn(value, documented)

    def test_new_codes_sit_below_the_documented_block(self):
        """243-251 are ours; 252-255 are the CLI's and stay untouched."""
        new = {
            UNKNOWN_OUTCOME_RC,
            UNREACHABLE_RC,
            SERVICE_FAILURE_RC,
            SERVICE_THROTTLED_RC,
            SERVICE_QUOTA_RC,
            SERVICE_CONFLICT_RC,
            SERVICE_NOT_FOUND_RC,
            SERVICE_NOT_AUTHORIZED_RC,
            SERVICE_VALIDATION_RC,
        }
        self.assertEqual(new, set(range(243, 252)))
        # Every ``_RC`` constant belongs to exactly one block: the failure
        # block above, or the low state block below. A new code added to
        # neither has been given a number nobody agreed on.
        self.assertEqual(
            set(self._all_codes().values()) - new - _STATE_CODES,
            {
                PARAM_VALIDATION_ERROR_RC,
                CONFIGURATION_ERROR_RC,
                CLIENT_ERROR_RC,
                GENERAL_ERROR_RC,
            },
            'a code sits outside both the failure and state blocks',
        )

    def test_state_codes_form_their_own_low_block(self):
        """A state is not a failure, so it must not look like one.

        The point of 10-19 is that the category is legible in the number.
        A state code adjacent to the failure block (242 next to 243)
        would read as the same kind of thing.
        """
        self.assertEqual(_STATE_CODES, {IN_PROGRESS_RC, DELETING_RC})
        self.assertTrue(
            _STATE_CODES <= set(range(10, 20)),
            f'state codes outside the reserved 10-19 block: {_STATE_CODES}',
        )
        # Disjoint from the failure block, including the CLI's own 252-255.
        self.assertFalse(_STATE_CODES & set(range(243, 256)))
        for code in sorted(_STATE_CODES):
            with self.subTest(code=code):
                # 126-165 belong to the shell (128+N == killed by signal N).
                self.assertFalse(126 <= code <= 165)
                # Non-zero, so ``verify --watch && deploy`` still guards and
                # ``set -e`` still stops.
                self.assertNotEqual(code, 0)
                # 1 is documented as s3-specific.
                self.assertNotEqual(code, 1)
                # 2 is "invalid command line", the bug this block replaced.
                self.assertNotEqual(code, PARAM_VALIDATION_ERROR_RC)


class TestHelpTextNamesLiveCodes(unittest.TestCase):
    """Customer-visible help that quotes a code must quote the live one.

    Three help strings shipped the pre-contract numbers (``1`` and
    ``2``) long after the code stopped returning them, because nothing
    tied the prose to the constant. These tie the remaining places that
    can name a code to the live constant, so renumbering a code fails
    here instead of silently leaving the help text lying to customers.

    This deliberately does not require every command's help to name its
    codes; where that belongs is an open design question. It only
    requires that a number already claimed is the right one.
    """

    def test_access_control_get_quotes_only_the_not_found_code(self):
        from awscli.customizations.amplifygen3.access_control.get import (
            GetCommand,
        )

        description = ' '.join(GetCommand.DESCRIPTION.split())
        quoted = re.findall(r'\bexits (\d+)', description, re.IGNORECASE)
        for code in quoted:
            with self.subTest(code=code):
                self.assertEqual(int(code), SERVICE_NOT_FOUND_RC)

    def test_delete_confirmation_gate_names_the_yes_flag(self):
        # Deletes are gated by the shared --yes/-y flag; the CI-mode
        # rejection names the flag rather than the numeric code.
        import inspect

        from awscli.customizations.amplifygen3.prompts import (
            confirm_deletion,
        )

        source = inspect.getsource(confirm_deletion)
        # A single combined literal, not two separate 'in' checks: '-y'
        # is a substring of '--yes', so asserting it alongside '--yes'
        # would pass even if the short alias were removed from the
        # source. '--yes/-y' only matches when both are genuinely
        # present together, exactly as confirm_deletion's hint text
        # writes them.
        self.assertIn('--yes/-y', source)

    def test_no_amplify_help_string_names_a_retired_code(self):
        # The pre-contract scheme. `1` is too common a substring to
        # match safely, so this looks for the exact phrasings that
        # carried it, plus any bare "return code 2".
        retired = (
            'exits 1 ',
            'Exits 1 ',
            'return code 1',
            'return code 2 ',
            'exits with return code 2 ',
        )
        offenders = []
        scanned = 0
        package_dir = os.path.join(
            os.path.dirname(inspect.getfile(awscli)),
            'customizations',
            'amplifygen3',
        )
        for root, _dirs, files in os.walk(package_dir):
            for name in files:
                if not name.endswith('.py'):
                    continue
                scanned += 1
                path = os.path.join(root, name)
                with open(path, encoding='utf-8') as fh:
                    text = fh.read()
                for phrase in retired:
                    if phrase in text:
                        offenders.append(
                            f'{os.path.relpath(path, package_dir)}: {phrase!r}'
                        )
        self.assertGreater(scanned, 0, f'no .py files under {package_dir}')
        self.assertEqual(offenders, [])


if __name__ == '__main__':
    unittest.main()
