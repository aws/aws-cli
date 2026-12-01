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
"""``aws amplifygen3 cache revalidate`` — mark matching ISR cache entries
stale.

The revalidate command marks the ISR cache entries scoped by the
supplied ``--tag`` values stale for the target deployment. The next
request for a stale entry serves the previously stored (stale) response
while a background rebuild runs, matching Next.js ``revalidateTag``
semantics. The optional ``--expiration-period`` option is forwarded to
the service ``StartCacheRevalidation`` operation as
``ExpirationPeriodSeconds`` when supplied and omitted otherwise.
"""

from awscli.customizations.amplifygen3.api import AmplifyApiClient
from awscli.customizations.amplifygen3.base import AmplifyBaseCommand
from awscli.customizations.amplifygen3.cache.utils import (
    DeploymentResolver,
    build_cache_arg_table,
    build_cache_request,
    render_submission_confirmation,
    submission_document,
    validate_cache_tags,
    validate_expiration_period,
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import wants_structured_output


class RevalidateCommand(AmplifyBaseCommand):
    NAME = 'revalidate'
    DESCRIPTION = (
        'Mark the cache entries that have any of the given tags as '
        'stale. The next request for each one still gets the stored '
        'content while a fresh copy is built in the background, like '
        'Next.js revalidateTag. Limit how long stale content can be '
        'served with --expiration-period; to stop serving it right '
        'away, use ``aws amplifygen3 cache purge``.\n'
        '\n'
        'By default, the command targets the active deployment of the '
        '--env environment (preview by default). It submits '
        'the request and returns; each entry is rebuilt when it is next '
        'requested.'
    )
    INTERRUPT_MESSAGE = 'Revalidate interrupted.'

    def _build_arg_table(self):
        # Shared table plus the revalidate-only --expiration-period option.
        return build_cache_arg_table(include_expiration=True)

    def _execute(self, parsed_args, parsed_globals):
        """Submit a ``StartCacheRevalidation`` request for the target
        deployment.

        Runs the same fixed, fail-fast validation order as the purge
        command, plus the revalidate-only expiration-period check, so
        the most specific local error fires before any network call and
        no data-plane call is made on a rejected invocation: validate the
        ``--tag`` scope, validate the optional ``--expiration-period``,
        resolve the app name, read the target environment, verify AWS
        credentials, construct the API client, resolve the target
        deployment, build the wire request (including
        ``ExpirationPeriodSeconds`` only when supplied), submit the
        request, and write a submission confirmation naming the
        deployment id.
        """
        tags = validate_cache_tags(parsed_args.tag)
        expiration_period = validate_expiration_period(
            parsed_args.expiration_period
        )
        app_name = resolve_app_name(parsed_args.app)
        environment = parsed_args.env
        validate_aws_credentials(self._session, parsed_globals)
        api = AmplifyApiClient(
            self._session,
            region_name=parsed_globals.region,
            endpoint_url=parsed_globals.endpoint_url,
            parsed_globals=parsed_globals,
        )
        resolver = DeploymentResolver(api, app_name, environment)
        deployment_id = resolver.resolve(parsed_args.deployment_id)
        request = build_cache_request(
            app_name,
            environment,
            deployment_id,
            tags,
            expiration_period=expiration_period,
        )
        api.revalidate_cache(**request)
        if wants_structured_output(parsed_globals):
            self._display_structured(
                submission_document(request),
                parsed_globals,
            )
            return 0
        render_submission_confirmation('Revalidate', deployment_id, tags)
        return 0
