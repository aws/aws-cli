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

import functools
import re

from review_checks.core import Rule, register

# Bytes that are not UTF-8 decode to lone surrogates (surrogateescape).
_UNDECODABLE_RE = re.compile('[\udc80-\udcff]')


@register
class YamlParses(Rule):
    id = 'yaml-parses'
    title = 'YAML files load with a safe loader'
    scope = ('**/*.yml', '**/*.yaml')
    # The paths the exclude regex of the former .pre-commit-config.yaml
    # skipped (its entries that match no YAML file are left out).  The two
    # CloudFormation inputs use short-form tags such as !Ref, which a safe
    # loader rejects on purpose.
    exclude = (
        '.changes/**',
        '.github/**',
        'awscli/examples/**',
        'awscli/topics/**',
        'doc/source/guzzle_sphinx_theme/**',
        'exe/assets/**',
        'tests/functional/botocore/endpoint-rules/**',
        'tests/functional/cloudformation/deploy_templates/booleans/input.yml',
        'tests/functional/cloudformation/deploy_templates/nested-tag/input.yml',
        'tests/unit/botocore/auth/aws4_testsuite/**',
        'tests/unit/botocore/data/endpoints/**',
        'tests/unit/botocore/response_parsing/xml/**',
    )

    def check(self, ctx):
        bad = _UNDECODABLE_RE.search(ctx.text)
        if bad:
            line, col = _line_col(ctx.text, bad.start())
            yield ctx.violation(line, 'is not valid UTF-8', col=col)
            return
        try:
            ruamel_yaml, loader = _safe_loader()
        except ImportError:
            yield ctx.violation(
                1,
                'cannot check: ruamel.yaml is not installed '
                '(python -m pip install ruamel.yaml)',
            )
            return
        try:
            # Like check-yaml without --allow-multiple-documents: a single
            # document, with every node constructed.
            loader.load(ctx.text)
        except ruamel_yaml.YAMLError as e:
            line, col, message = _describe(e, ctx.text)
            yield ctx.violation(
                line, f'does not load as YAML: {message}', col=col
            )
        except (ValueError, LookupError, TypeError, ArithmeticError) as e:
            # The safe constructor raises plain Python errors for some
            # scalars it cannot build, such as 'a: 2020-02-30' (an
            # impossible date) or 'a: !!bool maybe'.  These carry no
            # position, so they are reported on line 1.
            yield ctx.violation(
                1, f'does not load as YAML: {type(e).__name__}: {e}'
            )


# The tags ruamel.yaml's SafeConstructor handles, and its methods for them.
_SAFE_TAGS = {
    'null': 'construct_yaml_null',
    'bool': 'construct_yaml_bool',
    'int': 'construct_yaml_int',
    'float': 'construct_yaml_float',
    'binary': 'construct_yaml_binary',
    'timestamp': 'construct_yaml_timestamp',
    'omap': 'construct_yaml_omap',
    'pairs': 'construct_yaml_pairs',
    'set': 'construct_yaml_set',
    'str': 'construct_yaml_str',
    'seq': 'construct_yaml_seq',
    'map': 'construct_yaml_map',
}


@functools.cache
def _safe_loader():
    # Imported lazily: ruamel.yaml is a CLI dependency, but the framework
    # itself needs only the standard library.
    import ruamel.yaml
    from ruamel.yaml.constructor import SafeConstructor

    # CLI code registers constructors on the shared SafeConstructor class
    # (for example CloudFormation's '!' tags and a mapping constructor that
    # allows duplicate keys), so its tables depend on what ran before in
    # the process.  Use a subclass with its own copy of the standard ones.
    class Constructor(SafeConstructor):
        yaml_constructors = {
            f'tag:yaml.org,2002:{tag}': getattr(SafeConstructor, method)
            for tag, method in _SAFE_TAGS.items()
        }
        yaml_constructors[None] = SafeConstructor.construct_undefined
        yaml_multi_constructors = {}

    loader = ruamel.yaml.YAML(typ='safe')
    loader.Constructor = Constructor
    return ruamel.yaml, loader


def _line_col(text, index):
    """The 1-based line and column of ``text[index]``."""
    line_start = text.rfind('\n', 0, index) + 1
    return text.count('\n', 0, index) + 1, index - line_start + 1


def _describe(error, text):
    """The 1-based line and column, and a one-line message, of a
    ``YAMLError`` raised for ``text``."""
    problem = getattr(error, 'problem', None)
    if problem is None:  # e.g. ReaderError, which has a stream position
        position = getattr(error, 'position', None)
        line, col = 1, 1
        if isinstance(position, int) and 0 <= position <= len(text):
            line, col = _line_col(text, position)
        return line, col, ' '.join(str(error).split())
    context = getattr(error, 'context', None)
    message = f'{context}: {problem}' if context else problem
    mark = getattr(error, 'problem_mark', None) or getattr(
        error, 'context_mark', None
    )
    if mark is None:
        return 1, 1, message
    return mark.line + 1, mark.column + 1, message
