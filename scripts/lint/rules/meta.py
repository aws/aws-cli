# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Bookkeeping rules emitted by the engine itself.  They are registered
so they show up in --list and can be selected with --rule."""

from lint.core import FileRule, register


class _MetaRule(FileRule):
    scope = ('**',)
    evidence_prs = ()

    def check(self, ctx):
        return ()


@register
class BadSuppression(_MetaRule):
    id = 'bad-suppression'
    title = 'Suppression comments must name a known rule and give a reason'
    rationale = (
        'A suppression without a reason cannot be reviewed, and one '
        'naming an unknown rule silently suppresses nothing.'
    )
    fix = 'use "# lint: allow RULE-ID -- reason"'


@register
class UnusedSuppression(_MetaRule):
    id = 'unused-suppression'
    title = 'Suppression comments must suppress something'
    rationale = (
        'Stale suppressions hide future regressions on the same line '
        'and mislead readers about why code looks odd.'
    )
    fix = 'remove the stale suppression'


@register
class ParseError(_MetaRule):
    id = 'parse-error'
    diff_only = False
    title = 'Python files must parse'
    rationale = 'AST rules cannot check a file that does not parse.'


@register
class InternalError(_MetaRule):
    id = 'internal-error'
    diff_only = False
    title = 'A rule crashed'
    rationale = 'Rule crashes are reported, never silently swallowed.'
