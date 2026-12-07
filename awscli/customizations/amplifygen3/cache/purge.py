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
"""``aws amplifygen3 cache purge`` — drop matching ISR cache entries.

Drops the ISR cache entries whose associated cache tags include at least
one of the supplied ``--tag`` values, placing each dropped entry in a
cold-cache state so the next request rebuilds it from scratch. Maps to
the service ``ResetCache`` operation.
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
)
from awscli.customizations.amplifygen3.app.utils import (
    resolve_app_name,
    validate_aws_credentials,
)
from awscli.customizations.amplifygen3.output import wants_structured_output


class PurgeCommand(AmplifyBaseCommand):
    NAME = 'purge'
    DESCRIPTION = (
        'Drop the cache entries that have any of the given tags, so the '
        'next request for each one rebuilds it from scratch and waits '
        'for the result. Use it when outdated content must stop being '
        'served right away; to keep serving the stored content while it '
        'rebuilds, use ``aws amplifygen3 cache revalidate``.\n'
        '\n'
        'By default, the command targets the active deployment of the '
        '--env environment (preview by default). It submits '
        'the request and returns without waiting for the entries to be '
        'dropped.'
    )
    INTERRUPT_MESSAGE = 'Purge interrupted.'

    def _build_arg_table(self):
        # No --expiration-period on purge: the ResetCache operation has
        # no ExpirationPeriodSeconds field, so the shared builder is
        # called with the default include_expiration=False.
        return build_cache_arg_table()

    def _execute(self, parsed_args, parsed_globals):
        """Submit a ``ResetCache`` request.

        Fixed order: validate tags, resolve the app, verify credentials,
        resolve the target deployment, build the request, call
        ``purge_cache``, confirm submission, return 0.
        """
        tags = validate_cache_tags(parsed_args.tag)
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
        )
        api.purge_cache(**request)

        if wants_structured_output(parsed_globals):
            self._display_structured(
                submission_document(request),
                parsed_globals,
            )
            return 0
        render_submission_confirmation('Purge', deployment_id, tags)
        return 0
