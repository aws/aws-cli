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
"""Unit tests for ``logs.s3_buckets``: the bucket each log type is
delivered to, shared by ``logs-config edit`` and ``env edit``."""

import json
import unittest
from argparse import Namespace
from unittest.mock import MagicMock

from botocore.exceptions import ClientError

from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.logs import s3_buckets
from awscli.customizations.amplifygen3.logs.s3_buckets import (
    ACCESS,
    DATABASE,
    DELIVERY_STATEMENT_SID,
    FIREWALL,
    LOG_TYPES,
    MANAGED_BUCKET_FLAG,
    ManagedLogBuckets,
    account_regional_suffix,
    app_name_hash,
    bucket_arn,
    bucket_partition,
    build_s3_bucket_args,
    collect_s3_bucket_flags,
    delivery_policy_statement,
    ensure_managed_bucket,
    managed_bucket_name,
    prompt_for_buckets,
    resolve_bucket_kwargs,
    s3_delivery_on,
    stored_bucket_arn,
)

ACCOUNT = '111122223333'


def _client_error(code, operation='Op'):
    return ClientError({'Error': {'Code': code, 'Message': code}}, operation)


class FakeS3:
    """Records calls; ``errors`` maps a method name to the error it raises,
    ``policy`` is what get_bucket_policy returns (None: no policy)."""

    def __init__(self, errors=None, policy=None):
        self.calls = []
        self.errors = errors or {}
        self.policy = policy

    def _record(self, name, kwargs):
        self.calls.append((name, kwargs))
        if name in self.errors:
            raise self.errors[name]

    def head_bucket(self, **kwargs):
        self._record('head_bucket', kwargs)

    def create_bucket(self, **kwargs):
        self._record('create_bucket', kwargs)

    def put_public_access_block(self, **kwargs):
        self._record('put_public_access_block', kwargs)

    def put_bucket_encryption(self, **kwargs):
        self._record('put_bucket_encryption', kwargs)

    def get_bucket_policy(self, **kwargs):
        self._record('get_bucket_policy', kwargs)
        if self.policy is None:
            raise _client_error('NoSuchBucketPolicy')
        return {'Policy': json.dumps(self.policy)}

    def put_bucket_policy(self, **kwargs):
        self._record('put_bucket_policy', kwargs)

    def names(self):
        return [name for name, _ in self.calls]

    def kwargs_of(self, name):
        return [kwargs for called, kwargs in self.calls if called == name]


class TestManagedBucketName(unittest.TestCase):
    def test_the_documented_example(self):
        self.assertEqual(
            managed_bucket_name(
                FIREWALL,
                '111122223333',
                'us-east-1',
                'my-app',
            ),
            'ag3-firewall-logs-my-app-111122223333-us-east-1-an',
        )

    def test_the_documented_example_of_a_cut_app_name(self):
        self.assertEqual(
            managed_bucket_name(
                FIREWALL,
                '123456789012',
                'ap-southeast-2',
                'my-very-long-application-name-1',
            ),
            'ag3-firewall-logs-my-ve-01yu60k2-123456789012-ap-southeast-2-an',
        )

    def test_each_log_type_has_its_own_bucket(self):
        names = {
            managed_bucket_name(lt, ACCOUNT, 'us-east-1', 'app')
            for lt in LOG_TYPES
        }
        self.assertEqual(
            names,
            {
                'ag3-access-logs-app-111122223333-us-east-1-an',
                'ag3-firewall-logs-app-111122223333-us-east-1-an',
                'ag3-database-logs-app-111122223333-us-east-1-an',
            },
        )

    def test_the_name_ends_in_the_account_regional_suffix(self):
        self.assertEqual(
            account_regional_suffix(ACCOUNT, 'eu-west-1'),
            '-111122223333-eu-west-1-an',
        )
        self.assertEqual(
            managed_bucket_name(ACCESS, ACCOUNT, 'eu-west-1', 'app'),
            'ag3-access-logs-app-111122223333-eu-west-1-an',
        )

    def test_an_app_name_that_just_fits_is_used_as_is(self):
        # The budget for the app here is 14 characters.
        name = managed_bucket_name(
            FIREWALL,
            ACCOUNT,
            'ap-southeast-2',
            'abcdefghijklmn',
        )
        self.assertEqual(
            name,
            'ag3-firewall-logs-abcdefghijklmn-111122223333-ap-southeast-2-an',
        )
        self.assertEqual(len(name), 63)

    def test_an_app_name_one_too_long_is_cut_and_hashed(self):
        app = 'abcdefghijklmno'
        name = managed_bucket_name(FIREWALL, ACCOUNT, 'ap-southeast-2', app)
        self.assertEqual(
            name,
            f'ag3-firewall-logs-abcde-{app_name_hash(app)}-111122223333-'
            'ap-southeast-2-an',
        )
        self.assertEqual(len(name), 63)

    def test_a_cut_that_ends_on_a_hyphen_drops_it(self):
        app = 'abcd-fghijklmnop'
        self.assertEqual(
            managed_bucket_name(FIREWALL, ACCOUNT, 'ap-southeast-2', app),
            f'ag3-firewall-logs-abcd-{app_name_hash(app)}-111122223333-'
            'ap-southeast-2-an',
        )

    def test_an_underscore_becomes_a_hyphen(self):
        name = managed_bucket_name(ACCESS, ACCOUNT, 'us-east-1', 'my_app_2')
        self.assertEqual(
            name,
            'ag3-access-logs-my-app-2-111122223333-us-east-1-an',
        )
        self.assertTrue(s3_buckets._valid_bucket_name(name), name)

    def test_a_cut_app_name_hashes_the_name_as_given(self):
        # The cut part loses its underscores, and the one the cut ends on
        # is dropped like a hyphen; the hash is of the app's real name.
        app = 'abcd_fghijklmnop'
        name = managed_bucket_name(FIREWALL, ACCOUNT, 'ap-southeast-2', app)
        self.assertEqual(
            name,
            f'ag3-firewall-logs-abcd-{app_name_hash(app)}-111122223333-'
            'ap-southeast-2-an',
        )
        self.assertNotEqual(
            app_name_hash(app),
            app_name_hash(
                app.replace('_', '-'),
            ),
        )
        self.assertTrue(s3_buckets._valid_bucket_name(name), name)

    def test_a_long_app_name_fits_in_every_region(self):
        app = 'a' * 40
        for region in ('us-east-1', 'ap-southeast-2', 'cn-northwest-1'):
            for log_type in LOG_TYPES:
                with self.subTest(region=region, log_type=log_type.key):
                    name = managed_bucket_name(
                        log_type,
                        ACCOUNT,
                        region,
                        app,
                    )
                    self.assertLessEqual(len(name), 63)
                    self.assertTrue(
                        s3_buckets._valid_bucket_name(name),
                        name,
                    )
                    self.assertRegex(
                        name,
                        rf'^ag3-{log_type.key}-logs-a+-'
                        rf'{app_name_hash(app)}-{ACCOUNT}-{region}-an$',
                    )

    def test_the_hash_keeps_apart_apps_that_start_the_same(self):
        first, second = (
            managed_bucket_name(DATABASE, ACCOUNT, 'us-east-1', app)
            for app in (
                'my-really-long-application-name-number-1',
                'my-really-long-application-name-number-2',
            )
        )
        self.assertNotEqual(first, second)


class TestAppNameHash(unittest.TestCase):
    def test_fnv1a_32_matches_the_reference_values(self):
        self.assertEqual(s3_buckets._fnv1a_32(''), 0x811C9DC5)
        self.assertEqual(s3_buckets._fnv1a_32('a'), 0xE40C292C)
        self.assertEqual(s3_buckets._fnv1a_32('foobar'), 0xBF9CF968)

    def test_it_hashes_utf16_code_units(self):
        # JavaScript's charCodeAt sees a character outside the BMP as two
        # surrogates.
        expected = 2166136261
        for unit in (0xD83D, 0xDE00):
            expected = ((expected ^ unit) * 16777619) & 0xFFFFFFFF
        self.assertEqual(s3_buckets._fnv1a_32('\U0001f600'), expected)

    def test_base36_left_padded_to_eight_characters(self):
        self.assertEqual(
            app_name_hash('my-very-long-application-name-1'),
            '01yu60k2',
        )
        self.assertEqual(app_name_hash(''), '00ztntfp')
        for app in ('a', 'my-app', 'x' * 40):
            self.assertRegex(app_name_hash(app), r'^[0-9a-z]{8}$')


class TestBucketArn(unittest.TestCase):
    def test_a_name_becomes_an_arn_in_the_partition(self):
        self.assertEqual(
            bucket_arn('my-bucket', '--x', 'aws'),
            'arn:aws:s3:::my-bucket',
        )
        self.assertEqual(
            bucket_arn('my-bucket', '--x', 'aws-cn'),
            'arn:aws-cn:s3:::my-bucket',
        )

    def test_an_arn_is_kept_with_its_own_partition(self):
        self.assertEqual(
            bucket_arn('arn:aws-us-gov:s3:::my.bucket', '--x', 'aws'),
            'arn:aws-us-gov:s3:::my.bucket',
        )

    def test_surrounding_whitespace_is_ignored(self):
        self.assertEqual(
            bucket_arn('  my-bucket ', '--x', 'aws'),
            'arn:aws:s3:::my-bucket',
        )

    def test_invalid_values_name_the_flag(self):
        for value in (
            'My_Bucket',
            'ab',
            '-bucket',
            'bucket-',
            'a..b',
            '192.168.0.1',
            'arn:aws:s3:::bucket/prefix',
            'arn:aws:s3:us-east-1:111122223333:accesspoint/ap',
            'arn:aws:iam::111122223333:role/r',
            '',
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValidationError) as ctx:
                    bucket_arn(value, '--firewall-log-s3-bucket', 'aws')
                self.assertIn('--firewall-log-s3-bucket', str(ctx.exception))

    def test_partition_follows_the_region(self):
        self.assertEqual(bucket_partition('us-east-1'), 'aws')
        self.assertEqual(bucket_partition('cn-north-1'), 'aws-cn')
        self.assertEqual(bucket_partition('us-gov-west-1'), 'aws-us-gov')
        self.assertEqual(bucket_partition('nowhere-1'), 'aws')


class TestDeliveryOnAndStoredBucket(unittest.TestCase):
    def test_every_log_type_follows_its_s3_rate(self):
        for log_type, rate_key in (
            (ACCESS, 'access_log_s3_sampling_rate'),
            (FIREWALL, 'firewall_log_s3_sampling_rate'),
            (DATABASE, 'database_log_s3_sampling_rate'),
        ):
            with self.subTest(log_type=log_type.key):
                self.assertTrue(s3_delivery_on(log_type, {rate_key: 5}))
                self.assertFalse(s3_delivery_on(log_type, {rate_key: 0}))
                self.assertFalse(s3_delivery_on(log_type, {}))

    def test_stored_bucket_of_each_log_type(self):
        body = {
            'Web': {'AccessLogConfig': {'S3Config': {'BucketArn': 'a'}}},
            'WafLogConfigs': [{'S3Config': {'BucketArn': 'w'}}],
            'Backend': {
                'DatabaseLogConfig': {
                    'S3Config': {'BucketArn': 'd'},
                }
            },
        }
        self.assertEqual(stored_bucket_arn(ACCESS, body), 'a')
        self.assertEqual(stored_bucket_arn(FIREWALL, body), 'w')
        self.assertEqual(stored_bucket_arn(DATABASE, body), 'd')
        for log_type in LOG_TYPES:
            self.assertIsNone(stored_bucket_arn(log_type, {}))


class FakeManaged:
    """Stands in for ManagedLogBuckets."""

    partition = 'aws'

    def __init__(self, created=True, shared=False):
        self.created = created
        self.is_shared = shared
        self.calls = []

    def name(self, log_type):
        return f'ag3-{log_type.key}-logs-app-{ACCOUNT}-us-east-1-an'

    def shared(self, log_type):
        return self.is_shared

    def __call__(self, log_type):
        self.calls.append(log_type)
        return f'arn:aws:s3:::{self.name(log_type)}', self.created


class TestResolveBucketKwargs(unittest.TestCase):
    ALL_ON = {
        'access_log_s3_sampling_rate': 10,
        'firewall_log_s3_sampling_rate': 20,
        'database_log_s3_sampling_rate': 30,
    }

    def _no_body(self):
        self.fail('the environment was read')

    def test_named_buckets_are_sent_and_shown(self):
        supplied = {
            'access_log_s3_bucket': 'arn:aws:s3:::a',
            'firewall_log_s3_bucket': 'arn:aws:s3:::w',
            'database_log_s3_bucket': 'arn:aws:s3:::d',
        }
        managed = FakeManaged()
        wire, shown = resolve_bucket_kwargs(
            self.ALL_ON,
            supplied,
            self._no_body,
            managed,
        )
        self.assertEqual(
            wire,
            {
                'access_log_s3_bucket_arn': 'arn:aws:s3:::a',
                'firewall_log_s3_bucket_arn': 'arn:aws:s3:::w',
                'database_log_s3_bucket_arn': 'arn:aws:s3:::d',
            },
        )
        self.assertEqual(
            list(shown),
            [
                'access_log_s3_bucket',
                'firewall_log_s3_bucket',
                'database_log_s3_bucket',
            ],
        )
        self.assertEqual(managed.calls, [])

    def test_managed_bucket_covers_every_log_type_without_a_name(self):
        managed = FakeManaged()
        wire, shown = resolve_bucket_kwargs(
            self.ALL_ON,
            {
                'firewall_log_s3_bucket': 'arn:aws:s3:::w',
                MANAGED_BUCKET_FLAG: True,
            },
            self._no_body,
            managed,
        )
        self.assertEqual(managed.calls, [ACCESS, DATABASE])
        self.assertEqual(wire['firewall_log_s3_bucket_arn'], 'arn:aws:s3:::w')
        self.assertEqual(
            wire['access_log_s3_bucket_arn'],
            f'arn:aws:s3:::ag3-access-logs-app-{ACCOUNT}-us-east-1-an',
        )
        self.assertIn('(new managed bucket)', shown['database_log_s3_bucket'])

    def test_a_reused_managed_bucket_is_shown_as_such(self):
        _, shown = resolve_bucket_kwargs(
            {'access_log_s3_sampling_rate': 10},
            {MANAGED_BUCKET_FLAG: True},
            self._no_body,
            FakeManaged(created=False),
        )
        self.assertTrue(
            shown['access_log_s3_bucket'].endswith('(managed bucket)'),
        )

    def test_the_stored_bucket_is_kept_and_not_shown(self):
        body = {'WafLogConfigs': [{'S3Config': {'BucketArn': 'arn:stored'}}]}
        wire, shown = resolve_bucket_kwargs(
            {'firewall_log_s3_sampling_rate': 20},
            {},
            lambda: body,
            FakeManaged(),
        )
        self.assertEqual(wire, {'firewall_log_s3_bucket_arn': 'arn:stored'})
        self.assertEqual(shown, {})

    def test_no_bucket_anywhere_fails_naming_both_ways_out(self):
        managed = FakeManaged()
        for log_type, values in (
            (ACCESS, {'access_log_s3_sampling_rate': 10}),
            (FIREWALL, {'firewall_log_s3_sampling_rate': 10}),
            (DATABASE, {'database_log_s3_sampling_rate': 30}),
        ):
            with self.subTest(log_type=log_type.key):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_bucket_kwargs(values, {}, dict, managed)
                self.assertIn(log_type.label, str(ctx.exception))
                self.assertIn(log_type.option, ctx.exception.hint)
                self.assertIn('--managed-bucket', ctx.exception.hint)
        self.assertEqual(managed.calls, [])

    def test_a_failing_check_creates_no_bucket(self):
        # The access logs would get a managed bucket, but the firewall
        # logs have none: nothing may be created before that fails.
        managed = FakeManaged()
        with self.assertRaises(ValidationError):
            resolve_bucket_kwargs(
                {
                    'access_log_s3_sampling_rate': 10,
                    'firewall_log_s3_sampling_rate': 10,
                },
                {MANAGED_BUCKET_FLAG: {'access'}},
                dict,
                managed,
            )
        self.assertEqual(managed.calls, [])

    def test_a_bucket_for_delivery_that_is_off_fails(self):
        for log_type, values in (
            (ACCESS, {'access_log_s3_sampling_rate': 0}),
            (FIREWALL, {}),
            (DATABASE, {'database_log_s3_sampling_rate': 0}),
        ):
            with self.subTest(log_type=log_type.key):
                with self.assertRaises(ValidationError) as ctx:
                    resolve_bucket_kwargs(
                        values,
                        {log_type.bucket_flag: 'arn:aws:s3:::b'},
                        self._no_body,
                        FakeManaged(),
                    )
                self.assertIn(log_type.option, str(ctx.exception))
                self.assertIn(log_type.enable_hint, ctx.exception.hint)

    def test_managed_bucket_with_nothing_to_create_fails(self):
        for values, supplied in (
            ({}, {}),
            ({'access_log_s3_sampling_rate': 0}, {}),
            (
                {'access_log_s3_sampling_rate': 5},
                {'access_log_s3_bucket': 'arn:aws:s3:::a'},
            ),
        ):
            with self.subTest(values=values, supplied=supplied):
                supplied = dict(supplied, **{MANAGED_BUCKET_FLAG: True})
                with self.assertRaises(ValidationError) as ctx:
                    resolve_bucket_kwargs(
                        values,
                        supplied,
                        self._no_body,
                        FakeManaged(),
                    )
                self.assertIn('--managed-bucket', str(ctx.exception))

    def test_delivery_turned_off_sends_no_bucket(self):
        wire, shown = resolve_bucket_kwargs(
            {
                'access_log_s3_sampling_rate': 0,
                'database_log_s3_sampling_rate': 0,
            },
            {},
            self._no_body,
            FakeManaged(),
        )
        self.assertEqual((wire, shown), ({}, {}))

    def test_the_environment_is_read_only_for_a_stored_bucket(self):
        reads = []
        resolve_bucket_kwargs(
            self.ALL_ON,
            {MANAGED_BUCKET_FLAG: True},
            lambda: reads.append(1) or {},
            FakeManaged(),
        )
        self.assertEqual(reads, [])

    def test_interactive_managed_choices_name_their_log_types(self):
        managed = FakeManaged()
        body = {'Web': {'AccessLogConfig': {'S3Config': {'BucketArn': 'a'}}}}
        wire, _ = resolve_bucket_kwargs(
            {
                'access_log_s3_sampling_rate': 10,
                'firewall_log_s3_sampling_rate': 10,
            },
            {MANAGED_BUCKET_FLAG: {'firewall'}},
            lambda: body,
            managed,
        )
        self.assertEqual(managed.calls, [FIREWALL])
        self.assertEqual(wire['access_log_s3_bucket_arn'], 'a')


class TestEnsureManagedBucket(unittest.TestCase):
    NAME = 'ag3-access-logs-app-111122223333-us-east-2-an'

    def _ensure(self, s3, region='us-east-2'):
        return ensure_managed_bucket(
            s3,
            self.NAME,
            ACCOUNT,
            region,
            'aws',
            ACCESS,
        )

    def test_a_new_bucket_is_created_locked_down_and_opened_to_delivery(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('404')})
        self.assertTrue(self._ensure(s3))
        self.assertEqual(
            s3.names(),
            [
                'head_bucket',
                'create_bucket',
                'put_public_access_block',
                'put_bucket_encryption',
                'get_bucket_policy',
                'put_bucket_policy',
            ],
        )
        self.assertEqual(
            s3.kwargs_of('create_bucket'),
            [
                {
                    'Bucket': self.NAME,
                    'BucketNamespace': 'account-regional',
                    'CreateBucketConfiguration': {
                        'LocationConstraint': 'us-east-2'
                    },
                }
            ],
        )
        block = s3.kwargs_of('put_public_access_block')[0]
        self.assertEqual(block['ExpectedBucketOwner'], ACCOUNT)
        self.assertTrue(all(block['PublicAccessBlockConfiguration'].values()))
        rule = s3.kwargs_of('put_bucket_encryption')[0][
            'ServerSideEncryptionConfiguration'
        ]['Rules'][0]
        self.assertEqual(
            rule['ApplyServerSideEncryptionByDefault']['SSEAlgorithm'],
            'AES256',
        )
        put = s3.kwargs_of('put_bucket_policy')[0]
        self.assertEqual(put['ExpectedBucketOwner'], ACCOUNT)
        policy = json.loads(put['Policy'])
        self.assertEqual(
            policy['Statement'],
            [
                delivery_policy_statement(self.NAME, ACCOUNT, 'aws'),
            ],
        )

    def test_us_east_1_takes_no_location_constraint(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('404')})
        self._ensure(s3, region='us-east-1')
        self.assertEqual(
            s3.kwargs_of('create_bucket'),
            [
                {
                    'Bucket': self.NAME,
                    'BucketNamespace': 'account-regional',
                }
            ],
        )

    def test_the_delivery_statement_is_scoped_to_this_account(self):
        statement = delivery_policy_statement(self.NAME, ACCOUNT, 'aws')
        self.assertEqual(
            statement['Principal'],
            {'Service': 'delivery.logs.amazonaws.com'},
        )
        self.assertEqual(statement['Action'], 's3:PutObject')
        self.assertEqual(statement['Resource'], f'arn:aws:s3:::{self.NAME}/*')
        self.assertEqual(
            statement['Condition']['StringEquals']['aws:SourceAccount'],
            ACCOUNT,
        )
        self.assertEqual(
            statement['Condition']['ArnLike']['aws:SourceArn'],
            f'arn:aws:logs:*:{ACCOUNT}:delivery-source:*',
        )

    def test_an_owned_bucket_is_reused_and_keeps_its_settings(self):
        other = {
            'Sid': 'Theirs',
            'Effect': 'Deny',
            'Principal': '*',
            'Action': 's3:DeleteBucket',
            'Resource': 'x',
        }
        s3 = FakeS3(policy={'Version': '2012-10-17', 'Statement': [other]})
        self.assertFalse(self._ensure(s3))
        self.assertEqual(
            s3.names(),
            [
                'head_bucket',
                'get_bucket_policy',
                'put_bucket_policy',
            ],
        )
        policy = json.loads(s3.kwargs_of('put_bucket_policy')[0]['Policy'])
        self.assertEqual(policy['Statement'][0], other)
        self.assertEqual(
            policy['Statement'][1]['Sid'],
            DELIVERY_STATEMENT_SID,
        )

    def test_a_policy_that_already_allows_delivery_is_left_alone(self):
        statement = delivery_policy_statement(self.NAME, ACCOUNT, 'aws')
        s3 = FakeS3(policy={'Version': '2012-10-17', 'Statement': [statement]})
        self._ensure(s3)
        self.assertNotIn('put_bucket_policy', s3.names())

    def test_an_outdated_delivery_statement_is_replaced(self):
        stale = {'Sid': DELIVERY_STATEMENT_SID, 'Effect': 'Allow'}
        s3 = FakeS3(policy={'Statement': stale})
        self._ensure(s3)
        policy = json.loads(s3.kwargs_of('put_bucket_policy')[0]['Policy'])
        self.assertEqual(
            policy['Statement'],
            [
                delivery_policy_statement(self.NAME, ACCOUNT, 'aws'),
            ],
        )

    def test_a_bucket_of_another_account_fails_with_the_flag_to_use(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('403')})
        with self.assertRaises(AmplifyError) as ctx:
            self._ensure(s3)
        self.assertIn(self.NAME, str(ctx.exception))
        self.assertIn('--access-log-s3-bucket', ctx.exception.hint)
        self.assertEqual(s3.names(), ['head_bucket'])

    def test_a_name_taken_elsewhere_fails(self):
        s3 = FakeS3(
            errors={
                'head_bucket': _client_error('404'),
                'create_bucket': _client_error('BucketAlreadyExists'),
            }
        )
        with self.assertRaises(AmplifyError) as ctx:
            self._ensure(s3)
        self.assertIn('taken by another AWS account', str(ctx.exception))

    def test_a_concurrent_create_is_reused(self):
        s3 = FakeS3(
            errors={
                'head_bucket': _client_error('404'),
                'create_bucket': _client_error('BucketAlreadyOwnedByYou'),
            }
        )
        self.assertFalse(self._ensure(s3))
        self.assertNotIn('put_public_access_block', s3.names())
        self.assertIn('put_bucket_policy', s3.names())

    def test_a_denied_create_names_the_permissions(self):
        s3 = FakeS3(
            errors={
                'head_bucket': _client_error('404'),
                'create_bucket': _client_error('AccessDenied'),
            }
        )
        with self.assertRaises(AmplifyError) as ctx:
            self._ensure(s3)
        self.assertIn('Could not create S3 bucket', str(ctx.exception))
        self.assertIn('s3:CreateBucket', ctx.exception.hint)

    def test_a_failing_policy_write_is_reported(self):
        s3 = FakeS3(
            errors={
                'put_bucket_policy': _client_error('AccessDenied'),
            }
        )
        with self.assertRaises(AmplifyError) as ctx:
            self._ensure(s3)
        self.assertIn('set the policy of', str(ctx.exception))

    def test_an_error_that_is_not_from_aws_is_not_reworded(self):
        s3 = FakeS3(errors={'head_bucket': RuntimeError('bug')})
        with self.assertRaises(RuntimeError):
            self._ensure(s3)


class FakeApi:
    """Stands in for AmplifyApiClient: ``list_environments`` returns the
    given summaries and records each call."""

    def __init__(self, environments=()):
        self.environments = list(environments)
        self.listed = []

    def list_environments(self, app_name):
        self.listed.append(app_name)
        return self.environments


def _env(name, access=None, firewall=None, database=None):
    """An environment summary as ListEnvironments returns it, with the
    given S3 bucket ARN for each log type."""
    summary = {'EnvironmentName': name}
    if access:
        summary['Web'] = {
            'AccessLogConfig': {
                'S3Config': {
                    'Status': 'ENABLED',
                    'BucketArn': access,
                }
            }
        }
    if firewall:
        summary['WafLogConfigs'] = [
            {
                'S3Config': {
                    'Status': 'ENABLED',
                    'BucketArn': firewall,
                }
            }
        ]
    if database:
        summary['Backend'] = {
            'DatabaseLogConfig': {
                'S3Config': {
                    'Status': 'ENABLED',
                    'BucketArn': database,
                }
            }
        }
    return summary


SHARED_FIREWALL = (
    'arn:aws:s3:::ag3-firewall-logs-my-app-111122223333-us-east-2-an'
)


class TestManagedLogBuckets(unittest.TestCase):
    def _make(self, s3, region='us-east-2', environments=(), session=None):
        accounts = []
        clients = []

        def account_resolver(session, parsed_globals):
            accounts.append(1)
            return ACCOUNT

        def client_factory(session, service, parsed_globals, region_name):
            clients.append((service, region_name))
            return s3

        api = FakeApi(environments)
        managed = ManagedLogBuckets(
            session or object(),
            Namespace(region=region),
            'my-app',
            api,
            account_resolver=account_resolver,
            client_factory=client_factory,
        )
        managed.api = api
        return managed, accounts, clients

    def test_creates_in_the_command_region_and_returns_the_arn(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('404')})
        managed, _, clients = self._make(s3)
        arn, created = managed(FIREWALL)
        self.assertEqual(arn, SHARED_FIREWALL)
        self.assertTrue(created)
        self.assertFalse(managed.shared(FIREWALL))
        self.assertEqual(clients, [('s3', 'us-east-2')])
        create = s3.kwargs_of('create_bucket')[0]
        self.assertEqual(create['Bucket'], SHARED_FIREWALL.split(':::')[1])
        self.assertEqual(create['BucketNamespace'], 'account-regional')

    def test_the_name_a_prompt_shows_is_the_one_created(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('404')})
        managed, _, _ = self._make(s3)
        shown = managed.name(ACCESS)
        arn, _ = managed(ACCESS)
        self.assertEqual(arn, f'arn:aws:s3:::{shown}')
        self.assertEqual(managed.name(ACCESS), shown)

    def test_each_log_type_has_its_own_name(self):
        managed, _, _ = self._make(FakeS3())
        self.assertEqual(
            managed.name(ACCESS),
            'ag3-access-logs-my-app-111122223333-us-east-2-an',
        )
        self.assertEqual(
            managed.name(DATABASE),
            'ag3-database-logs-my-app-111122223333-us-east-2-an',
        )

    def test_the_bucket_of_another_environment_is_reused(self):
        s3 = FakeS3()
        managed, _, _ = self._make(
            s3,
            environments=[
                _env('preview'),
                _env('production', firewall=SHARED_FIREWALL),
            ],
        )
        arn, created = managed(FIREWALL)
        self.assertEqual(arn, SHARED_FIREWALL)
        self.assertFalse(created)
        self.assertTrue(managed.shared(FIREWALL))
        self.assertEqual(managed.api.listed, ['my-app'])
        # Checked as this account's and opened to delivery, never created.
        self.assertEqual(
            s3.names(),
            [
                'head_bucket',
                'get_bucket_policy',
                'put_bucket_policy',
            ],
        )
        self.assertEqual(
            s3.kwargs_of('head_bucket')[0],
            {
                'Bucket': SHARED_FIREWALL.split(':::')[1],
                'ExpectedBucketOwner': ACCOUNT,
            },
        )

    def test_each_log_type_reads_its_own_destination(self):
        access = (
            'arn:aws:s3:::ag3-access-logs-my-app-111122223333-us-east-2-an'
        )
        managed, _, _ = self._make(
            FakeS3(),
            environments=[
                # The firewall logs go to the access logs' bucket, which is
                # not their managed bucket.
                _env('production', access=access, firewall=access),
            ],
        )
        self.assertTrue(managed.shared(ACCESS))
        self.assertFalse(managed.shared(FIREWALL))
        self.assertFalse(managed.shared(DATABASE))
        # One ListEnvironments call serves every log type.
        self.assertEqual(managed.api.listed, ['my-app'])

    def test_this_environments_own_bucket_counts_as_shared(self):
        managed, _, _ = self._make(
            FakeS3(),
            environments=[
                _env('staging', firewall=SHARED_FIREWALL),
            ],
        )
        self.assertTrue(managed.shared(FIREWALL))

    def test_a_bucket_that_is_not_the_managed_one_is_not_shared(self):
        for arn in (
            # A bucket the customer named.
            'arn:aws:s3:::my-firewall-logs',
            # Another log type's, app's, account's, Region's or
            # partition's.
            SHARED_FIREWALL.replace('-firewall-', '-access-'),
            SHARED_FIREWALL.replace('-my-app-', '-other-app-'),
            SHARED_FIREWALL.replace('111122223333', '444455556666'),
            SHARED_FIREWALL.replace('us-east-2', 'us-west-2'),
            SHARED_FIREWALL.replace('arn:aws:', 'arn:aws-cn:'),
            # Not in the account regional namespace.
            SHARED_FIREWALL[: -len('-an')],
            # Names in the global namespace.
            'arn:aws:s3:::ag3-firewall-logs-111122223333-us-east-2-my-app-'
            '0f0f0f0f',
            'arn:aws:s3:::amplifygen3-firewall-logs-111122223333-us-east-2-'
            'my-app',
        ):
            with self.subTest(arn=arn):
                managed, _, _ = self._make(
                    FakeS3(),
                    environments=[
                        _env('production', firewall=arn),
                    ],
                )
                self.assertFalse(managed.shared(FIREWALL))
                self.assertEqual(
                    f'arn:aws:s3:::{managed.name(FIREWALL)}',
                    SHARED_FIREWALL,
                )

    def test_a_reused_bucket_that_was_deleted_is_created_again(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('404')})
        managed, _, _ = self._make(
            s3,
            environments=[
                _env('production', firewall=SHARED_FIREWALL),
            ],
        )
        arn, created = managed(FIREWALL)
        self.assertEqual(arn, SHARED_FIREWALL)
        self.assertTrue(created)
        self.assertEqual(
            s3.kwargs_of('create_bucket')[0]['Bucket'],
            SHARED_FIREWALL.split(':::')[1],
        )

    def test_a_reused_bucket_now_owned_elsewhere_fails(self):
        s3 = FakeS3(errors={'head_bucket': _client_error('403')})
        managed, _, _ = self._make(
            s3,
            environments=[
                _env('production', firewall=SHARED_FIREWALL),
            ],
        )
        with self.assertRaises(AmplifyError):
            managed(FIREWALL)
        self.assertNotIn('create_bucket', s3.names())

    def test_a_failing_environment_list_fails_before_any_bucket(self):
        class FailingApi:
            def list_environments(self, app_name):
                raise AmplifyError('Failed to list environments: denied')

        s3 = FakeS3()
        managed = ManagedLogBuckets(
            object(),
            Namespace(region='us-east-2'),
            'my-app',
            FailingApi(),
            account_resolver=lambda session, parsed_globals: ACCOUNT,
            client_factory=lambda *args, **kwargs: s3,
        )
        with self.assertRaises(AmplifyError):
            managed(ACCESS)
        self.assertEqual(s3.calls, [])

    def test_account_client_and_environments_are_looked_up_once(self):
        managed, accounts, clients = self._make(FakeS3())
        managed(ACCESS)
        managed(DATABASE)
        managed.name(FIREWALL)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(len(clients), 1)
        self.assertEqual(managed.api.listed, ['my-app'])

    def test_no_region_flag_uses_the_configured_region(self):
        session = MagicMock()
        session.get_config_variable.return_value = 'eu-west-1'
        managed, _, _ = self._make(FakeS3(), region=None, session=session)
        self.assertEqual(managed.region, 'eu-west-1')
        self.assertEqual(managed.partition, 'aws')


class TestPromptForBuckets(unittest.TestCase):
    def _run(self, supplied, body, picks, typed='typed-bucket'):
        prompts = []

        def select_fn(prompt, choices):
            prompts.append((prompt, choices))
            wanted = picks[len(prompts) - 1]
            return {next(c for c in choices if c.startswith(wanted))}

        prompt_for_buckets(
            supplied,
            body,
            FakeManaged(),
            select_fn,
            lambda _: typed,
        )
        return prompts

    def test_keep_is_offered_first_and_leaves_the_stored_bucket(self):
        body = {'WafLogConfigs': [{'S3Config': {'BucketArn': 'arn:stored'}}]}
        supplied = {'firewall_log_s3_sampling_rate': 10}
        prompts = self._run(supplied, body, ['Keep'])
        self.assertEqual(len(prompts), 1)
        self.assertIn('firewall', prompts[0][0])
        self.assertTrue(prompts[0][1][0].startswith('Keep'))
        self.assertIn('arn:stored', prompts[0][1][0])
        self.assertEqual(supplied, {'firewall_log_s3_sampling_rate': 10})

    def test_managed_and_named_choices_land_like_the_flags(self):
        supplied = {
            'access_log_s3_sampling_rate': 10,
            'database_log_s3_sampling_rate': 30,
        }
        prompts = self._run(supplied, {}, ['Create', 'Use another'])
        self.assertEqual(len(prompts), 2)
        # Without a stored bucket there is nothing to keep.
        self.assertFalse(any(c.startswith('Keep') for c in prompts[0][1]))
        self.assertIn(
            f'ag3-access-logs-app-{ACCOUNT}-us-east-1-an',
            prompts[0][1][0],
        )
        self.assertEqual(supplied[MANAGED_BUCKET_FLAG], {'access'})
        self.assertEqual(
            supplied['database_log_s3_bucket'],
            'arn:aws:s3:::typed-bucket',
        )

    def test_the_bucket_another_environment_uses_is_offered_for_use(self):
        prompts = []

        def select_fn(prompt, choices):
            prompts.append(choices)
            return {choices[0]}

        supplied = {'access_log_s3_sampling_rate': 10}
        prompt_for_buckets(
            supplied,
            {},
            FakeManaged(shared=True),
            select_fn,
            lambda _: '',
        )
        self.assertEqual(
            prompts[0][0],
            (
                "Use the app's managed bucket "
                f'(ag3-access-logs-app-{ACCOUNT}-us-east-1-an)'
            ),
        )
        self.assertEqual(supplied[MANAGED_BUCKET_FLAG], {'access'})

    def test_no_managed_row_when_it_is_the_bucket_already_kept(self):
        managed = FakeManaged(shared=True)
        stored = f'arn:aws:s3:::{managed.name(ACCESS)}'
        prompts = []

        def select_fn(prompt, choices):
            prompts.append(choices)
            return {choices[0]}

        supplied = {'access_log_s3_sampling_rate': 10}
        prompt_for_buckets(
            supplied,
            {'Web': {'AccessLogConfig': {'S3Config': {'BucketArn': stored}}}},
            managed,
            select_fn,
            lambda _: '',
        )
        self.assertEqual(
            prompts[0],
            [
                f'Keep the current bucket ({stored})',
                'Use another bucket (enter a name or ARN)',
            ],
        )
        self.assertNotIn(MANAGED_BUCKET_FLAG, supplied)

    def test_a_typed_bucket_is_validated(self):
        with self.assertRaises(ValidationError):
            self._run(
                {'access_log_s3_sampling_rate': 10},
                {},
                ['Use another'],
                typed='Not_A_Bucket',
            )

    def test_log_types_not_delivered_to_s3_are_not_asked(self):
        prompts = self._run(
            {
                'access_log_s3_sampling_rate': 0,
                'firewall_log_cwl_sampling_rate': 50,
                'database_log_s3_sampling_rate': 0,
            },
            {},
            [],
        )
        self.assertEqual(prompts, [])

    def test_unnamed_managed_choice_when_the_account_is_unknown(self):
        class NoAccount(FakeManaged):
            def name(self, log_type):
                raise AmplifyError('no account')

        supplied = {'access_log_s3_sampling_rate': 10}
        prompt_for_buckets(
            supplied,
            {},
            NoAccount(),
            lambda prompt, choices: {choices[0]},
            lambda _: '',
        )
        self.assertEqual(supplied[MANAGED_BUCKET_FLAG], {'access'})


class TestArgs(unittest.TestCase):
    def test_flags_and_managed_bucket(self):
        arg_table = build_s3_bucket_args()
        self.assertEqual(
            list(arg_table),
            [
                'access-log-s3-bucket',
                'firewall-log-s3-bucket',
                'database-log-s3-bucket',
                'managed-bucket',
            ],
        )
        self.assertEqual(arg_table['managed-bucket']._action, 'store_true')

    def test_collect_takes_only_what_was_given(self):
        supplied = {}
        collect_s3_bucket_flags(
            Namespace(
                access_log_s3_bucket=None,
                firewall_log_s3_bucket='b',
                database_log_s3_bucket=None,
                managed_bucket=False,
            ),
            supplied,
        )
        self.assertEqual(supplied, {'firewall_log_s3_bucket': 'b'})
        collect_s3_bucket_flags(Namespace(managed_bucket=True), supplied)
        self.assertIs(supplied[MANAGED_BUCKET_FLAG], True)


if __name__ == '__main__':
    unittest.main()
