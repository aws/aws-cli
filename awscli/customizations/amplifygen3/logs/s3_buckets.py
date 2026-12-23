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
"""The S3 bucket each log type is delivered to, shared by
``logs-config edit`` and ``env edit`` so the access, firewall and
database logs choose a bucket the same way in both commands.

Every S3 delivery config on the wire carries a ``BucketArn``. The service
needs one to deliver: the firewall logs' validator rejects an
enabled S3 destination without it on every request, the database logs'
falls back to the stored one, and the access logs' accepts none but then
sets up no delivery. So whenever a command leaves a log type's S3
delivery on, the CLI sends a bucket for it, picked in this order:

  1. the log type's bucket flag (``--access-log-s3-bucket``,
     ``--firewall-log-s3-bucket``, ``--database-log-s3-bucket``), a
     bucket name or ARN;
  2. ``--managed-bucket``, which gives every log type the command delivers
     to S3 without a bucket flag the app's managed bucket for that log
     type: the one an environment of the app already delivers to, else a
     new one in the account regional namespace, named
     ``ag3-<type>-logs-<app>-<account>-<region>-an`` (see
     :func:`managed_bucket_name` and :class:`ManagedLogBuckets`);
  3. the bucket the environment already has stored for that log type.

With none of the three the command fails before anything is written,
naming both flags. A bucket flag, or ``--managed-bucket``, for a log type
whose S3 delivery the command does not leave on fails too: a bucket is
used only while delivery is on.

The interactive edit flows ask the same question with a menu
(:func:`prompt_for_buckets`) and hand their answers to the same resolver
(:func:`resolve_bucket_kwargs`).
"""

import json
import re
from collections import OrderedDict
from dataclasses import dataclass

from awscli.arguments import CustomArgument
from awscli.customizations.amplifygen3.api import resolve_account_id
from awscli.customizations.amplifygen3.clients import create_aux_client
from awscli.customizations.amplifygen3.exceptions import (
    AmplifyError,
    ValidationError,
)
from awscli.customizations.amplifygen3.iam import _error_code, _error_message
from awscli.customizations.amplifygen3.integration.utils import (
    resolve_resource_region,
)
from awscli.customizations.amplifygen3.logs.logs import (
    _ACCESS_S3_PATHS,
    _dig,
    _dig_any,
    database_log_destination,
)
from awscli.customizations.amplifygen3.telemetry.partition import (
    region_partition,
)

#: ``parsed_args`` attribute of ``--managed-bucket``. In ``supplied`` it
#: holds ``True`` (the flag: every log type delivered to S3 without a
#: bucket flag) or, from the interactive flows, the set of log type keys
#: the user chose a managed bucket for.
MANAGED_BUCKET_FLAG = 'managed_bucket'

#: Partition used when the region belongs to none botocore knows.
_DEFAULT_PARTITION = 'aws'


@dataclass(frozen=True)
class LogType:
    """One log type that can be delivered to S3."""

    #: The ``<type>`` word in the managed bucket's name.
    key: str
    #: How messages and prompts name the logs.
    label: str
    #: ``parsed_args`` attribute of the bucket flag.
    bucket_flag: str
    #: ``api.update_environment`` keyword the bucket ARN is sent as.
    wire_kwarg: str
    #: The flag that turns this log type's S3 delivery on, for messages.
    enable_hint: str

    @property
    def option(self):
        """The bucket flag as typed on the command line."""
        return '--' + self.bucket_flag.replace('_', '-')


ACCESS = LogType(
    key='access',
    label='access logs',
    bucket_flag='access_log_s3_bucket',
    wire_kwarg='access_log_s3_bucket_arn',
    enable_hint='--access-log-s3-sampling-rate with a rate above 0',
)
FIREWALL = LogType(
    key='firewall',
    label='firewall (AWS WAF) logs',
    bucket_flag='firewall_log_s3_bucket',
    wire_kwarg='firewall_log_s3_bucket_arn',
    enable_hint='--firewall-log-s3-sampling-rate with a rate above 0',
)
DATABASE = LogType(
    key='database',
    label='database (Postgres) logs',
    bucket_flag='database_log_s3_bucket',
    wire_kwarg='database_log_s3_bucket_arn',
    enable_hint='--database-log-s3-sampling-rate with a rate above 0',
)

#: Every log type with an S3 destination, in the order flags, prompts and
#: summary rows list them.
LOG_TYPES = (ACCESS, FIREWALL, DATABASE)

#: The bucket flags' ``parsed_args`` attributes.
BUCKET_FLAGS = tuple(log_type.bucket_flag for log_type in LOG_TYPES)

#: Every key this module reads out of ``supplied``; the commands keep
#: them out of the ``update_environment`` kwargs.
S3_BUCKET_KEYS = BUCKET_FLAGS + (MANAGED_BUCKET_FLAG,)

#: Bucket flag -> its command-line spelling, for the settings summary.
DISPLAY_KEYS = OrderedDict(
    (log_type.bucket_flag, log_type.option[2:]) for log_type in LOG_TYPES
)


def _rate_above_zero(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


#: Log type -> the ``supplied`` key of its S3 sampling rate.
_S3_RATE_FLAGS = {
    'access': 'access_log_s3_sampling_rate',
    'firewall': 'firewall_log_s3_sampling_rate',
    'database': 'database_log_s3_sampling_rate',
}


def s3_delivery_on(log_type, values):
    """Whether ``values`` turn ``log_type``'s S3 delivery on.

    ``values`` holds the edit's flag values, sampling rates as ints. A
    rate above 0 turns S3 delivery on and 0 turns it off, the same for
    every log type.
    """
    return _rate_above_zero(values.get(_S3_RATE_FLAGS[log_type.key]))


def stored_bucket_arn(log_type, body):
    """The ``BucketArn`` the environment has stored for ``log_type``, or
    ``None``. Read whatever the destination's status, so delivery turned
    back on goes to the bucket it used before.
    """
    if log_type is ACCESS:
        destination = _dig_any(body, *_ACCESS_S3_PATHS)
    elif log_type is FIREWALL:
        destination = _dig(body, 'WafLogConfigs', 0, 'S3Config')
    else:
        destination = database_log_destination(body, 'S3Config')
    return destination.get('BucketArn') or None


def build_s3_bucket_args():
    """The bucket flags and ``--managed-bucket``, for both commands' arg
    tables.
    """
    arg_table = OrderedDict()
    for log_type in LOG_TYPES:
        name = log_type.option[2:]
        arg_table[name] = CustomArgument(
            name=name,
            help_text=(
                f'Amazon S3 bucket the {log_type.label} are delivered to, '
                'as a bucket name or an ARN (arn:aws:s3:::my-bucket). Pass '
                f'it together with {log_type.enable_hint}, or with another '
                'change that keeps S3 delivery of these logs on. If '
                'omitted, the bucket the environment already uses is kept; '
                'an environment with none needs this flag or '
                '--managed-bucket. The bucket policy must let CloudWatch '
                'Logs (delivery.logs.amazonaws.com) write to the bucket.'
            ),
            default=None,
            required=False,
        )
    arg_table['managed-bucket'] = CustomArgument(
        name='managed-bucket',
        help_text=(
            'Deliver each log type this command sends to Amazon S3 without '
            "a bucket flag to the app's managed bucket for that log type. "
            'There is one per log type, shared by the '
            "app's environments: when another environment of the app "
            'already delivers these logs to its managed bucket, that '
            'bucket is reused. Otherwise the command creates one in your '
            'account regional namespace, where only your account can '
            'create buckets, named '
            'ag3-&lt;type&gt;-logs-&lt;app&gt;-&lt;account&gt;-'
            '&lt;region&gt;-an (for example '
            'ag3-firewall-logs-my-app-111122223333-us-east-1-an). When the '
            'app name does not fit the 63 characters of a bucket name, it '
            'is shortened and followed by an 8-character hash of the full '
            'app name. A new bucket blocks public access, uses '
            'SSE-S3 encryption, and lets only CloudWatch Logs deliveries '
            'from your account write to it.'
        ),
        action='store_true',
        default=False,
        required=False,
    )
    return arg_table


def collect_s3_bucket_flags(parsed_args, supplied):
    """Copy the bucket flags and ``--managed-bucket`` that were given from
    ``parsed_args`` into ``supplied``.
    """
    for flag in BUCKET_FLAGS:
        value = getattr(parsed_args, flag, None)
        if value is not None:
            supplied[flag] = value
    if getattr(parsed_args, MANAGED_BUCKET_FLAG, False) is True:
        supplied[MANAGED_BUCKET_FLAG] = True


def bucket_partition(region):
    """The ARN partition of a bucket in ``region``."""
    return region_partition(region) or _DEFAULT_PARTITION


def command_partition(parsed_globals, session):
    """The ARN partition of the buckets a command run delivers to: that of
    the Region its resources are in.
    """
    return bucket_partition(resolve_resource_region(parsed_globals, session))


# A bucket name: 3 to 63 characters of lowercase letters, digits, dots and
# hyphens, starting and ending with a letter or digit.
_BUCKET_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$')
_IP_ADDRESS_RE = re.compile(r'^\d+\.\d+\.\d+\.\d+$')
# The bucket ARNs the delivery configs accept (the service model's
# pattern), with nothing after the bucket name.
_BUCKET_ARN_RE = re.compile(
    r'^arn:(?P<partition>aws|aws-cn|aws-us-gov):s3:::(?P<name>[^/:]+)$'
)


def _valid_bucket_name(name):
    return (
        bool(_BUCKET_NAME_RE.match(name))
        and '..' not in name
        and not _IP_ADDRESS_RE.match(name)
    )


def bucket_arn(value, option, partition):
    """Return the bucket ARN for a bucket flag's value, a bucket name or a
    bucket ARN, or raise :class:`ValidationError` naming ``option``.
    """
    value = (value or '').strip()
    if value.startswith('arn:'):
        match = _BUCKET_ARN_RE.match(value)
        if not match:
            raise ValidationError(
                f"{option}: '{value}' is not an S3 bucket ARN. Pass a bucket "
                'name, or an ARN like arn:aws:s3:::my-bucket.'
            )
        name, partition = match['name'], match['partition']
    else:
        name = value
    if not _valid_bucket_name(name):
        raise ValidationError(
            f"{option}: '{name}' is not a valid S3 bucket name. Bucket "
            'names are 3 to 63 lowercase letters, digits, dots and hyphens, '
            'and start and end with a letter or digit.'
        )
    return f'arn:{partition}:s3:::{name}'


def normalize_s3_bucket_flags(supplied, partition):
    """Replace each bucket flag value in ``supplied`` with its bucket ARN."""
    for log_type in LOG_TYPES:
        if log_type.bucket_flag in supplied:
            supplied[log_type.bucket_flag] = bucket_arn(
                supplied[log_type.bucket_flag],
                log_type.option,
                partition,
            )


# ---------------------------------------------------------------------------
# Managed bucket names
# ---------------------------------------------------------------------------

_BUCKET_NAME_MAX_LEN = 63
#: First word of a managed bucket's name: amplifygen3, shortened so the
#: app name keeps room.
MANAGED_BUCKET_PREFIX = 'ag3'
#: CreateBucket's ``BucketNamespace`` for a managed bucket: the account
#: regional namespace, in which only this account can create buckets.
MANAGED_BUCKET_NAMESPACE = 'account-regional'
#: Length of the hash a shortened app name is followed by, in base 36
#: digits.
_HASH_LEN = 8
_FNV_OFFSET_BASIS = 2166136261
_FNV_PRIME = 16777619
_BASE36_DIGITS = '0123456789abcdefghijklmnopqrstuvwxyz'


def _fnv1a_32(text):
    """The 32-bit FNV-1a hash of ``text``, taken over its UTF-16 code
    units (JavaScript's ``charCodeAt``) rather than its bytes.
    """
    value = _FNV_OFFSET_BASIS
    data = text.encode('utf-16-le')
    for i in range(0, len(data), 2):
        value ^= data[i] | data[i + 1] << 8
        value = (value * _FNV_PRIME) & 0xFFFFFFFF
    return value


def _base36(value):
    digits = ''
    while True:
        value, digit = divmod(value, 36)
        digits = _BASE36_DIGITS[digit] + digits
        if not value:
            return digits


def app_name_hash(app_name):
    """The hash that follows a shortened app name in a managed bucket's
    name: the FNV-1a 32-bit hash of the full app name in base 36,
    left-padded with ``0`` to 8 characters.
    """
    return _base36(_fnv1a_32(app_name)).rjust(_HASH_LEN, '0')


def account_regional_suffix(account_id, region):
    """The suffix S3 requires of a bucket name in the account regional
    namespace: ``-<account>-<region>-an``.
    """
    return f'-{account_id}-{region}-an'


def managed_bucket_name(log_type, account_id, region, app_name):
    """The managed bucket's name for ``log_type``:
    ``ag3-<type>-logs-<app>-<account>-<region>-an``.

    The name is in the account regional namespace of ``account_id`` and
    ``region``, so no other account can create the bucket first, or claim
    it after it is deleted.

    The app part is the app name with each ``_``, which app names allow
    and bucket names do not, turned into ``-``. One that fits S3's 63
    characters is used as is. A longer one keeps its first characters,
    without a trailing hyphen, followed by ``-`` and :func:`app_name_hash`
    of the full app name as given:
    ``ag3-<type>-logs-<app>-<hash>-<account>-<region>-an``. App names are
    unique within an account and Region, so two apps get the same bucket
    name only when both are cut, start the same, and have the same 32-bit
    hash, or when they differ only in ``_`` against ``-``; even then both
    apps are in the same account.
    """
    prefix = f'{MANAGED_BUCKET_PREFIX}-{log_type.key}-logs'
    suffix = account_regional_suffix(account_id, region)
    app = app_name.replace('_', '-')
    # The longest app part: the room left by the prefix, the hyphen after
    # it, and the suffix.
    budget = _BUCKET_NAME_MAX_LEN - len(prefix) - 1 - len(suffix)
    if len(app) <= budget:
        app_part = app
    else:
        head = app[: budget - 1 - _HASH_LEN].rstrip('-')
        app_part = f'{head}-{app_name_hash(app_name)}'
    return f'{prefix}-{app_part}{suffix}'


# ---------------------------------------------------------------------------
# Managed bucket creation
# ---------------------------------------------------------------------------

#: Sid of the statement the managed bucket's policy gets. Its own Sid, so
#: merging it into an existing policy never replaces a statement CloudWatch
#: Logs or the customer wrote.
DELIVERY_STATEMENT_SID = 'AmplifyGen3LogDeliveryWrite'


def delivery_policy_statement(bucket_name, account_id, partition):
    """The bucket policy statement that lets CloudWatch Logs deliver this
    account's logs into the bucket.

    It is the statement CloudWatch Logs itself writes for S3 delivery,
    with two differences. The resource is the whole bucket rather than
    ``AWSLogs/<account>/``, because the object key depends on the delivery
    and the log type. The source ARN names every Region, because the
    service's delivery sources are not always in the app's Region
    (its non-production stages deliver from a fixed one).
    """
    return {
        'Sid': DELIVERY_STATEMENT_SID,
        'Effect': 'Allow',
        'Principal': {'Service': 'delivery.logs.amazonaws.com'},
        'Action': 's3:PutObject',
        'Resource': f'arn:{partition}:s3:::{bucket_name}/*',
        'Condition': {
            'StringEquals': {
                's3:x-amz-acl': 'bucket-owner-full-control',
                'aws:SourceAccount': account_id,
            },
            'ArnLike': {
                'aws:SourceArn': (
                    f'arn:{partition}:logs:*:{account_id}:delivery-source:*'
                ),
            },
        },
    }


def _wrap_s3_error(e, action, bucket_name, hint=None):
    """Raise ``e`` as an :class:`AmplifyError`, or re-raise it unchanged
    when it is not an AWS service error.
    """
    if not _error_code(e):
        raise e
    raise AmplifyError(
        f'Could not {action} S3 bucket {bucket_name}: {_error_message(e)}',
        hint=hint,
    ) from e


def _bucket_owned_here(s3, bucket_name, account_id, log_type):
    """Whether this account already owns ``bucket_name``: ``True`` if it
    does, ``False`` if no bucket has the name. Raises when another account
    owns it, or it cannot be checked.
    """
    try:
        s3.head_bucket(Bucket=bucket_name, ExpectedBucketOwner=account_id)
        return True
    except Exception as e:
        code = _error_code(e)
        if code in ('404', 'NoSuchBucket', 'NotFound'):
            return False
        if code in ('403', 'AccessDenied', 'Forbidden'):
            raise AmplifyError(
                f'S3 bucket {bucket_name} belongs to another AWS account, or '
                'you are not allowed to read it.',
                hint=(
                    f'Pass {log_type.option} with a bucket you own, or allow '
                    f's3:ListBucket on {bucket_name}.'
                ),
            ) from e
        _wrap_s3_error(e, 'check', bucket_name)


def _create_bucket(s3, bucket_name, account_id, region, log_type):
    """Create ``bucket_name`` in the account regional namespace, with
    public access blocked and SSE-S3 encryption. Returns ``False`` when a
    concurrent run created it first.
    """
    kwargs = {
        'Bucket': bucket_name,
        'BucketNamespace': MANAGED_BUCKET_NAMESPACE,
    }
    # us-east-1 is S3's default location and refuses to be named as one.
    if region != 'us-east-1':
        kwargs['CreateBucketConfiguration'] = {'LocationConstraint': region}
    try:
        s3.create_bucket(**kwargs)
    except Exception as e:
        code = _error_code(e)
        if code == 'BucketAlreadyOwnedByYou':
            return False
        if code == 'BucketAlreadyExists':
            raise AmplifyError(
                f'S3 bucket name {bucket_name} is taken by another AWS '
                'account.',
                hint=f'Pass {log_type.option} with a bucket you own.',
            ) from e
        _wrap_s3_error(
            e,
            'create',
            bucket_name,
            hint=(
                'Creating it needs s3:CreateBucket, '
                's3:PutBucketPublicAccessBlock, '
                's3:PutEncryptionConfiguration, s3:GetBucketPolicy and '
                f's3:PutBucketPolicy. Or pass {log_type.option} with a '
                'bucket you own.'
            ),
        )
    try:
        s3.put_public_access_block(
            Bucket=bucket_name,
            ExpectedBucketOwner=account_id,
            PublicAccessBlockConfiguration={
                'BlockPublicAcls': True,
                'IgnorePublicAcls': True,
                'BlockPublicPolicy': True,
                'RestrictPublicBuckets': True,
            },
        )
        s3.put_bucket_encryption(
            Bucket=bucket_name,
            ExpectedBucketOwner=account_id,
            ServerSideEncryptionConfiguration={
                'Rules': [
                    {
                        'ApplyServerSideEncryptionByDefault': {
                            'SSEAlgorithm': 'AES256',
                        },
                    }
                ],
            },
        )
    except Exception as e:
        _wrap_s3_error(e, 'configure', bucket_name)
    return True


def _ensure_delivery_policy(s3, bucket_name, account_id, partition):
    """Make the bucket policy carry :func:`delivery_policy_statement`,
    keeping every other statement it has.
    """
    statement = delivery_policy_statement(bucket_name, account_id, partition)
    try:
        response = s3.get_bucket_policy(
            Bucket=bucket_name,
            ExpectedBucketOwner=account_id,
        )
        policy = json.loads(response.get('Policy') or '{}')
    except Exception as e:
        if _error_code(e) != 'NoSuchBucketPolicy':
            _wrap_s3_error(e, 'read the policy of', bucket_name)
        policy = {}
    statements = policy.get('Statement') or []
    if isinstance(statements, dict):
        statements = [statements]
    if statement in statements:
        return
    policy.setdefault('Version', '2012-10-17')
    policy['Statement'] = [
        existing
        for existing in statements
        if not (
            isinstance(existing, dict)
            and existing.get('Sid') == DELIVERY_STATEMENT_SID
        )
    ] + [statement]
    try:
        s3.put_bucket_policy(
            Bucket=bucket_name,
            ExpectedBucketOwner=account_id,
            Policy=json.dumps(policy),
        )
    except Exception as e:
        _wrap_s3_error(e, 'set the policy of', bucket_name)


def ensure_managed_bucket(
    s3, bucket_name, account_id, region, partition, log_type
):
    """Create the managed bucket, or reuse it when this account already
    owns it, and make sure CloudWatch Logs may deliver into it. Returns
    ``True`` when the bucket was created.

    A reused bucket keeps its own public access and encryption settings;
    only its policy is touched, and only to add the delivery statement.
    """
    created = False
    if not _bucket_owned_here(s3, bucket_name, account_id, log_type):
        created = _create_bucket(s3, bucket_name, account_id, region, log_type)
    _ensure_delivery_policy(s3, bucket_name, account_id, partition)
    return created


class ManagedLogBuckets:
    """The managed buckets of one app, for one command run.

    Each log type has one managed bucket per app, shared by the app's
    environments, named by :func:`managed_bucket_name` from the account,
    the Region and the app. Whether an environment of the app already
    delivers to it is read from the app's environments with
    ListEnvironments, whose summaries carry the same log configs as
    GetEnvironment (what ``logs-config get`` shows).

    Calling it with a :class:`LogType` creates or reuses that log type's
    bucket and returns ``(bucket_arn, created)``. A bucket the
    environments deliver to that no longer exists is created again under
    the same name. The account, the environments and each log type's name
    are looked up once, and the S3 client is built once, the first time
    each is needed. ``account_resolver`` and ``client_factory`` stand in
    for STS and S3 in tests.
    """

    def __init__(
        self,
        session,
        parsed_globals,
        app_name,
        api,
        *,
        account_resolver=resolve_account_id,
        client_factory=create_aux_client,
    ):
        self._session = session
        self._parsed_globals = parsed_globals
        self._app_name = app_name
        self._api = api
        self._account_resolver = account_resolver
        self._client_factory = client_factory
        self.region = resolve_resource_region(parsed_globals, session)
        self.partition = bucket_partition(self.region)
        self._account_id = None
        self._environments = None
        self._names = {}
        self._s3 = None

    def _account(self):
        if self._account_id is None:
            self._account_id = self._account_resolver(
                self._session,
                self._parsed_globals,
            )
        return self._account_id

    def _app_environments(self):
        """The app's environment summaries."""
        if self._environments is None:
            self._environments = [
                env
                for env in (self._api.list_environments(self._app_name) or [])
                if isinstance(env, dict)
            ]
        return self._environments

    def _pick(self, log_type):
        """``(name, shared)`` of ``log_type``'s managed bucket."""
        if log_type not in self._names:
            name = managed_bucket_name(
                log_type,
                self._account(),
                self.region,
                self._app_name,
            )
            arn = f'arn:{self.partition}:s3:::{name}'
            shared = any(
                stored_bucket_arn(log_type, env) == arn
                for env in self._app_environments()
            )
            self._names[log_type] = (name, shared)
        return self._names[log_type]

    def name(self, log_type):
        """The managed bucket's name for ``log_type``."""
        return self._pick(log_type)[0]

    def shared(self, log_type):
        """Whether an environment of the app already delivers
        ``log_type`` to its managed bucket.
        """
        return self._pick(log_type)[1]

    def __call__(self, log_type):
        if self._s3 is None:
            self._s3 = self._client_factory(
                self._session,
                's3',
                self._parsed_globals,
                region_name=self.region,
            )
        name = self.name(log_type)
        created = ensure_managed_bucket(
            self._s3,
            name,
            self._account(),
            self.region,
            self.partition,
            log_type,
        )
        return f'arn:{self.partition}:s3:::{name}', created


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _join(words):
    if len(words) <= 1:
        return ''.join(words)
    return f"{', '.join(words[:-1])} and {words[-1]}"


def resolve_bucket_kwargs(values, supplied, body_getter, ensure_managed):
    """Pick the bucket of every log type ``values`` deliver to S3.

    ``values`` are the edit's final ``update_environment`` values: every
    rate the call sends, carried-forward ones included. ``supplied``
    holds the bucket flags as ARNs (see :func:`normalize_s3_bucket_flags`) and
    :data:`MANAGED_BUCKET_FLAG`. ``body_getter`` returns the
    GetEnvironment body; it is called only when a stored bucket is
    needed. ``ensure_managed`` is a :class:`ManagedLogBuckets`, called
    only after every check has passed, so a failing edit creates no
    bucket.

    Returns ``(wire, shown)``: the ``*_s3_bucket_arn`` kwargs for
    ``update_environment``, and, for the summary, each bucket the user
    named or had created (a kept bucket is not a change), keyed by bucket
    flag.
    """
    on = [lt for lt in LOG_TYPES if s3_delivery_on(lt, values)]
    named = {
        lt: supplied[lt.bucket_flag]
        for lt in LOG_TYPES
        if supplied.get(lt.bucket_flag)
    }
    for log_type in named:
        if log_type not in on:
            raise ValidationError(
                f'{log_type.option} was given, but this command does not '
                f'deliver the {log_type.label} to Amazon S3.',
                hint=f'Pass it together with {log_type.enable_hint}.',
            )

    managed = supplied.get(MANAGED_BUCKET_FLAG)
    if managed is True:
        managed_types = [lt for lt in on if lt not in named]
        if not managed_types:
            raise ValidationError(
                '--managed-bucket has no log type to create a bucket for. '
                'It applies to each log type this command delivers to '
                'Amazon S3 (--access-log-s3-sampling-rate, '
                '--firewall-log-s3-sampling-rate or '
                '--database-log-s3-sampling-rate above 0) without a bucket '
                'flag.'
            )
    else:
        managed_types = [lt for lt in on if lt.key in (managed or ())]

    wire = {}
    missing = []
    for log_type in on:
        if log_type in named or log_type in managed_types:
            continue
        stored = stored_bucket_arn(log_type, body_getter() or {})
        if stored:
            wire[log_type.wire_kwarg] = stored
        else:
            missing.append(log_type)
    if missing:
        raise ValidationError(
            f'S3 delivery of {_join([lt.label for lt in missing])} needs '
            'a bucket, and the environment has none yet.',
            hint=(
                f'Pass {_join([lt.option for lt in missing])} with a bucket '
                'name or ARN, or --managed-bucket to have one created.'
            ),
        )

    shown = OrderedDict()
    for log_type in on:
        if log_type in named:
            wire[log_type.wire_kwarg] = named[log_type]
            shown[log_type.bucket_flag] = named[log_type]
        elif log_type in managed_types:
            arn, created = ensure_managed(log_type)
            wire[log_type.wire_kwarg] = arn
            shown[log_type.bucket_flag] = (
                f'{arn} (new managed bucket)'
                if created
                else f'{arn} (managed bucket)'
            )
    return wire, shown


def apply_bucket_kwargs(supplied, wire_kwargs, body_getter, ensure_managed):
    """Move the bucket choices out of ``wire_kwargs`` into the
    ``*_s3_bucket_arn`` kwargs :func:`resolve_bucket_kwargs` picks, and
    return its summary rows.

    ``wire_kwargs`` must already hold every rate the call sends. The
    bucket keys are removed from it whether or not they were
    copied there from ``supplied``.
    """
    for key in S3_BUCKET_KEYS:
        wire_kwargs.pop(key, None)
    wire, shown = resolve_bucket_kwargs(
        wire_kwargs,
        supplied,
        body_getter,
        ensure_managed,
    )
    wire_kwargs.update(wire)
    return shown


# ---------------------------------------------------------------------------
# Interactive
# ---------------------------------------------------------------------------

_KEEP_CHOICE = 'Keep the current bucket ({arn})'
_MANAGED_CHOICE = 'Create a managed bucket ({name})'
_MANAGED_CHOICE_UNNAMED = 'Create a managed bucket'
_SHARED_CHOICE = "Use the app's managed bucket ({name})"
_OTHER_CHOICE = 'Use another bucket (enter a name or ARN)'


def _managed_choice(log_type, managed_buckets, stored):
    """The menu row for ``log_type``'s managed bucket, or ``None`` when it
    is the bucket the environment already has (the keep row covers it).
    """
    try:
        name = managed_buckets.name(log_type)
        shared = managed_buckets.shared(log_type)
    except AmplifyError:
        return _MANAGED_CHOICE_UNNAMED
    if not shared:
        return _MANAGED_CHOICE.format(name=name)
    if stored == f'arn:{managed_buckets.partition}:s3:::{name}':
        return None
    return _SHARED_CHOICE.format(name=name)


def prompt_for_buckets(
    supplied, body, managed_buckets, select_fn, prompt_text_fn
):
    """Ask which bucket each log type the user's chosen values turn S3
    delivery on for goes to, and record the answers in ``supplied`` the
    way the flags would: a bucket ARN under the bucket flag, or the log
    type in the :data:`MANAGED_BUCKET_FLAG` set.

    The choices are the environment's current bucket (when it has one,
    listed first), the app's managed bucket (one another environment
    already uses, or a new one), and a bucket the user names. A log type
    the user did not touch is not asked about; the resolver keeps its
    stored bucket.
    """
    managed = set()
    for log_type in LOG_TYPES:
        if log_type.bucket_flag in supplied:
            continue
        if not s3_delivery_on(log_type, supplied):
            continue
        choices = []
        stored = stored_bucket_arn(log_type, body or {})
        if stored:
            choices.append(_KEEP_CHOICE.format(arn=stored))
        managed_choice = _managed_choice(log_type, managed_buckets, stored)
        if managed_choice:
            choices.append(managed_choice)
        choices.append(_OTHER_CHOICE)
        picked = next(
            iter(
                select_fn(
                    f'S3 bucket for the {log_type.label}:',
                    choices,
                )
            )
        )
        if picked == managed_choice:
            managed.add(log_type.key)
        elif picked == _OTHER_CHOICE:
            supplied[log_type.bucket_flag] = bucket_arn(
                prompt_text_fn('Bucket name or ARN'),
                log_type.option,
                managed_buckets.partition,
            )
    if managed:
        supplied[MANAGED_BUCKET_FLAG] = managed
