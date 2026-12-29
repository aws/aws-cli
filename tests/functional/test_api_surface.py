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
from awscli.alias import AliasLoader
from awscli.arguments import CustomArgument
from awscli.botocore.loaders import Loader
from awscli.clidriver import ServiceCommand
from awscli.customizations.commands import BasicCommand
from awscli.customizations.utils import make_hidden_alias, rename_argument
from awscli.lazy import LazyCommand
from tests.surface import surface

MODEL_ONLY = (
    '--expected-bucket-owner',
    '--cli-input-json',
    '--max-items',
    '--next-token',
    '--continuation-token',
    '--max-keys',
)
EC2_STANDARD = (
    '--dry-run',
    '--no-dry-run',
    '--max-items',
    '--max-results',
    '--next-token',
    '--page-size',
    '--starting-token',
)


class FakeCommand(BasicCommand):
    NAME = 'surface-fake'
    ARG_TABLE = [
        {'name': 'target', 'positional_arg': True},
        {'name': 'mode', 'required': True, 'choices': ['b', 'a']},
        {'name': 'items', 'nargs': '+'},
        {'name': 'force', 'action': 'store_true'},
        {'name': 'size', 'cli_type_name': 'integer', 'default': 3},
    ]


def add_fake_command(command_table, session, **kwargs):
    command_table['surface-fake'] = FakeCommand(session)


def customize_get_bucket_location(argument_table, **kwargs):
    rename_argument(argument_table, 'bucket', 'bucket-name')
    make_hidden_alias(argument_table, 'bucket-name', 'bucket-id')
    argument_table['expected-bucket-owner']._UNDOCUMENTED = True
    argument_table['extra'] = CustomArgument('extra')


def walk(only, event_hooks=None):
    with surface.hermetic(event_hooks) as test:
        return surface.walk(test.driver, only)


def records(blocks):
    return [record for block in blocks for record in block]


def test_custom_command_records():
    hooks = [('building-command-table.main', add_fake_command)]
    assert walk(('surface-fake',), hooks) == {
        ('surface-fake',): [
            ('C', 'surface-fake', 'custom'),
            ('I', 'surface-fake --force', 'boolean action=store_true'),
            ('I', 'surface-fake --items', 'string nargs=+'),
            ('I', 'surface-fake --mode', 'string required choices=a|b'),
            ('I', 'surface-fake --size', 'integer default=3'),
            ('I', 'surface-fake <target>', 'string required'),
        ]
    }


def test_model_operation_keeps_only_customizations():
    event = 'building-argument-table.s3api.get-bucket-location'
    commands = walk(('s3api',), [(event, customize_get_bucket_location)])
    key = 's3api get-bucket-location'
    assert commands.pop(('s3api', 'get-bucket-location')) == [
        ('C', key, 'model'),
        ('I', f'{key} --bucket-id', 'member=Bucket optional hidden'),
        ('I', f'{key} --bucket-name', 'member=Bucket optional'),
        (
            'I',
            f'{key} --expected-bucket-owner',
            'member=ExpectedBucketOwner hidden',
        ),
        ('I', f'{key} --extra', 'string'),
    ]
    for _, key, _ in records(commands.values()):
        assert not key.endswith(MODEL_ONLY), key


def test_real_customizations_are_recorded():
    commands = walk(('s3', 'cloudwatch', 'sagemaker', 'ecs', 'ec2', 'rds'))
    found = {
        (cat, key): value for cat, key, value in records(commands.values())
    }
    assert ('I', 's3 cp --acl') in found
    assert found[('C', 'cloudwatch get-o-tel-enrichment')] == 'model hidden'
    version = ('I', 'sagemaker wait image-version-created --version-number')
    assert found[version] == 'member=Version'
    assert ('I', 'ecs create-express-gateway-service --monitor-mode') in found
    assert ('I', 'ec2 create-image --reboot') in found
    assert found[('C', 'cloudwatch get-otel-enrichment')] == 'model'
    options = ('I', 'rds add-option-to-option-group --options')
    assert found[options] == 'member=OptionsToInclude'
    for cat, key in found:
        if key.startswith('ec2 '):
            assert not key.endswith(EC2_STANDARD), key
    with surface.hermetic() as test:
        head = surface.global_records(test.driver)
    assert ('I', 'rename ec2.*.no-egress', '--ingress') in head


def test_hermetic_ignores_user_files(tmp_path, monkeypatch):
    alias = tmp_path / 'alias'
    alias.write_text(
        '[toplevel]\nsurface-alias = sts\n\n'
        '[command sts]\nme = get-caller-identity\n'
    )
    monkeypatch.setattr(AliasLoader.__init__, '__defaults__', (str(alias),))
    with surface.hermetic() as test:
        assert surface.walk(test.driver, ('sts', 'surface-alias')) == {}
        loader = test.driver.session.get_component('data_loader')
    assert loader.search_paths == [
        surface.DATA_PATH,
        Loader.BUILTIN_DATA_PATH,
    ]


def test_model_independent_records_match_snapshot():
    # Everything except the blocks of model services and the standard
    # arguments collected from them: those depend on the models and are
    # checked by scripts/surface/check.py instead.
    with surface.hermetic() as test:
        driver = test.driver
        tops = set()
        for name, command in driver.subcommand_table.items():
            if isinstance(command, LazyCommand):
                command = command._resolve()
            if not isinstance(command, ServiceCommand):
                tops.add(name)
        expected = surface.global_records(driver)
        for block in surface.walk(driver, tops).values():
            expected += block
    expected += surface.plugin_records()
    blocks = surface.parse(surface.SNAPSHOT.read_text(encoding='ascii'))
    standard = [r for r in blocks[0] if r[1].startswith('standard ')]
    actual = [r for r in blocks[0] if r not in standard] + blocks[-1]
    for block in blocks[1:-1]:
        top = block[0][1].split()[0]
        if top in tops:
            actual += block
    render = surface.render
    assert render([sorted(actual)]) == render([sorted(expected)])


def test_snapshot_is_well_formed():
    data = surface.SNAPSHOT.read_bytes()
    text = data.decode('ascii')
    assert '\r' not in text
    assert text.endswith('\n')
    assert text.split('\n', 1)[0] == surface.HEADER
    blocks = surface.parse(text)
    assert surface.render(blocks) == text
    keys = [(cat, key) for cat, key, _ in records(blocks)]
    assert len(keys) == len(set(keys))
    for _, _, value in records(blocks):
        assert value and value == value.strip(), value
    assert {cat for cat, _, _ in blocks[0]} == {'I'}
    assert {cat for cat, _, _ in blocks[-1]} == {'P'}
    assert blocks[0] == sorted(blocks[0])
    assert blocks[-1] == sorted(blocks[-1])
    paths = []
    for block in blocks[1:-1]:
        (cat, path, _), rest = block[0], block[1:]
        assert cat == 'C'
        paths.append(tuple(path.split()))
        assert {cat for cat, _, _ in rest} <= {'I'}
        assert rest == sorted(rest)
        for _, key, _ in rest:
            name = key[len(path) + 1 :]
            assert key == f'{path} {name}' and ' ' not in name
    assert paths == sorted(paths)
