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
"""``aws amplifygen3 backend info``: an environment's backend URL and key.

The command is driven through ``_run_main`` with a mocked ``AmplifyApiClient``.
The calls it makes (``GetBranch``, ``GetApiKey``, ``ListApiKeys``) have their
wire shapes covered by the tests of the other backend commands; what is tested
here is which URL and key it names, and what it prints when it cannot.
"""

import argparse
import io
import itertools
import json
import unittest
from unittest.mock import MagicMock, patch

import jmespath

from awscli.customizations.amplifygen3.backend import info as info_module
from awscli.customizations.amplifygen3.backend import publishable_key
from awscli.customizations.amplifygen3.backend.command import BackendCommand
from awscli.customizations.amplifygen3.backend.info import BackendInfoCommand
from awscli.customizations.amplifygen3.exceptions import AmplifyError
from awscli.customizations.amplifygen3.exit_codes import (
    GENERAL_ERROR_RC,
    PARAM_VALIDATION_ERROR_RC,
)

#: The branch's own URL, as ``GetBranch`` reports it.
_URL = 'https://br-0123abcd.shard-0.us-east-1.prod.backend.example'
#: The ``AMPLIFY_BACKEND_URL`` a live deployment injected: another host for
#: the same backend, the branch's public ``<label>--<app>.backend`` host.
_INJECTED_URL = 'https://preview--myapp.backend.example'
_BRANCH_NAME = '6f1c2a9e-4b7d-4c3e-9a51-0d2e8f7b3c41'
_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/'
    f'preview/branch/{_BRANCH_NAME}'
)
_OLD_BRANCH_ARN = (
    'arn:aws:amplifygen3:us-east-1:123456789012:app/myapp/environment/'
    'preview/branch/source-upload'
)
_TARGET = "environment 'preview' of app 'myapp'"
_KEY_VALUE = 'eyJ.publishable.key'


def _globals(output=None, query=None):
    return argparse.Namespace(
        region=None,
        endpoint_url=None,
        output=output,
        query=query,
    )


def _deployment(url=None, branch=_BRANCH_ARN):
    """A live deployment as ``GetDeployment`` returns it: it ran on
    ``branch`` and injected ``url`` as ``AMPLIFY_BACKEND_URL`` (no such
    variable when ``url`` is None)."""
    deployment = {'Branch': {'BranchArn': branch}}
    if url is not None:
        deployment['EnvironmentVariables'] = [
            {'Key': 'AMPLIFY_BACKEND_URL', 'Value': url, 'Type': 'PLAINTEXT'},
        ]
    return deployment


def _args(**overrides):
    base = dict(app=None, env='preview', branch_arn=None, branch_name=None)
    base.update(overrides)
    return argparse.Namespace(**base)


def _api(
    url=_URL,
    keys=None,
    key_value=_KEY_VALUE,
    branches=(_BRANCH_ARN,),
    injected=None,
):
    """A mocked client: an environment with ``branches``, whose backend is
    ready, with ``keys`` (ACTIVE, by default one) and the value ``GetApiKey``
    returns. A live deployment ran on the first branch, and injected
    ``injected`` as ``AMPLIFY_BACKEND_URL`` (by default, no such variable)."""
    api = MagicMock()
    api.list_branches.return_value = [{'BranchArn': arn} for arn in branches]
    api.get_deployment.return_value = (
        _deployment(injected, branches[0]) if branches else {}
    )
    api.get_branch.return_value = {'Backend': {'Url': url, 'Status': 'READY'}}
    keys = [{'ApiKeyId': 'k-1', 'Status': 'ACTIVE'}] if keys is None else keys
    api.list_api_keys.return_value = keys
    api.get_api_key.side_effect = lambda arn, key_id: {
        'ApiKey': key_value,
        'ApiKeyId': key_id,
        'Status': 'ACTIVE',
    }
    return api


def _run(
    api,
    args=None,
    deployed=((), (), ()),
    parsed_globals=None,
    target=None,
    live=('dep-1',),
    ci=False,
):
    """Run ``info``. ``deployed`` is what the live-deployment key check returns
    as ``(ids, values, unread)``, or an exception to raise. ``live`` are the
    ids of the deployments the environment serves. ``target`` is what
    ``--branch-arn`` resolves to, for a test that passes one. ``ci`` runs it
    headless (``CI=true``), where several branches are refused rather than
    picked from.
    Returns ``(rc, stdout, stderr, mocks)``."""
    ids, values, unread = (
        deployed if not isinstance(deployed, Exception) else ((), (), ())
    )
    # The key analysis returns ``deployed``; reading the live deployments is
    # real, over the mocked client, and fails when ``deployed`` is an error.
    check = MagicMock(return_value=(set(ids), set(values), list(unread)))
    live_ids = MagicMock(
        return_value=list(live),
        side_effect=deployed if isinstance(deployed, Exception) else None,
    )
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        patch.object(info_module, '_api_client', return_value=api),
        patch.object(
            info_module, '_resolve_app_or_exit', return_value='myapp'
        ),
        patch.object(publishable_key, '_live_deployment_ids', live_ids),
        patch.object(info_module, '_resolve_target', return_value=target),
        patch.object(info_module, '_keys_of', check),
        patch.dict('os.environ', {'CI': 'true'} if ci else {}),
        patch('sys.stdout', stdout),
        patch('awscli.customizations.amplifygen3.base.sys.stderr', stderr),
        patch('sys.stderr', stderr),
    ):
        rc = BackendInfoCommand(MagicMock())._run_main(
            args or _args(),
            parsed_globals or _globals(),
        )
    check.live_ids = live_ids  # how often the environment's alias was read
    return rc, stdout.getvalue(), stderr.getvalue(), check


class TestBackendInfoOutput(unittest.TestCase):
    def test_prints_the_url_the_key_and_its_id(self):
        rc, out, err, _ = _run(_api(), deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn(f"Backend of {_TARGET}:", out)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(f'Publishable key:  {_KEY_VALUE}', out)
        self.assertIn('Key ID:           k-1', out)

    def test_a_printed_key_ends_with_the_live_credential_note(self):
        # The note publishable-key get prints under the same value, set
        # apart by a blank line as every trailing Note is.
        _, out, _, _ = _run(_api(), deployed=({'k-1'}, (), ()))
        self.assertTrue(
            out.endswith(
                '\n\nNote: this is a live credential. Keep it out of logs and '
                'source control.\n'
            ),
            out,
        )

    def test_an_unknown_key_prints_no_live_credential_note(self):
        _, out, _, _ = _run(
            _api(injected=_INJECTED_URL),
            deployed=AmplifyError('Failed to list aliases: denied'),
        )
        self.assertIn('(unknown: see the warning above)', out)
        self.assertNotIn('live credential', out)

    def test_json_output_carries_no_live_credential_note(self):
        _, out, _, _ = _run(
            _api(),
            deployed=({'k-1'}, (), ()),
            parsed_globals=_globals(output='json'),
        )
        self.assertNotIn('live credential', out)

    def test_names_the_variables_a_deployed_app_receives_them_as(self):
        _, out, _, _ = _run(
            _api(injected=_INJECTED_URL),
            deployed=({'k-1'}, (), ()),
        )
        self.assertIn(
            'A deployed app receives these as AMPLIFY_BACKEND_URL and '
            'AMPLIFY_BACKEND_PUBLISHABLE_KEY.',
            out,
        )

    def test_json_output_has_the_url_and_the_key_to_script_with(self):
        rc, out, _, _ = _run(
            _api(injected=_INJECTED_URL),
            deployed=({'k-1'}, (), ()),
            parsed_globals=_globals(output='json'),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {
                'AppName': 'myapp',
                'EnvironmentName': 'preview',
                'BranchArn': _BRANCH_ARN,
                'BackendUrl': _INJECTED_URL,
                'BackendUrlSource': 'DEPLOYMENT',
                'PublishableKeyId': 'k-1',
                'PublishableKey': _KEY_VALUE,
            },
        )

    def test_query_backend_url_prints_the_injected_url_alone(self):
        rc, out, _, _ = _run(
            _api(injected=_INJECTED_URL),
            deployed=({'k-1'}, (), ()),
            parsed_globals=_globals(
                output='text',
                query=jmespath.compile('BackendUrl'),
            ),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), _INJECTED_URL)

    def test_reads_the_branch_by_the_names_in_its_arn(self):
        api = _api()
        _run(api, deployed=({'k-1'}, (), ()))
        api.get_branch.assert_called_once_with(
            'myapp', 'preview', _BRANCH_NAME
        )


class TestWhichUrl(unittest.TestCase):
    """The URL is the ``AMPLIFY_BACKEND_URL`` the live deployment injected,
    which can be another host than the branch's own ``Backend.Url``. The
    branch's URL stands in, and the output says so, only when no live
    deployment says which URL the app got."""

    _NOTE = (
        "The URL is the branch's own, the one 'aws amplifygen3 branch "
        "get' shows, not the AMPLIFY_BACKEND_URL a deployment injects: "
    )
    _KEY_ONLY_FOOTER = (
        'A deployed app receives the key as AMPLIFY_BACKEND_PUBLISHABLE_KEY.'
    )

    def _json(self, api, **kwargs):
        _, out, _, _ = _run(
            api,
            parsed_globals=_globals(output='json'),
            **kwargs,
        )
        return json.loads(out)

    def test_the_url_is_the_one_the_live_deployment_injects(self):
        api = _api(injected=_INJECTED_URL)
        rc, out, err, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn(f'URL:              {_INJECTED_URL}', out)
        self.assertNotIn(_URL, out)
        self.assertNotIn(self._NOTE, out)

    def test_the_injected_url_needs_no_read_beyond_the_live_deployment(self):
        api = _api(injected=_INJECTED_URL)
        _, _, _, check = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(check.live_ids.call_count, 1)
        self.assertEqual(api.get_deployment.call_count, 1)
        api.list_environment_variables.assert_not_called()

    def test_nothing_deployed_yet_prints_the_branch_url_and_says_so(self):
        api = _api()
        rc, out, err, _ = _run(api, deployed=((), (), ()), live=())
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(
            self._NOTE + 'the environment has no active deployment yet.', out
        )
        self.assertIn(self._KEY_ONLY_FOOTER, out)
        self.assertNotIn('receives these as', out)

    def test_nothing_deployed_yet_is_the_branch_url_in_json(self):
        result = self._json(_api(), deployed=((), (), ()), live=())
        self.assertEqual(result['BackendUrl'], _URL)
        self.assertEqual(result['BackendUrlSource'], 'BRANCH')

    def test_a_live_deployment_that_injects_no_url_falls_back_and_names_it(
        self,
    ):
        rc, out, err, _ = _run(_api(), deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(
            self._NOTE
            + "the active deployment 'dep-1' returns no AMPLIFY_BACKEND_URL.",
            out,
        )

    def test_an_unreadable_live_deployment_prints_the_branch_url_as_for_the_key(
        self,
    ):
        # The key path's rule for the same case: the URL is still printed,
        # and the key reads as unknown. The key's warning says why, once.
        api = _api(injected=_INJECTED_URL)
        rc, out, err, _ = _run(
            api,
            deployed=AmplifyError('Failed to list aliases: denied'),
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(self._NOTE + 'see the warning above.', out)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertIn(
            'could not read the active deployment: Failed to list '
            'aliases: denied',
            err,
        )
        self.assertNotIn('could not read the active deployment', out)

    def test_a_rollout_whose_ends_inject_one_url_prints_it(self):
        api = _api(injected=_INJECTED_URL)
        _, out, err, _ = _run(
            api,
            deployed=({'k-1'}, (), ()),
            live=('dep-1', 'dep-2'),
        )
        self.assertEqual(err, '')
        self.assertIn(f'URL:              {_INJECTED_URL}', out)

    def test_a_rollout_whose_ends_inject_different_urls_prints_neither(self):
        # Each end serves part of the app's traffic: neither URL is the one.
        api = _api()
        api.get_deployment.side_effect = [
            _deployment(_INJECTED_URL),
            _deployment('https://other.example'),
        ]
        rc, out, _, _ = _run(
            api,
            deployed=({'k-1'}, (), ()),
            live=('dep-1', 'dep-2'),
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertNotIn(_INJECTED_URL, out)
        self.assertIn(
            self._NOTE + "the rollout's deployments inject different URLs.",
            out,
        )

    def test_one_unread_end_of_a_rollout_takes_the_url_from_neither(self):
        api = _api()
        api.get_deployment.side_effect = [
            _deployment(_INJECTED_URL),
            AmplifyError('denied'),
        ]
        _, out, _, _ = _run(
            api,
            deployed=({'k-1'}, (), ()),
            live=('dep-1', 'dep-2'),
        )
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(self._NOTE + "deployment 'dep-2': denied.", out)

    def test_a_branch_the_live_deployment_did_not_run_on_takes_nothing_from_it(
        self,
    ):
        # The live deployment's URL, like its key, is its own branch's: this
        # branch's URL and its only active key are printed instead.
        api = _api()
        api.get_deployment.return_value = _deployment(
            _INJECTED_URL,
            branch=_OLD_BRANCH_ARN,
        )
        _, out, err, _ = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        self.assertEqual(err, '')
        self.assertIn(f'URL:              {_URL}', out)
        self.assertNotIn(_INJECTED_URL, out)
        self.assertIn('Key ID:           k-1', out)
        self.assertIn(
            self._NOTE + 'the active deployment did not run on this branch.',
            out,
        )

    def test_a_live_deployment_on_another_branch_is_not_this_branchs_url(self):
        # The environment's one branch, and a live deployment that ran on
        # another (since replaced): its URL is that branch's.
        api = _api()
        api.get_deployment.return_value = _deployment(
            _INJECTED_URL,
            branch=_OLD_BRANCH_ARN,
        )
        _, out, _, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertIn(f'URL:              {_URL}', out)
        self.assertNotIn(_INJECTED_URL, out)
        self.assertIn(
            self._NOTE
            + "the active deployment 'dep-1' ran on another branch.",
            out,
        )

    def test_a_live_deployment_that_names_no_branch_is_not_taken_for_a_named_one(
        self,
    ):
        # A deployment can report no branch. Its URL may be another
        # branch's than the one --branch-arn names.
        api = _api()
        api.get_deployment.return_value = {
            'EnvironmentVariables': [
                {'Key': 'AMPLIFY_BACKEND_URL', 'Value': _INJECTED_URL},
            ],
        }
        _, out, _, _ = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            deployed=({'k-1'}, (), ()),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        self.assertIn(f'URL:              {_URL}', out)
        self.assertNotIn(_INJECTED_URL, out)
        self.assertIn(
            self._NOTE + "the active deployment 'dep-1' names no branch.",
            out,
        )

    def test_the_branch_the_live_deployment_ran_on_gets_its_injected_url(self):
        api = _api(injected=_INJECTED_URL)
        _, out, _, _ = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            deployed=({'k-1'}, (), ()),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        self.assertIn(f'URL:              {_INJECTED_URL}', out)
        self.assertIn('Key ID:           k-1', out)

    def test_a_backend_with_no_url_yet_still_says_its_status(self):
        # The branch's backend is not ready: what a deployment once injected
        # does not make it so.
        api = _api(injected=_INJECTED_URL)
        api.get_branch.return_value = {'Backend': {'Status': 'CREATING'}}
        rc, _, err, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('has no URL yet', err)


class TestTheUrlAndTheKeyComeFromOneDeployment(unittest.TestCase):
    """The pair printed is one a live deployment injected: never the URL of
    one deployment beside the key of another. The URL is taken from the live
    deployments only when every one of them injected it, so it is also the
    URL of whichever deployment the key came from.

    Driven with the real key analysis (``_keys_of`` is not mocked here)."""

    _VALUES = {'k-1': 'value-1', 'k-2': 'value-2'}

    #: An end whose read failed: ``_read_live`` gives no record for it.
    _UNREAD = 'unread'

    @classmethod
    def _live(cls, ends):
        """``_read_live``'s result for one live deployment per end: each
        ``(url, key id, branch)``, or :attr:`_UNREAD`."""
        deployments = []
        for n, end in enumerate(ends, start=1):
            deployment_id = f'dep-{n}'
            if end == cls._UNREAD:
                deployments.append(
                    (
                        deployment_id,
                        None,
                        f"deployment '{deployment_id}': denied",
                    ),
                )
                continue
            url, key_id, branch = end
            deployment = _deployment(url, branch=branch)
            if branch is None:
                del deployment['Branch']
            if key_id:
                deployment.setdefault('Branch', {})['Backend'] = {
                    'PublishableKeyId': key_id,
                }
            deployments.append((deployment_id, deployment, None))
        return deployments, None

    def test_every_rollout_shape(self):
        api = MagicMock()
        api.get_api_key.side_effect = lambda arn, key_id: {
            'ApiKey': self._VALUES[key_id],
        }
        end_options = [self._UNREAD] + list(
            itertools.product(
                (None, _INJECTED_URL, 'https://other.example'),
                (None, 'k-1', 'k-2'),
                (_BRANCH_ARN, _OLD_BRANCH_ARN, None),
            )
        )
        for count in (1, 2):
            for ends in itertools.product(end_options, repeat=count):
                with self.subTest(ends=ends):
                    live = self._live(ends)
                    url, _ = info_module._injected_url(live, _BRANCH_ARN)
                    _, value, _ = info_module._select_key(
                        api, _BRANCH_ARN, live
                    )
                    if url is None:
                        continue
                    # Every live deployment ran on this branch and injected
                    # this URL ...
                    self.assertTrue(
                        all(
                            end != self._UNREAD
                            and end[0] == url
                            and end[2] == _BRANCH_ARN
                            for end in ends
                        )
                    )
                    # ... so a key named beside it is one of theirs.
                    if value is not None:
                        self.assertTrue(
                            any(
                                self._VALUES.get(end[1]) == value
                                for end in ends
                            )
                        )

    def test_a_rollout_end_is_named_as_the_rollouts_not_the_active_one(self):
        # During a rollout only one end is the active deployment, and the
        # one on another branch may be the canary, so neither is called it.
        live = self._live(
            [
                (_INJECTED_URL, 'k-1', _BRANCH_ARN),
                (_INJECTED_URL, 'k-1', _OLD_BRANCH_ARN),
            ]
        )
        _, problem = info_module._injected_url(live, _BRANCH_ARN)
        self.assertEqual(
            problem, "the rollout's deployment 'dep-2' ran on another branch"
        )

    def test_the_only_deployment_is_named_as_the_active_one(self):
        live = self._live([(_INJECTED_URL, 'k-1', _OLD_BRANCH_ARN)])
        _, problem = info_module._injected_url(live, _BRANCH_ARN)
        self.assertEqual(
            problem, "the active deployment 'dep-1' ran on another branch"
        )


class TestWhichKey(unittest.TestCase):
    def test_the_key_the_live_deployment_names_by_id(self):
        api = _api(
            keys=[
                {'ApiKeyId': 'k-1', 'Status': 'ACTIVE'},
                {'ApiKeyId': 'k-2', 'Status': 'ACTIVE'},
            ]
        )
        _, out, err, _ = _run(api, deployed=({'k-2'}, (), ()))
        api.get_api_key.assert_called_once_with(_BRANCH_ARN, 'k-2')
        api.list_api_keys.assert_not_called()
        self.assertIn('Key ID:           k-2', out)
        self.assertEqual(err, '')

    def test_the_value_a_live_deployment_recorded_when_it_names_no_id(self):
        api = _api()
        _, out, _, _ = _run(api, deployed=((), {'recorded-value'}, ()))
        api.get_api_key.assert_not_called()
        self.assertIn('Publishable key:  recorded-value', out)
        self.assertNotIn('Key ID', out)

    def test_before_any_deployment_the_only_active_key(self):
        api = _api()
        _, out, err, _ = _run(api, deployed=((), (), ()), live=())
        api.list_api_keys.assert_called_once_with(_BRANCH_ARN, status='ACTIVE')
        self.assertIn('Key ID:           k-1', out)
        self.assertEqual(err, '')

    def test_two_active_keys_and_no_live_deployment_name_no_key(self):
        api = _api(
            keys=[
                {'ApiKeyId': 'k-1', 'Status': 'ACTIVE'},
                {'ApiKeyId': 'k-2', 'Status': 'ACTIVE'},
            ]
        )
        rc, out, err, _ = _run(api, deployed=((), (), ()), live=())
        # Still a result: the URL is printed and the key reads as unknown.
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn('Warning: could not tell which publishable key', err)
        self.assertIn(
            'the environment has no active deployment, and the branch has 2 '
            'active keys',
            err,
        )
        self.assertIn('backend publishable-key list', err)
        api.get_api_key.assert_not_called()

    def test_live_deployments_on_different_keys_name_no_key(self):
        rc, out, err, _ = _run(_api(), deployed=({'k-1', 'k-2'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn("the rollout's deployments use different keys", err)

    def test_an_unknown_key_is_null_in_json_not_a_guess(self):
        api = _api(
            keys=[
                {'ApiKeyId': 'k-1', 'Status': 'ACTIVE'},
                {'ApiKeyId': 'k-2', 'Status': 'ACTIVE'},
            ]
        )
        _, out, _, _ = _run(
            api,
            parsed_globals=_globals(output='json'),
        )
        result = json.loads(out)
        self.assertEqual(result['BackendUrl'], _URL)
        self.assertIsNone(result['PublishableKey'])
        self.assertIsNone(result['PublishableKeyId'])

    def test_a_failed_deployment_check_names_no_key_and_says_why(self):
        # No fallback to the active key: with the live deployment unread, that
        # key is not known to be the one the app runs with.
        api = _api()
        rc, out, err, _ = _run(
            api,
            deployed=AmplifyError('Failed to list aliases: denied'),
        )
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn(
            'could not read the active deployment: Failed to list '
            'aliases: denied',
            err,
        )
        api.list_api_keys.assert_not_called()
        api.get_api_key.assert_not_called()

    def test_a_live_deployment_whose_key_could_not_be_read_names_no_key(self):
        # The branch has exactly one active key, and it is still not named: a
        # live deployment exists whose key is unknown, so it may be another.
        api = _api()
        unread = ["deployment 'dep-1' has no recorded variables"]
        rc, out, err, _ = _run(api, deployed=((), (), unread))
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertNotIn(_KEY_VALUE, out)
        self.assertNotIn('Key ID', out)
        self.assertIn("deployment 'dep-1' has no recorded variables", err)
        api.list_api_keys.assert_not_called()
        api.get_api_key.assert_not_called()

    def test_every_unread_reason_is_reported(self):
        unread = [
            "deployment 'dep-1': denied",
            "deployment 'dep-2' withheld it",
        ]
        _, _, err, _ = _run(_api(), deployed=((), (), unread))
        self.assertIn(
            "deployment 'dep-1': denied; deployment 'dep-2' withheld it", err
        )

    def test_one_readable_end_does_not_name_the_key_while_the_other_is_unread(
        self,
    ):
        # A rollout's two ends: one names a key, the other could not be read,
        # and could name another.
        api = _api()
        rc, out, err, _ = _run(
            api,
            deployed=({'k-1'}, (), ["deployment 'dep-2': denied"]),
        )
        self.assertEqual(rc, 0)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn("deployment 'dep-2': denied", err)
        api.get_api_key.assert_not_called()

    def test_an_unread_key_is_null_in_json(self):
        _, out, _, _ = _run(
            _api(),
            deployed=((), (), ['deployment dep-1: denied']),
            parsed_globals=_globals(output='json'),
        )
        result = json.loads(out)
        self.assertEqual(result['BackendUrl'], _URL)
        self.assertIsNone(result['PublishableKey'])
        self.assertIsNone(result['PublishableKeyId'])

    def test_an_id_and_a_recorded_value_of_the_same_key_are_one_key(self):
        # A rollout can report one end by id and the other only by the value
        # it recorded: the same key, however it was named.
        api = _api()
        rc, out, err, _ = _run(api, deployed=({'k-1'}, {_KEY_VALUE}, ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn(f'Publishable key:  {_KEY_VALUE}', out)
        self.assertIn('Key ID:           k-1', out)
        api.get_api_key.assert_called_once_with(_BRANCH_ARN, 'k-1')

    def test_an_id_and_a_recorded_value_of_another_key_are_different_keys(
        self,
    ):
        api = _api()
        rc, out, err, _ = _run(
            api, deployed=({'k-1'}, {'another-keys-value'}, ())
        )
        self.assertEqual(rc, 0)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn("the rollout's deployments use different keys", err)

    def test_an_id_and_two_recorded_values_are_different_keys_whatever_they_are(
        self,
    ):
        # Even when one of the values is the id's key, another is not.
        _, out, err, _ = _run(
            _api(),
            deployed=({'k-1'}, {_KEY_VALUE, 'another-keys-value'}, ()),
        )
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn("the rollout's deployments use different keys", err)

    def test_two_key_ids_are_different_keys_without_reading_either(self):
        api = _api()
        _, _, err, _ = _run(api, deployed=({'k-1', 'k-2'}, {_KEY_VALUE}, ()))
        self.assertIn("the rollout's deployments use different keys", err)
        api.get_api_key.assert_not_called()

    def test_a_key_that_cannot_be_read_cannot_be_compared_with_a_recorded_value(
        self,
    ):
        api = _api()
        api.get_api_key.side_effect = AmplifyError('denied')
        rc, out, err, _ = _run(api, deployed=({'k-1'}, {_KEY_VALUE}, ()))
        self.assertEqual(rc, 0)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn("could not read key 'k-1': denied", err)
        self.assertNotIn('different keys', err)

    def test_a_key_that_comes_back_with_no_value_is_unknown_not_blank(self):
        api = _api(key_value='')
        rc, out, err, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertIn("key 'k-1' came back with no value", err)

    def test_an_only_active_key_that_cannot_be_read_names_no_id_either(self):
        # No live deployment, so the one active key stands in -- but its value
        # cannot be read: nothing is named, not even the id.
        api = _api()
        api.get_api_key.side_effect = AmplifyError('denied')
        rc, out, err, _ = _run(api, deployed=((), (), ()), live=())
        self.assertEqual(rc, 0)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertNotIn('Key ID', out)
        self.assertNotIn('k-1', out)
        self.assertIn("could not read key 'k-1': denied", err)

    def test_an_only_active_key_that_cannot_be_read_is_null_in_json(self):
        api = _api()
        api.get_api_key.side_effect = AmplifyError('denied')
        _, out, _, _ = _run(
            api,
            deployed=((), (), ()),
            live=(),
            parsed_globals=_globals(output='json'),
        )
        result = json.loads(out)
        self.assertEqual(result['BackendUrl'], _URL)
        self.assertIsNone(result['PublishableKeyId'])
        self.assertIsNone(result['PublishableKey'])

    def test_an_only_active_key_with_no_value_names_no_id_either(self):
        rc, out, err, _ = _run(
            _api(key_value=''), deployed=((), (), ()), live=()
        )
        self.assertEqual(rc, 0)
        self.assertNotIn('Key ID', out)
        self.assertIn("key 'k-1' came back with no value", err)

    def test_a_live_deployment_that_names_no_key_names_no_key(self):
        # A live deployment exists and carries no key (it predates the backend,
        # or recorded none): the branch's one active key is not known to be
        # what the app runs with, so nothing is named.
        api = _api()
        rc, out, err, _ = _run(api, deployed=((), (), ()), live=('dep-1',))
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn(
            'Publishable key:  (unknown: see the warning above)', out
        )
        self.assertNotIn('Key ID', out)
        self.assertNotIn(_KEY_VALUE, out)
        self.assertIn(
            "the active deployment 'dep-1' names no publishable key", err
        )
        api.list_api_keys.assert_not_called()
        api.get_api_key.assert_not_called()

    def test_several_live_deployments_that_name_no_key_are_all_named(self):
        _, _, err, _ = _run(
            _api(), deployed=((), (), ()), live=('dep-1', 'dep-2')
        )
        self.assertIn(
            "the rollout's deployments 'dep-1', 'dep-2' name no "
            'publishable key',
            err,
        )

    def test_nothing_deployed_yet_still_uses_the_only_active_key(self):
        # The first-deploy case: no live deployment at all.
        api = _api()
        rc, out, err, _ = _run(api, deployed=((), (), ()), live=())
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertIn('Key ID:           k-1', out)
        api.list_api_keys.assert_called_once_with(_BRANCH_ARN, status='ACTIVE')

    def test_the_live_deployment_that_carries_no_key_as_the_service_returns_it(
        self,
    ):
        # Real key analysis, over a deployment shaped like the one the reviewer
        # described: no PublishableKeyId, and a variables list without the key.
        api = _api()
        deployment = {
            'Branch': {'BranchArn': _BRANCH_ARN, 'Backend': {'Url': _URL}},
            'EnvironmentVariables': [
                {'Key': 'SOME_OTHER_VARIABLE', 'Value': 'x'}
            ],
        }
        key_id, value, problem = info_module._select_key(
            api,
            _BRANCH_ARN,
            ([('dep-1', deployment, None)], None),
        )
        self.assertEqual((key_id, value), (None, None))
        self.assertIn(
            "the active deployment 'dep-1' names no publishable key", problem
        )
        api.list_api_keys.assert_not_called()

    def test_a_live_read_with_no_deployments_is_nothing_deployed(self):
        api = _api()
        key_id, value, problem = info_module._select_key(
            api, _BRANCH_ARN, ([], None)
        )
        self.assertEqual((key_id, value, problem), ('k-1', _KEY_VALUE, None))

    def test_a_key_that_cannot_be_read_still_prints_the_url(self):
        api = _api()
        api.get_api_key.side_effect = AmplifyError('denied')
        rc, out, err, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertIn(f'URL:              {_URL}', out)
        self.assertIn("could not read key 'k-1': denied", err)

    def test_a_branch_arn_alone_checks_no_deployment(self):
        # --branch-arn names no environment to read a live deployment of.
        api = _api()
        _, out, _, check = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            target=(_BRANCH_ARN, _BRANCH_ARN, None),
        )
        check.assert_not_called()
        self.assertIn('Key ID:           k-1', out)


class TestBranchName(unittest.TestCase):
    """``--branch-name`` is the user naming the branch, as ``--branch-arn``
    is: nothing is inferred from what is live."""

    def test_a_branch_name_is_an_explicit_choice(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        rc, out, _, _ = _run(
            api,
            args=_args(branch_name='source-upload'),
            target=(_OLD_BRANCH_ARN, "branch 'source-upload'", None),
        )
        self.assertEqual(rc, 0)
        # Neither the environment's branches nor its live deployments were
        # read to pick one.
        api.list_branches.assert_not_called()
        api.get_deployment.assert_not_called()
        self.assertIn('Key ID:           k-1', out)

    def test_without_a_name_several_branches_are_still_inferred(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        rc, _, _, _ = _run(
            api,
            args=_args(branch_name=None),
            deployed=({'k-1'}, (), ()),
        )
        self.assertEqual(rc, 0)
        api.list_branches.assert_called_once()


class TestWhichBranch(unittest.TestCase):
    """An environment can hold several branches. The one its app uses is the
    one its live deployment ran against."""

    def _branch_names(self, api):
        return [call.args[2] for call in api.get_branch.call_args_list]

    def test_the_live_deployments_branch_is_used_when_there_are_several(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        rc, out, err, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self.assertEqual(self._branch_names(api), [_BRANCH_NAME])
        self.assertIn(f'URL:              {_URL}', out)

    def test_whichever_of_the_branches_it_ran_on_is_the_one_used(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _OLD_BRANCH_ARN}
        }
        _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(self._branch_names(api), ['source-upload'])
        api.get_api_key.assert_called_once_with(_OLD_BRANCH_ARN, 'k-1')

    def test_json_output_names_the_branch(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        _, out, _, _ = _run(
            api,
            deployed=({'k-1'}, (), ()),
            parsed_globals=_globals(output='json'),
        )
        self.assertEqual(json.loads(out)['BranchArn'], _BRANCH_ARN)

    def test_nothing_live_among_several_branches_lists_them_instead_of_guessing(
        self,
    ):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        rc, out, err, _ = _run(api, live=(), ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn("has 2 branches. Pass --branch-name with one of:", err)
        self.assertIn("or --branch-arn with one of:", err)
        self.assertIn(_OLD_BRANCH_ARN, err)
        self.assertIn(_BRANCH_ARN, err)
        self.assertEqual(out, '')
        api.get_branch.assert_not_called()

    def test_a_live_deployment_that_reports_no_branch_cannot_pick_one(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {}
        rc, _, err, _ = _run(api, ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('has 2 branches', err)

    def test_live_deployments_on_different_branches_cannot_pick_one(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.side_effect = [
            {'Branch': {'BranchArn': _OLD_BRANCH_ARN}},
            {'Branch': {'BranchArn': _BRANCH_ARN}},
        ]
        rc, _, err, _ = _run(api, live=('dep-1', 'dep-2'), ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('has 2 branches', err)

    def test_a_live_deployments_branch_that_is_not_listed_is_not_used(self):
        other = _BRANCH_ARN.replace(
            'preview/branch/' + _BRANCH_NAME, 'preview/branch/gone'
        )
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {'Branch': {'BranchArn': other}}
        rc, _, err, _ = _run(api, ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('has 2 branches', err)

    def test_an_unreadable_live_deployment_falls_back_to_listing_them(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.side_effect = AmplifyError('denied')
        rc, _, err, _ = _run(api, ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('has 2 branches', err)

    def _pick(self, arn):
        return patch(
            'awscli.customizations.amplifygen3.backend.utils.'
            'pick_required_option',
            return_value=arn,
        )

    def test_several_branches_it_cannot_tell_apart_are_picked_from(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        with self._pick(_OLD_BRANCH_ARN) as pick:
            rc, out, _, _ = _run(api, live=())
        self.assertEqual(rc, 0)
        title, rows = pick.call_args.args
        self.assertIn(f'The {_TARGET} has 2 branches.', title)
        self.assertEqual(list(rows.values()), [_OLD_BRANCH_ARN, _BRANCH_ARN])
        self.assertEqual(self._branch_names(api), ['source-upload'])
        self.assertEqual(api.list_branches.call_count, 1)
        self.assertIn(f'URL:              {_URL}', out)

    def test_a_picked_branch_the_live_deployment_did_not_run_on_has_no_deployed_key(
        self,
    ):
        # As with --branch-arn: the live deployment ran on another branch,
        # so its key is not this branch's; the branch's only active key is.
        other = _BRANCH_ARN.replace(
            'preview/branch/' + _BRANCH_NAME, 'preview/branch/gone'
        )
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {'Branch': {'BranchArn': other}}
        with self._pick(_BRANCH_ARN):
            rc, out, err, check = _run(api)
        self.assertEqual(rc, 0)
        check.assert_not_called()
        api.list_api_keys.assert_called_once_with(_BRANCH_ARN, status='ACTIVE')
        self.assertIn('Key ID:           k-1', out)
        self.assertEqual(err, '')

    def test_a_branch_the_live_deployment_did_not_run_on_has_no_deployed_key(
        self,
    ):
        # The live deployment's key belongs to its own branch, not this one:
        # this branch's key is its only active one.
        api = _api()
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _OLD_BRANCH_ARN}
        }
        _, out, err, check = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        check.assert_not_called()
        self.assertIn('Key ID:           k-1', out)
        self.assertEqual(err, '')

    def test_the_branch_the_live_deployment_ran_on_uses_its_deployed_key(self):
        api = _api()
        _, out, _, check = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            deployed=({'k-1'}, (), ()),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        check.assert_called_once()
        self.assertIn('Key ID:           k-1', out)


class TestBranchesListedOnce(unittest.TestCase):
    """However the branch is resolved, ``ListBranches`` is called once."""

    def test_a_single_branch(self):
        api = _api()
        _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(api.list_branches.call_count, 1)

    def test_several_branches_resolved_through_the_live_deployment(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        rc, _, _, _ = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(api.list_branches.call_count, 1)

    def test_several_branches_that_cannot_be_told_apart(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        rc, _, err, _ = _run(api, live=(), ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('has 2 branches', err)
        self.assertEqual(api.list_branches.call_count, 1)

    def test_no_branch_at_all(self):
        api = _api(branches=())
        rc, _, err, _ = _run(api)
        self.assertNotEqual(rc, 0)
        self.assertIn(
            "No branch found for environment 'preview' of app 'myapp'", err
        )
        self.assertEqual(api.list_branches.call_count, 1)

    def test_an_explicit_branch_arn_lists_nothing(self):
        api = _api()
        _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            deployed=({'k-1'}, (), ()),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        api.list_branches.assert_not_called()


class TestLiveDeploymentsReadOnce(unittest.TestCase):
    """The environment's alias and live deployments are read once however the
    branch is resolved: the choice of branch and the choice of key share the
    read."""

    def _assert_read_once(self, api, check, deployments=1):
        self.assertEqual(check.live_ids.call_count, 1)
        self.assertEqual(api.get_deployment.call_count, deployments)

    def test_a_single_branch(self):
        api = _api()
        _, _, _, check = _run(api, deployed=({'k-1'}, (), ()))
        self._assert_read_once(api, check)

    def test_several_branches_resolved_through_the_live_deployment(self):
        # Resolving the branch and choosing the key both need the live
        # deployment: it is read once for both.
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        rc, _, err, check = _run(api, deployed=({'k-1'}, (), ()))
        self.assertEqual(rc, 0)
        self.assertEqual(err, '')
        self._assert_read_once(api, check)

    def test_two_live_deployments_are_each_read_once(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        api.get_deployment.return_value = {
            'Branch': {'BranchArn': _BRANCH_ARN}
        }
        _, _, _, check = _run(
            api,
            deployed=({'k-1'}, (), ()),
            live=('dep-1', 'dep-2'),
        )
        self._assert_read_once(api, check, deployments=2)

    def test_several_branches_that_cannot_be_told_apart(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        _, _, _, check = _run(api, live=(), ci=True)
        self.assertEqual(check.live_ids.call_count, 1)
        api.get_deployment.assert_not_called()

    def test_a_branch_arn_reads_them_once_for_both_questions(self):
        # Which branch they ran on, and which key they use.
        api = _api()
        _, _, _, check = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            deployed=({'k-1'}, (), ()),
            target=(_BRANCH_ARN, _TARGET, ('myapp', 'preview')),
        )
        self._assert_read_once(api, check)

    def test_an_unreadable_alias_is_read_once_and_reported_once(self):
        api = _api(branches=(_OLD_BRANCH_ARN, _BRANCH_ARN))
        rc, _, err, check = _run(api, deployed=AmplifyError('denied'), ci=True)
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)  # cannot pick a branch
        self.assertEqual(check.live_ids.call_count, 1)

    def test_a_branch_arn_alone_checks_no_deployment_when_it_names_no_environment(
        self,
    ):
        api = _api()
        _, _, _, check = _run(
            api,
            args=_args(branch_arn=_BRANCH_ARN),
            target=(_BRANCH_ARN, _BRANCH_ARN, None),
        )
        check.live_ids.assert_not_called()
        api.get_deployment.assert_not_called()


class TestAKeyIsNamedOnlyWhenDetermined(unittest.TestCase):
    """The contract of ``_select_key``, over every path through it: it reports
    a problem or names a key, never both. A problem comes with no id and no
    value; no problem comes with a real value."""

    _VALUE = _KEY_VALUE

    def _api(self, read, active):
        api = MagicMock()
        if read == 'ok':
            api.get_api_key.side_effect = lambda arn, key_id: {
                'ApiKey': self._VALUE
            }
        elif read == 'empty':
            api.get_api_key.return_value = {'ApiKey': ''}
        else:
            api.get_api_key.side_effect = AmplifyError('denied')
        if active == 'error':
            api.list_api_keys.side_effect = AmplifyError('denied')
        else:
            api.list_api_keys.return_value = [
                {'ApiKeyId': f'k-{n}', 'Status': 'ACTIVE'}
                for n in range(1, active + 1)
            ]
        return api

    def test_every_combination_keeps_the_contract(self):
        lives = {
            'no live deployment': None,
            'alias unreadable': (
                None,
                'could not read the active deployment: denied',
            ),
            'nothing deployed': ([], None),
            'a live deployment': ([('dep-1', {}, None)], None),
        }
        ids_options = [(), ('k-1',), ('k-1', 'k-2')]
        values_options = [(), (self._VALUE,), (self._VALUE, 'another')]
        unread_options = [[], ["deployment 'dep-1': denied"]]
        checked = 0
        for live_name, live in lives.items():
            for ids in ids_options:
                for values in values_options:
                    for unread in unread_options:
                        for read in ('ok', 'empty', 'denied'):
                            for active in (0, 1, 2, 'error'):
                                case = (
                                    live_name,
                                    ids,
                                    values,
                                    unread,
                                    read,
                                    active,
                                )
                                with (
                                    self.subTest(case=case),
                                    patch.object(
                                        info_module,
                                        '_keys_of',
                                        return_value=(
                                            set(ids),
                                            set(values),
                                            list(unread),
                                        ),
                                    ),
                                ):
                                    key_id, value, problem = (
                                        info_module._select_key(
                                            self._api(read, active),
                                            _BRANCH_ARN,
                                            live,
                                        )
                                    )
                                    carries_nothing = (
                                        live is not None
                                        and live[0]
                                        and not ids
                                        and not values
                                    )
                                    if carries_nothing:
                                        # Live, and no key: never the active key.
                                        self.assertIsNotNone(problem, case)
                                    if problem:
                                        self.assertIsNone(key_id)
                                        self.assertIsNone(value)
                                    else:
                                        self.assertTrue(value)
                                        # An id, when there is one, is one the
                                        # live deployments or the branch named.
                                        if key_id is not None:
                                            self.assertTrue(
                                                key_id in ids
                                                or key_id == 'k-1',
                                                case,
                                            )
                                checked += 1
        self.assertEqual(checked, 4 * 3 * 3 * 2 * 3 * 4)


class TestBackendInfoFailures(unittest.TestCase):
    def test_a_backend_with_no_url_yet_says_its_status(self):
        api = _api()
        api.get_branch.return_value = {'Backend': {'Status': 'CREATING'}}
        rc, _, err, _ = _run(api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn(f'The backend of {_TARGET} has no URL yet', err)
        self.assertIn('(status CREATING)', err)
        api.get_api_key.assert_not_called()

    def test_a_branch_without_a_backend_has_no_url_either(self):
        api = _api()
        api.get_branch.return_value = {}
        rc, _, err, _ = _run(api)
        self.assertEqual(rc, GENERAL_ERROR_RC)
        self.assertIn('has no URL yet.', err)

    def test_a_value_that_is_not_a_branch_arn_is_refused(self):
        rc, _, err, _ = _run(
            _api(),
            args=_args(branch_arn='not-an-arn'),
            target=('not-an-arn', 'not-an-arn', None),
        )
        self.assertEqual(rc, PARAM_VALIDATION_ERROR_RC)
        self.assertIn('--branch-arn must name a branch', err)


class TestBackendInfoRegistration(unittest.TestCase):
    def test_it_is_a_backend_subcommand(self):
        names = [sub['name'] for sub in BackendCommand.SUBCOMMANDS]
        self.assertIn('info', names)

    def test_it_takes_the_branch_targeting_options(self):
        table = BackendInfoCommand(MagicMock())._build_arg_table()
        self.assertTrue({'app', 'env', 'branch-arn'} <= set(table))

    def test_the_help_names_the_values_and_how_to_script_them(self):
        description = BackendInfoCommand.DESCRIPTION
        self.assertIn('AMPLIFY_BACKEND_URL', description)
        self.assertIn('AMPLIFY_BACKEND_PUBLISHABLE_KEY', description)
        self.assertIn('--query BackendUrl', description)

    def test_the_help_says_where_the_url_comes_from(self):
        # The URL a deployment injects, and the branch's own (``branch
        # get``) only as a fallback the output names.
        description = BackendInfoCommand.DESCRIPTION
        self.assertIn('the AMPLIFY_BACKEND_URL it injected', description)
        self.assertIn('``branch get``', description)
        self.assertIn('BackendUrlSource', description)


if __name__ == '__main__':
    unittest.main()
