# Copyright 2014 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0e
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
import codecs
import json
import os
import sys
import tempfile
from io import StringIO

import pytest

from awscli.compat import compat_open
from awscli.customizations.cloudformation.artifact_exporter import Template
from awscli.customizations.cloudformation.package import PackageCommand
from awscli.customizations.cloudformation.yamlhelper import yaml_dump
from awscli.testutils import mock
from tests.unit.customizations.cloudformation import BaseYAMLTest


class FakeArgs:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def __contains__(self, key):
        return key in self.__dict__


def get_example_template():
    return {"Parameters": {"Key1": "Value1"}, "Resources": {"Resource1": {}}}


class TestPackageCommand(BaseYAMLTest):
    def setUp(self):
        super(TestPackageCommand, self).setUp()
        self.session = mock.Mock()
        self.session.get_scoped_config.return_value = {}
        self.parsed_args = FakeArgs(
            template_file='./foo',
            s3_bucket="s3bucket",
            s3_prefix="s3prefix",
            kms_key_id="kmskeyid",
            output_template_file="./oputput",
            use_json=False,
            force_upload=False,
            metadata=None,
        )
        self.parsed_globals = FakeArgs(
            region="us-east-1", endpoint_url=None, verify_ssl=None
        )
        self.package_command = PackageCommand(self.session)

    @mock.patch("awscli.customizations.cloudformation.package.yaml_dump")
    def test_main(self, mock_yaml_dump):
        exported_template_str = "hello"

        self.package_command.write_output = mock.Mock()
        self.package_command._export = mock.Mock()
        mock_yaml_dump.return_value = exported_template_str

        # Create a temporary file and make this my template
        with tempfile.NamedTemporaryFile() as handle:
            for use_json in (False, True):
                filename = handle.name
                self.parsed_args.template_file = filename
                self.parsed_args.use_json = use_json

                rc = self.package_command._run_main(
                    self.parsed_args, self.parsed_globals
                )
                self.assertEqual(rc, 0)

                self.package_command._export.assert_called_once_with(
                    filename, use_json
                )
                self.package_command.write_output.assert_called_once_with(
                    self.parsed_args.output_template_file, mock.ANY
                )

                self.package_command._export.reset_mock()
                self.package_command.write_output.reset_mock()

    def test_main_error(self):
        self.package_command._export = mock.Mock()
        self.package_command._export.side_effect = RuntimeError()

        # Create a temporary file and make this my template
        with tempfile.NamedTemporaryFile() as handle:
            filename = handle.name
            self.parsed_args.template_file = filename

            with self.assertRaises(RuntimeError):
                self.package_command._run_main(
                    self.parsed_args, self.parsed_globals
                )

    @mock.patch("awscli.customizations.cloudformation.package.sys.stdout")
    def test_write_output_to_stdout(self, stdoutmock):
        data = "some data"
        filename = None

        self.package_command.write_output(filename, data)
        stdoutmock.write.assert_called_once_with(data)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-8-sig"])
def test_write_output_to_file_uses_file_encoding(
    tmp_path, monkeypatch, encoding
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", encoding)
    output_file = tmp_path / "packaged.yaml"
    data = "Description: テスト \U0002000b"

    package_command = PackageCommand(mock.Mock())
    package_command.write_output(str(output_file), data)

    assert output_file.read_bytes() == data.encode(encoding)


def test_write_output_utf8_sig_with_leading_bom_round_trips(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "utf-8-sig")
    output_file = tmp_path / "packaged.yaml"
    data = "\ufeffDescription: テスト\n"

    package_command = PackageCommand(mock.Mock())
    package_command.write_output(str(output_file), data)

    expected = data.replace("\n", os.linesep).encode("utf-8-sig")
    assert output_file.read_bytes() == expected
    with compat_open(str(output_file), "r") as fp:
        assert fp.read() == data


def test_write_output_cp932_lossless_japanese(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "cp932")
    output_file = tmp_path / "packaged.yaml"
    data = "Description: テスト\n"

    package_command = PackageCommand(mock.Mock())
    package_command.write_output(str(output_file), data)

    expected = data.replace("\n", os.linesep).encode("cp932")
    assert output_file.read_bytes() == expected
    with compat_open(str(output_file), "r") as fp:
        assert fp.read() == data


@pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="PEP 597 encoding='locale' requires Python 3.10+",
)
def test_write_output_locale_encoding(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "locale")
    output_file = tmp_path / "packaged.yaml"
    expected_file = tmp_path / "expected.yaml"
    data = "Description: locale-test\n"

    with open(expected_file, "w", encoding="locale") as fp:
        fp.write(data)

    package_command = PackageCommand(mock.Mock())
    package_command.write_output(str(output_file), data)

    assert output_file.read_bytes() == expected_file.read_bytes()
    assert output_file.read_text(encoding="locale") == data


def test_write_output_resolves_encoding_once(tmp_path):
    output_file = tmp_path / "packaged.yaml"
    data = "Description: test\n"
    mock_getpreferredencoding = mock.Mock(return_value="utf-8")

    with mock.patch(
        "awscli.customizations.cloudformation.package.getpreferredencoding",
        mock_getpreferredencoding,
    ):
        with mock.patch(
            "awscli.compat.getpreferredencoding",
            mock_getpreferredencoding,
        ):
            package_command = PackageCommand(mock.Mock())
            package_command.write_output(str(output_file), data)

    mock_getpreferredencoding.assert_called_once_with()
    assert output_file.read_bytes() == data.replace("\n", os.linesep).encode(
        "utf-8"
    )


@pytest.mark.parametrize("encoding", ["ascii", "cp932"])
def test_write_output_encoding_error_preserves_existing_file(
    tmp_path, monkeypatch, encoding
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", encoding)
    output_file = tmp_path / "packaged.yaml"
    original_bytes = b"Description: original\n"
    output_file.write_bytes(original_bytes)

    package_command = PackageCommand(mock.Mock())
    with pytest.raises(UnicodeEncodeError):
        package_command.write_output(str(output_file), "Description: \u20ac\n")

    assert output_file.read_bytes() == original_bytes


@pytest.mark.parametrize("lossy_char", ["\u301c", "\u2212", "\u00a2"])
def test_write_output_lossy_cp932_raises_and_preserves_existing_file(
    tmp_path, monkeypatch, lossy_char
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "cp932")
    output_file = tmp_path / "packaged.yaml"
    original_bytes = b"Description: original\n"
    output_file.write_bytes(original_bytes)

    package_command = PackageCommand(mock.Mock())
    with pytest.raises(UnicodeEncodeError) as exc_info:
        package_command.write_output(
            str(output_file), f"Description: {lossy_char}\n"
        )

    assert "cp932" in str(exc_info.value)
    assert "utf-8" in str(exc_info.value)
    assert output_file.read_bytes() == original_bytes


def test_write_output_unknown_encoding_preserves_existing_file(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "not-a-valid-encoding")
    output_file = tmp_path / "packaged.yaml"
    original_bytes = b"Description: original\n"
    output_file.write_bytes(original_bytes)

    package_command = PackageCommand(mock.Mock())
    with pytest.raises(LookupError):
        package_command.write_output(
            str(output_file), "Description: updated\n"
        )

    assert output_file.read_bytes() == original_bytes


def test_package_same_path_encoding_error_preserves_input_template(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "ascii")
    template_file = tmp_path / "template.json"
    original_bytes = (
        b'{"Description":"\\u20ac",'
        b'"Resources":{"B":{"Type":"AWS::S3::Bucket"}}}'
    )
    assert len(original_bytes) == 69
    template_file.write_bytes(original_bytes)

    session = mock.Mock()
    session.get_scoped_config.return_value = {}
    package_command = PackageCommand(session)
    parsed_args = FakeArgs(
        template_file=str(template_file),
        s3_bucket="s3bucket",
        s3_prefix=None,
        kms_key_id=None,
        output_template_file=str(template_file),
        use_json=True,
        force_upload=False,
        metadata=None,
    )
    parsed_globals = FakeArgs(
        region="us-east-1", endpoint_url=None, verify_ssl=None
    )

    with pytest.raises(UnicodeEncodeError):
        package_command._run_main(parsed_args, parsed_globals)

    assert template_file.read_bytes() == original_bytes


def test_package_cp932_dual_key_json_rejects_lossy_encoding(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_CLI_FILE_ENCODING", "cp932")
    template_file = tmp_path / "template.json"
    original_bytes = (
        b'{"Resources":{"B":{"Type":"AWS::S3::Bucket",'
        b'"Metadata":{"\\u301c":"a","\\uff5e":"b"}}}}'
    )
    template_file.write_bytes(original_bytes)

    output_file = tmp_path / "packaged.json"
    preexisting_bytes = b'{"Description":"preexisting"}\n'
    output_file.write_bytes(preexisting_bytes)

    session = mock.Mock()
    session.get_scoped_config.return_value = {}
    package_command = PackageCommand(session)
    parsed_globals = FakeArgs(
        region="us-east-1", endpoint_url=None, verify_ssl=None
    )

    # Case 1: distinct pre-existing output file is preserved intact.
    separate_args = FakeArgs(
        template_file=str(template_file),
        s3_bucket="s3bucket",
        s3_prefix=None,
        kms_key_id=None,
        output_template_file=str(output_file),
        use_json=True,
        force_upload=False,
        metadata=None,
    )
    with pytest.raises(UnicodeEncodeError) as exc_info:
        package_command._run_main(separate_args, parsed_globals)

    assert "cp932" in str(exc_info.value)
    assert "utf-8" in str(exc_info.value)
    assert (
        exc_info.value.object[exc_info.value.start : exc_info.value.end]
        == "\u301c"
    )
    assert output_file.read_bytes() == preexisting_bytes
    assert template_file.read_bytes() == original_bytes

    # Case 2: same-path input/output template retains both original keys.
    same_path_args = FakeArgs(
        template_file=str(template_file),
        s3_bucket="s3bucket",
        s3_prefix=None,
        kms_key_id=None,
        output_template_file=str(template_file),
        use_json=True,
        force_upload=False,
        metadata=None,
    )
    with pytest.raises(UnicodeEncodeError) as exc_info:
        package_command._run_main(same_path_args, parsed_globals)

    assert "cp932" in str(exc_info.value)
    assert "utf-8" in str(exc_info.value)
    assert (
        exc_info.value.object[exc_info.value.start : exc_info.value.end]
        == "\u301c"
    )
    assert template_file.read_bytes() == original_bytes
    parsed = json.loads(template_file.read_text(encoding="cp932"))
    assert parsed["Resources"]["B"]["Metadata"] == {
        "\u301c": "a",
        "\uff5e": "b",
    }


@pytest.mark.parametrize("data", ["Description: test\n", ""])
def test_write_output_trailing_decoded_chars_clamps_error_span(
    tmp_path, monkeypatch, data
):
    codec_name = "awscli_test_trailing_chars"

    class Utf8IncrementalEncoder(codecs.IncrementalEncoder):
        def encode(self, input, final=False):
            return input.encode("utf-8")

    class TrailingIncrementalDecoder(codecs.IncrementalDecoder):
        def decode(self, input, final=False):
            text = input.decode("utf-8")
            if final:
                text += "!"
            return text

    codec_info = codecs.CodecInfo(
        name=codec_name,
        encode=lambda s, errors="strict": (s.encode("utf-8", errors), len(s)),
        decode=lambda b, errors="strict": (
            b.decode("utf-8", errors) + "!",
            len(b),
        ),
        incrementalencoder=Utf8IncrementalEncoder,
        incrementaldecoder=TrailingIncrementalDecoder,
    )

    def search_fn(name):
        if name == codec_name:
            return codec_info
        return None

    codecs.register(search_fn)
    try:
        monkeypatch.setenv("AWS_CLI_FILE_ENCODING", codec_name)
        output_file = tmp_path / "packaged.yaml"
        original_bytes = b"Description: original\n"
        output_file.write_bytes(original_bytes)

        package_command = PackageCommand(mock.Mock())
        with pytest.raises(UnicodeEncodeError) as exc_info:
            package_command.write_output(str(output_file), data)

        assert exc_info.value.start == len(data)
        assert exc_info.value.end == len(data)
        assert exc_info.value.end <= len(data)
        assert "trailing characters" in exc_info.value.reason
        assert codec_name in str(exc_info.value)
        assert "utf-8" in str(exc_info.value)
        assert output_file.read_bytes() == original_bytes
    finally:
        if hasattr(codecs, "unregister"):
            codecs.unregister(search_fn)
