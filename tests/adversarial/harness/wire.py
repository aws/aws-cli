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
"""AWS wire bridge: decode recorded requests, encode service responses.

Ported from the Rust port's tests/awswire.py and generalized:

* every protocol in botocore/data, including smithy-rpc-v2-cbor
  (routing on ``/service/<targetPrefix>/operation/<Op>``, CBOR request
  decoding through botocore's CBOR parser, CBOR response encoding through
  ``RpcV2CBORSerializer``);
* service models are loaded lazily, one per service actually seen, from
  a hermetic Loader (no ``~/.aws/models``);
* the rest-xml output root element name is derived from the model (the
  payload member's shape name, else ``<Operation>Result``); a small S3
  table keeps the real names for realism, botocore ignores the root name.

IMPORTANT (critique #3): ``reconstruct`` decodes with the same models the
CLI serializes with, so "decoded params == expected params from the model"
is tautological for serializer bugs.  Use it to *observe* what was sent
(counts, operations, hosts, values the CLI transformed) and pair it with
independent oracles (golden bytes, differential runs).
"""

from __future__ import annotations

import base64
import binascii
import copy
import functools
import io
import json
import re
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from html import escape
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree

from localstub import HTTPResponse, RecordedHTTPRequest

from awscli.botocore import serialize as botocore_serialize
from awscli.botocore import utils as botocore_utils
from awscli.botocore.loaders import Loader
from awscli.botocore.model import ServiceModel
from awscli.botocore.parsers import RpcV2CBORParser

S3_XML_NAMESPACE = 'http://s3.amazonaws.com/doc/2006-03-01/'
S3_CONTROL_XML_NAMESPACE = 'http://awss3control.amazonaws.com/doc/2018-08-20/'

PROTOCOLS = (
    'ec2',
    'json',
    'query',
    'rest-json',
    'rest-xml',
    'smithy-rpc-v2-cbor',
)

_XML_NAMESPACES = {
    's3': S3_XML_NAMESPACE,
    's3control': S3_CONTROL_XML_NAMESPACE,
}

# Real S3 root names (botocore ignores the root element's name; these keep
# the bytes realistic for the operations people read most).
_S3_OUTPUT_ROOT_NAMES = {
    'CreateMultipartUpload': 'InitiateMultipartUploadResult',
    'CopyObject': 'CopyObjectResult',
    'DeleteObjects': 'DeleteResult',
    'GetBucketLocation': 'LocationConstraint',
    'GetObjectTagging': 'Tagging',
    'ListBuckets': 'ListAllMyBucketsResult',
    'ListObjects': 'ListBucketResult',
    'ListObjectsV2': 'ListBucketResult',
    'ListObjectVersions': 'ListVersionsResult',
    'UploadPartCopy': 'CopyPartResult',
}

_DUPLICATE_LITERAL_PREFERENCES = {
    ('DELETE', 'lifecycle'): 'DeleteBucketLifecycle',
    ('GET', 'lifecycle'): 'GetBucketLifecycleConfiguration',
    ('GET', 'notification'): 'GetBucketNotificationConfiguration',
    ('PUT', 'lifecycle'): 'PutBucketLifecycleConfiguration',
    ('PUT', 'notification'): 'PutBucketNotificationConfiguration',
}

_SSE_KEY_MEMBERS = {'SSECustomerKey', 'CopySourceSSECustomerKey'}
_SSE_MD5_MEMBERS = {'SSECustomerKeyMD5', 'CopySourceSSECustomerKeyMD5'}

_CHUNK_HEADER = re.compile(rb'^([0-9a-fA-F]+)(?:;[^\r\n]*)?\r\n')
_ACCESS_POINT_COPY_SOURCE = re.compile(
    r'^(?P<bucket>arn:[^:]+:s3:[^:]*:[0-9]{12}:'
    r'accesspoint[/:][^/]+)/object/(?P<key>.*)$'
)
_RPC_V2_PATH = re.compile(
    r'^/service/(?P<service>[^/]+)/operation/(?P<op>[^/]+)$'
)
_LABEL = re.compile(r'\{([^}]+)\}')

#: Command names whose service name differs (CLI renames).
COMMAND_SERVICE_NAMES = {
    'autoscale': 'autoscaling',
    'awslambda': 'lambda',
    'configservice': 'config',
    'ddb': 'dynamodb',
    'deploy': 'codedeploy',
    'eventbridge': 'events',
    's3': 's3',
    's3api': 's3',
}


class WireBridgeError(RuntimeError):
    """The harness could not decode a request or encode a response."""


class WireUnsupported(WireBridgeError):
    """A known harness gap (e.g. event-stream responses)."""


@dataclass(frozen=True)
class ServiceInfo:
    """Routing metadata of one service (cached in the catalog)."""

    name: str
    endpoint_prefix: str
    signing_name: str
    protocol: str
    target_prefix: str | None = None


@dataclass(frozen=True)
class ReconstructedRequest:
    service: str
    operation_model: Any
    params: dict[str, Any]
    wire_request: RecordedHTTPRequest


@dataclass(frozen=True)
class _RequestTarget:
    bucket: str | None
    key: str | None
    raw_path: str
    path: str
    query: dict[str, list[str]]
    uri_values: dict[str, str]


def hermetic_loader() -> Loader:
    """A Loader that reads only the repo's data directories."""
    import awscli  # noqa: PLC0415
    import awscli.botocore  # noqa: PLC0415

    awscli_root = awscli.__file__.rsplit('/', 1)[0]
    botocore_root = awscli.botocore.__file__.rsplit('/', 1)[0]
    return Loader(
        extra_search_paths=[f'{awscli_root}/data', f'{botocore_root}/data'],
        include_default_search_paths=False,
    )


@functools.cache
def default_loader() -> Loader:
    return hermetic_loader()


class WireProtocol:
    """Request decoding and response encoding for every protocol.

    ``service_index`` maps botocore service names to :class:`ServiceInfo`
    (the catalog provides it); without it only the service hint routes.
    """

    def __init__(
        self,
        service_index: Mapping[str, ServiceInfo]
        | Callable[[], Mapping[str, ServiceInfo]]
        | None = None,
        loader: Loader | None = None,
    ) -> None:
        self._service_index = service_index
        self._loader = loader or default_loader()
        self._models: dict[str, ServiceModel] = {}

    @property
    def service_index(self) -> dict[str, ServiceInfo]:
        """Routing metadata; a callable index is resolved on first use."""
        index = self._service_index
        if callable(index):
            index = index()
        if not isinstance(index, dict):
            index = dict(index or {})
        self._service_index = index
        return index

    # -- models -------------------------------------------------------
    def service_model(self, service_name: str) -> ServiceModel:
        model = self._models.get(service_name)
        if model is None:
            data = self._loader.load_service_model(service_name, 'service-2')
            model = ServiceModel(data, service_name=service_name)
            self._models[service_name] = model
        return model

    def operation_model(self, service_name: str, operation_name: str) -> Any:
        return self.service_model(service_name).operation_model(operation_name)

    def paginator_config(
        self, service_name: str, operation_name: str
    ) -> dict | None:
        try:
            data = self._loader.load_service_model(
                service_name, 'paginators-1'
            )
        except Exception:
            return None
        return data.get('pagination', {}).get(operation_name)

    # -- request side -------------------------------------------------
    def reconstruct(
        self,
        request: RecordedHTTPRequest,
        service_hint: str | None = None,
    ) -> ReconstructedRequest:
        target = self._request_target(request)
        service_name = self._service_name(request, service_hint)
        service_model = self.service_model(service_name)
        protocol = str(service_model.resolved_protocol)
        if service_name == 's3':
            operation_model = self._route_s3_operation(
                service_model, request, target
            )
        else:
            operation_model, uri_values = self._route_operation(
                service_model, request, target, protocol
            )
            target = _RequestTarget(
                bucket=target.bucket,
                key=target.key,
                raw_path=target.raw_path,
                path=target.path,
                query=target.query,
                uri_values=uri_values,
            )
        params = self._parse_params(operation_model, request, target)
        return ReconstructedRequest(
            service_name, operation_model, params, request
        )

    def _request_target(self, request: RecordedHTTPRequest) -> _RequestTarget:
        split = urlsplit(request.effective_path)
        raw_path = split.path or '/'
        path = unquote(raw_path)
        query = parse_qs(split.query, keep_blank_values=True)
        host = request.headers.get('host', '').split(':', 1)[0]
        bucket = self._virtual_host_bucket(host)
        key: str | None = None
        path_value = path.lstrip('/')
        if bucket is not None:
            if path_value:
                key = path_value
        elif path_value:
            bucket, separator, remainder = path_value.partition('/')
            if separator:
                key = remainder
        uri_values = {
            name: value
            for name, value in (('Bucket', bucket), ('Key', key))
            if value is not None
        }
        return _RequestTarget(bucket, key, raw_path, path, query, uri_values)

    def _service_name(
        self, request: RecordedHTTPRequest, service_hint: str | None
    ) -> str:
        host = request.headers.get('host', '').split(':', 1)[0].lower()
        hint = None
        if service_hint is not None:
            hint = COMMAND_SERVICE_NAMES.get(service_hint, service_hint)
        if '.s3-control.' in host or host.startswith('s3-control.'):
            return 's3control'
        if host.startswith('s3-outposts.') and urlsplit(
            request.effective_path
        ).path.startswith('/v20180820/'):
            return 's3control'
        if self._virtual_host_bucket(host) is not None:
            return 's3'
        rpc = _RPC_V2_PATH.match(urlsplit(request.effective_path).path)
        if rpc is not None:
            found = self._service_for_target_prefix(rpc['service'], hint)
            if found is not None:
                return found
        labels = host.split('.')
        if hint is not None and hint in self.service_index:
            info = self.service_index[hint]
            if self._host_matches(labels, info):
                return hint
        matches = [
            name
            for name, info in self.service_index.items()
            if self._host_matches(labels, info)
        ]
        if matches:
            return max(
                sorted(matches),
                key=lambda name: len(self.service_index[name].endpoint_prefix),
            )
        if hint is not None:
            return hint
        raise WireBridgeError(f'could not identify service for host {host!r}')

    def _service_for_target_prefix(
        self, prefix: str, hint: str | None
    ) -> str | None:
        if hint is not None:
            info = self.service_index.get(hint)
            if info is None or info.target_prefix == prefix:
                return hint
        for name in sorted(self.service_index):
            if self.service_index[name].target_prefix == prefix:
                return name
        return None

    @staticmethod
    def _host_matches(labels: list[str], info: ServiceInfo) -> bool:
        prefix = info.endpoint_prefix.lower()
        if not prefix:
            return False
        first = labels[0] if labels else ''
        if first in (prefix, f'{prefix}-fips'):
            return True
        # hostPrefix operations put labels before the endpoint prefix.
        return len(labels) > 1 and labels[1] in (prefix, f'{prefix}-fips')

    def _virtual_host_bucket(self, host: str) -> str | None:
        if not host:
            return None
        for marker in ('.s3.', '.s3-', '.s3.dualstack.'):
            marker_index = host.find(marker)
            if marker_index > 0:
                if host[:marker_index].startswith('s3-control'):
                    return None
                return host[:marker_index]
        return None

    def _route_s3_operation(
        self,
        service_model: Any,
        request: RecordedHTTPRequest,
        target: _RequestTarget,
    ) -> Any:
        method = request.method.upper()
        literal_matches = self._literal_operation_matches(
            service_model, method, target
        )
        if literal_matches:
            return self._choose_literal_operation(
                service_model, method, target, literal_matches
            )
        query = target.query
        headers = request.headers
        op = service_model.operation_model
        if method == 'GET':
            if target.key is not None and 'uploadId' in query:
                return op('ListParts')
            if target.key is not None:
                return op('GetObject')
            if target.bucket is not None:
                if query.get('list-type') == ['2']:
                    return op('ListObjectsV2')
                return op('ListObjects')
            return op('ListBuckets')
        if method == 'HEAD':
            return op('HeadObject' if target.key is not None else 'HeadBucket')
        if method == 'PUT':
            if target.key is None:
                return op('CreateBucket')
            if 'uploadId' in query:
                return op(
                    'UploadPartCopy'
                    if 'x-amz-copy-source' in headers
                    else 'UploadPart'
                )
            return op(
                'CopyObject' if 'x-amz-copy-source' in headers else 'PutObject'
            )
        if method == 'POST' and target.key is not None and 'uploadId' in query:
            return op('CompleteMultipartUpload')
        if method == 'DELETE':
            if target.key is not None and 'uploadId' in query:
                return op('AbortMultipartUpload')
            if target.key is not None:
                return op('DeleteObject')
            if target.bucket is not None:
                return op('DeleteBucket')
        raise WireBridgeError(
            f'could not route S3 request: {method} {request.effective_path} '
            f'host={request.headers.get("host", "")}'
        )

    def _route_operation(
        self,
        service_model: Any,
        request: RecordedHTTPRequest,
        target: _RequestTarget,
        protocol: str,
    ) -> tuple[Any, dict[str, str]]:
        if protocol in ('query', 'ec2'):
            return self._route_query_operation(service_model, request), {}
        if protocol == 'json':
            return self._route_json_operation(service_model, request), {}
        if protocol == 'smithy-rpc-v2-cbor':
            return self._route_rpc_v2_operation(service_model, request), {}
        if protocol in ('rest-json', 'rest-xml'):
            return self._route_rest_operation(service_model, request, target)
        raise WireBridgeError(
            f'unsupported {service_model.service_name} protocol: {protocol}'
        )

    def _route_rest_operation(
        self,
        service_model: Any,
        request: RecordedHTTPRequest,
        target: _RequestTarget,
    ) -> tuple[Any, dict[str, str]]:
        method = request.method.upper()
        best: tuple[tuple[int, int, int], Any, dict[str, str]] | None = None
        for operation_name in service_model.operation_names:
            operation_model = service_model.operation_model(operation_name)
            if operation_model.http.get('method', 'POST').upper() != method:
                continue
            template, _, literal = str(
                operation_model.http.get('requestUri', '/')
            ).partition('?')
            uri_values = _match_uri_template(template, target.raw_path)
            if uri_values is None:
                continue
            required = parse_qs(literal, keep_blank_values=True)
            if not all(
                name in target.query
                and set(values) - {''} <= set(target.query[name])
                for name, values in required.items()
            ):
                continue
            query_score = self._required_query_match_score(
                operation_model, target
            )
            if query_score is None:
                query_score = -1
            literal_length = len(_LABEL.sub('', template))
            score = (len(required), query_score, literal_length)
            if best is None or score > best[0]:
                best = (score, operation_model, uri_values)
        if best is not None:
            return best[1], best[2]
        raise WireBridgeError(
            f'could not route {service_model.service_name} request: '
            f'{method} {request.effective_path}'
        )

    def _route_query_operation(
        self, service_model: Any, request: RecordedHTTPRequest
    ) -> Any:
        body = (request.body or b'').decode('utf-8', errors='replace')
        actions = parse_qs(body).get('Action')
        if actions is None:
            actions = parse_qs(urlsplit(request.effective_path).query).get(
                'Action'
            )
        if actions is not None and len(actions) == 1:
            if actions[0] in service_model.operation_names:
                return service_model.operation_model(actions[0])
        raise WireBridgeError(
            f'could not route {service_model.service_name} request: '
            f'{request.method.upper()} {request.effective_path} '
            f'body={body[:200]!r}'
        )

    def _route_json_operation(
        self, service_model: Any, request: RecordedHTTPRequest
    ) -> Any:
        target = request.headers.get('x-amz-target')
        if target is None:
            raise WireBridgeError(
                f'missing x-amz-target for {service_model.service_name}'
            )
        operation_name = target.rsplit('.', 1)[-1]
        if operation_name not in service_model.operation_names:
            raise WireBridgeError(
                f'unknown {service_model.service_name} target: {target}'
            )
        return service_model.operation_model(operation_name)

    def _route_rpc_v2_operation(
        self, service_model: Any, request: RecordedHTTPRequest
    ) -> Any:
        match = _RPC_V2_PATH.match(urlsplit(request.effective_path).path)
        if match is None or match['op'] not in service_model.operation_names:
            raise WireBridgeError(
                f'could not route {service_model.service_name} rpc-v2 '
                f'request: {request.method} {request.effective_path}'
            )
        return service_model.operation_model(match['op'])

    def _literal_operation_matches(
        self, service_model: Any, method: str, target: _RequestTarget
    ) -> list[tuple[Any, tuple[tuple[str, str], ...]]]:
        matches = []
        for operation_name in service_model.operation_names:
            operation = service_model.operation_model(operation_name)
            if operation.http['method'] != method:
                continue
            request_uri = str(operation.http['requestUri'])
            if '?' not in request_uri:
                continue
            template_path, raw_literals = request_uri.split('?', 1)
            expects_key = '{Key+}' in template_path
            if expects_key != (target.key is not None):
                continue
            literals = tuple(
                _split_literal_query(item) for item in raw_literals.split('&')
            )
            if all(
                name in target.query
                and (value == '' or value in target.query.get(name, []))
                for name, value in literals
            ):
                matches.append((operation, literals))
        return matches

    def _choose_literal_operation(
        self,
        service_model: Any,
        method: str,
        target: _RequestTarget,
        matches: list[tuple[Any, tuple[tuple[str, str], ...]]],
    ) -> Any:
        max_literals = max(len(literals) for _, literals in matches)
        narrowed = [
            (operation, literals)
            for operation, literals in matches
            if len(literals) == max_literals
        ]
        scored = []
        for operation, literals in narrowed:
            score = self._required_query_match_score(operation, target)
            if score is not None:
                scored.append((operation, literals, score))
        if scored:
            top = max(score for _, _, score in scored)
            narrowed = [(o, lit) for o, lit, s in scored if s == top]
        if len(narrowed) == 1:
            return narrowed[0][0]
        first_literal = narrowed[0][1][0][0]
        preferred = _DUPLICATE_LITERAL_PREFERENCES.get((method, first_literal))
        if preferred is not None:
            return service_model.operation_model(preferred)
        names = ', '.join(operation.name for operation, _ in narrowed)
        raise WireBridgeError(
            f'ambiguous S3 request route for {method} {target.path}: {names}'
        )

    def _required_query_match_score(
        self, operation: Any, target: _RequestTarget
    ) -> int | None:
        input_shape = operation.input_shape
        if input_shape is None:
            return 0
        score = 0
        for member_name in input_shape.required_members:
            member_shape = input_shape.members[member_name]
            serialization = member_shape.serialization
            if serialization.get('location') != 'querystring':
                continue
            wire_name = str(serialization.get('name', member_name))
            if wire_name not in target.query:
                return None
            score += 1
        return score

    # -- request params -----------------------------------------------
    def _parse_params(
        self,
        operation_model: Any,
        request: RecordedHTTPRequest,
        target: _RequestTarget,
    ) -> dict[str, Any]:
        input_shape = operation_model.input_shape
        if input_shape is None:
            return {}
        body, trailers = decode_aws_chunked(
            request.body or b'', request.headers.get('content-encoding')
        )
        protocol = str(operation_model.service_model.resolved_protocol)
        params: dict[str, Any] = {}
        for member_name, member_shape in input_shape.members.items():
            serialization = member_shape.serialization
            location = serialization.get('location')
            wire_name = str(serialization.get('name', member_name))
            if location == 'uri':
                value = target.uri_values.get(wire_name)
            elif location == 'querystring':
                value = self._query_value(
                    target.query, wire_name, member_shape
                )
            elif location == 'header':
                value = request.headers.get(wire_name)
                if value is None:
                    value = trailers.get(wire_name.lower())
                if value is not None:
                    value = self._coerce_scalar(value, member_shape)
            elif location == 'headers':
                value = self._header_map(request, wire_name, member_shape)
            else:
                value = None
            if value is not None:
                params[member_name] = value

        if protocol in ('query', 'ec2'):
            form = parse_qs(
                body.decode('utf-8', errors='replace'), keep_blank_values=True
            )
            params.update(
                self._parse_query_structure(form, input_shape, protocol)
            )
        elif protocol in ('json', 'rest-json'):
            self._parse_json_body(params, body, input_shape)
        elif protocol == 'smithy-rpc-v2-cbor':
            if body:
                params.update(decode_cbor_shape(body, input_shape))
        else:
            payload_name = input_shape.serialization.get('payload')
            if payload_name is not None:
                payload_shape = input_shape.members[payload_name]
                if not body:
                    pass
                elif payload_shape.type_name == 'blob':
                    params[payload_name] = body
                elif payload_shape.type_name == 'string':
                    params[payload_name] = body.decode('utf-8', 'replace')
                elif body:
                    params[payload_name] = self._parse_xml_payload(
                        body, payload_shape
                    )
            elif body:
                parsed_body = self._parse_xml_payload(body, input_shape)
                if isinstance(parsed_body, Mapping):
                    params.update(parsed_body)
        self._normalize_params(params, request)
        return params

    def _parse_query_structure(
        self, form, shape, protocol, prefix: str = ''
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for member_name, member_shape in shape.members.items():
            wire_name = self._query_member_name(
                member_name, member_shape, protocol
            )
            member_prefix = f'{prefix}.{wire_name}' if prefix else wire_name
            value = self._parse_query_value(
                form, member_shape, member_prefix, protocol
            )
            if value is not None:
                result[member_name] = value
        return result

    def _parse_query_value(self, form, shape, prefix, protocol) -> Any:
        if shape.type_name == 'structure':
            value = self._parse_query_structure(form, shape, protocol, prefix)
            return value or None
        if shape.type_name == 'list':
            return self._parse_query_list(form, shape, prefix, protocol)
        if shape.type_name == 'map':
            return self._parse_query_map(form, shape, prefix, protocol)
        values = form.get(prefix)
        if values is None:
            return None
        return self._coerce_query_scalar(values[0], shape)

    def _parse_query_list(self, form, shape, prefix, protocol):
        if protocol == 'ec2':
            list_prefix = prefix
        elif shape.serialization.get('flattened'):
            member_name = shape.member.serialization.get('name')
            list_prefix = prefix
            if member_name is not None:
                list_prefix = '.'.join(
                    [*prefix.split('.')[:-1], str(member_name)]
                )
        else:
            member_name = shape.member.serialization.get('name', 'member')
            list_prefix = f'{prefix}.{member_name}'
        values: list[Any] = []
        index = 1
        while True:
            item = self._parse_query_value(
                form, shape.member, f'{list_prefix}.{index}', protocol
            )
            if item is None:
                break
            values.append(item)
            index += 1
        if values:
            return values
        if prefix in form and form[prefix] == ['']:
            return []
        return None

    def _parse_query_map(self, form, shape, prefix, protocol):
        entry_prefix = (
            prefix
            if shape.serialization.get('flattened')
            else f'{prefix}.entry'
        )
        key_name = self._query_member_name('key', shape.key, protocol)
        value_name = self._query_member_name('value', shape.value, protocol)
        result: dict[Any, Any] = {}
        index = 1
        while True:
            key = self._parse_query_value(
                form, shape.key, f'{entry_prefix}.{index}.{key_name}', protocol
            )
            value = self._parse_query_value(
                form,
                shape.value,
                f'{entry_prefix}.{index}.{value_name}',
                protocol,
            )
            if key is None or value is None:
                break
            result[key] = value
            index += 1
        return result or None

    def _query_member_name(self, default_name, shape, protocol) -> str:
        if protocol == 'ec2':
            query_name = shape.serialization.get('queryName')
            if query_name is not None:
                return str(query_name)
            serialized_name = shape.serialization.get('name')
            if serialized_name is not None:
                value = str(serialized_name)
                return f'{value[:1].upper()}{value[1:]}'
        return str(shape.serialization.get('name', default_name))

    def _coerce_query_scalar(self, value: str, shape: Any) -> Any:
        try:
            if shape.type_name in ('integer', 'long'):
                return int(value)
            if shape.type_name in ('double', 'float'):
                return Decimal(value)
            if shape.type_name == 'boolean':
                return value.lower() == 'true'
            if shape.type_name == 'blob':
                return base64.b64decode(value)
        except (ValueError, ArithmeticError, binascii.Error):
            return value
        return value

    def _parse_json_body(self, params, body, input_shape) -> None:
        payload_name = input_shape.serialization.get('payload')
        if payload_name is not None:
            payload_shape = input_shape.members[payload_name]
            if payload_shape.type_name in ('blob', 'string'):
                if body:
                    params[payload_name] = body
                return
        if not body:
            return
        try:
            parsed = json.loads(body, parse_float=Decimal)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WireBridgeError(
                f'invalid JSON body for {input_shape.name}: {error}'
            ) from error
        if payload_name is not None:
            params[payload_name] = self._parse_json_shape(
                parsed, input_shape.members[payload_name]
            )
            return
        value = self._parse_json_shape(parsed, input_shape)
        if isinstance(value, Mapping):
            params.update(value)

    def _parse_json_shape(self, value: Any, shape: Any) -> Any:
        if shape.type_name == 'structure' and not getattr(
            shape, 'is_document_type', False
        ):
            if not isinstance(value, Mapping):
                return value
            wire_members = {
                str(member.serialization.get('name', name)): (name, member)
                for name, member in shape.members.items()
            }
            result: dict[str, Any] = {}
            for wire_name, member_value in value.items():
                modeled = wire_members.get(str(wire_name))
                if modeled is None:
                    continue
                member_name, member_shape = modeled
                result[member_name] = self._parse_json_shape(
                    member_value, member_shape
                )
            return result
        if shape.type_name == 'list' and isinstance(value, list):
            return [
                self._parse_json_shape(item, shape.member) for item in value
            ]
        if shape.type_name == 'map' and isinstance(value, Mapping):
            return {
                key: self._parse_json_shape(item, shape.value)
                for key, item in value.items()
            }
        if shape.type_name == 'blob' and isinstance(value, str):
            try:
                return base64.b64decode(value)
            except (binascii.Error, ValueError):
                return value
        return value

    def _query_value(self, query, wire_name, shape) -> Any:
        values = query.get(wire_name)
        if values is None:
            return None
        if shape.type_name == 'list':
            return [self._coerce_scalar(v, shape.member) for v in values]
        return self._coerce_scalar(values[0], shape)

    def _header_map(self, request, prefix, shape):
        values: dict[str, Any] = {}
        lower_prefix = prefix.lower()
        for name, value in request.headers.items():
            if name.lower().startswith(lower_prefix):
                values[name[len(prefix) :]] = self._coerce_scalar(
                    value, shape.value
                )
        return values or None

    def _coerce_scalar(self, value: str, shape: Any) -> Any:
        try:
            if shape.type_name in ('integer', 'long'):
                return int(value)
            if shape.type_name in ('double', 'float'):
                return float(value)
            if shape.type_name == 'boolean':
                return value.lower() == 'true'
            if shape.type_name == 'timestamp':
                return self._parse_timestamp(value)
            if shape.type_name == 'blob':
                return base64.b64decode(value)
            if shape.type_name == 'list':
                return [
                    self._coerce_scalar(item.strip(), shape.member)
                    for item in value.split(',')
                ]
        except (ValueError, TypeError, binascii.Error):
            return value
        return value

    def _parse_timestamp(self, value: str) -> datetime:
        try:
            return botocore_utils.parse_timestamp(value)
        except (TypeError, ValueError):
            return parsedate_to_datetime(value)

    def _parse_xml_payload(self, body: bytes, shape: Any) -> Any:
        try:
            root = ElementTree.fromstring(body)
        except ElementTree.ParseError as error:
            raise WireBridgeError(
                f'invalid XML body for {shape.name}: {error}'
            ) from error
        return self._parse_xml_shape(root, shape)

    def _parse_xml_shape(self, element: Any, shape: Any) -> Any:
        if shape.type_name == 'structure':
            result: dict[str, Any] = {}
            children = list(element)
            for member_name, member_shape in shape.members.items():
                wire_name = str(
                    member_shape.serialization.get('name', member_name)
                )
                if member_shape.type_name == 'list':
                    value = self._parse_xml_list(
                        children, wire_name, member_shape
                    )
                else:
                    child = _find_xml_child(children, wire_name)
                    value = (
                        None
                        if child is None
                        else self._parse_xml_shape(child, member_shape)
                    )
                if value is not None:
                    result[member_name] = value
            return result
        if shape.type_name == 'list':
            return [
                self._parse_xml_shape(child, shape.member)
                for child in list(element)
            ]
        if shape.type_name == 'map':
            result_map: dict[Any, Any] = {}
            for entry in list(element):
                children = list(entry)
                key_el = _find_xml_child(children, 'key')
                value_el = _find_xml_child(children, 'value')
                if key_el is None or value_el is None:
                    continue
                result_map[self._parse_xml_shape(key_el, shape.key)] = (
                    self._parse_xml_shape(value_el, shape.value)
                )
            return result_map
        return self._coerce_scalar(element.text or '', shape)

    def _parse_xml_list(self, children, wire_name, shape):
        if shape.serialization.get('flattened'):
            matching = [c for c in children if _xml_name(c.tag) == wire_name]
        else:
            container = _find_xml_child(children, wire_name)
            if container is None:
                return None
            item_name = str(shape.member.serialization.get('name', 'member'))
            matching = [
                c for c in list(container) if _xml_name(c.tag) == item_name
            ]
        return [self._parse_xml_shape(c, shape.member) for c in matching]

    def _normalize_params(self, params, request) -> None:
        copy_source = params.get('CopySource')
        if isinstance(copy_source, str):
            params['CopySource'] = _parse_copy_source(copy_source)
        for member_name in _SSE_KEY_MEMBERS:
            value = params.get(member_name)
            if isinstance(value, str):
                params[member_name] = _decode_sse_key(value)
        for member_name in _SSE_MD5_MEMBERS:
            params.pop(member_name, None)
        content_encoding = params.get('ContentEncoding')
        if isinstance(content_encoding, str):
            encodings = [
                value.strip()
                for value in content_encoding.split(',')
                if value.strip() != 'aws-chunked'
            ]
            if encodings:
                params['ContentEncoding'] = ','.join(encodings)
            else:
                params.pop('ContentEncoding')
        decoded_length = request.headers.get('x-amz-decoded-content-length')
        if decoded_length is not None and 'ContentLength' in params:
            params['ContentLength'] = int(decoded_length)

    # -- response side ------------------------------------------------
    def serialize_parsed_response(
        self,
        operation_model: Any,
        parsed_response: Mapping[str, Any] | None,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
        request: RecordedHTTPRequest | None = None,
    ) -> HTTPResponse:
        """Encode a parsed (botocore-shaped) response for the wire.

        A response with ``Error.Code`` becomes that protocol's error
        response (status 400 unless ``status_code``).
        """
        response = dict(parsed_response or {})
        response.pop('ResponseMetadata', None)
        error = response.get('Error')
        if isinstance(error, Mapping) and 'Code' in error:
            extra = {k: v for k, v in response.items() if k != 'Error'}
            return self.error_response(
                operation_model,
                error,
                status_code or 400,
                headers,
                extra_fields=extra,
            )
        if operation_model.has_event_stream_output:
            raise WireUnsupported(
                f'{operation_model.name}: event-stream responses are a '
                'harness gap'
            )
        status_from_member = self._pop_status_code_member(
            operation_model, response
        )
        serialized_headers, body = self._serialize_output(
            operation_model, response
        )
        if headers is not None:
            serialized_headers.update(
                {str(name): str(value) for name, value in headers.items()}
            )
        status = (
            status_code
            or status_from_member
            or int(operation_model.http.get('responseCode', 200))
        )
        return self._fix_response(
            operation_model.name, status, serialized_headers, body, request
        )

    @staticmethod
    def _pop_status_code_member(operation_model, response) -> int | None:
        output_shape = operation_model.output_shape
        if output_shape is None:
            return None
        for name, member in output_shape.members.items():
            if member.serialization.get('location') == 'statusCode':
                value = response.pop(name, None)
                if isinstance(value, int) and 100 <= value <= 599:
                    return value
        return None

    def _serialize_output(
        self, operation_model: Any, parsed_response: dict[str, Any]
    ) -> tuple[dict[str, str], bytes]:
        protocol = str(operation_model.service_model.resolved_protocol)
        if operation_model.output_shape is None:
            if protocol == 'smithy-rpc-v2-cbor':
                return {'smithy-protocol': 'rpc-v2-cbor'}, b''
            return {}, b''
        if protocol in ('query', 'ec2'):
            return self._serialize_query_output(
                operation_model, parsed_response
            )
        if protocol == 'json':
            return self._serialize_json_output(
                operation_model, parsed_response
            )
        if protocol == 'smithy-rpc-v2-cbor':
            return self._serialize_cbor_output(
                operation_model, parsed_response
            )
        return self._serialize_rest_output(
            operation_model, parsed_response, protocol
        )

    def _serialize_rest_output(
        self, operation_model, parsed_response, protocol
    ):
        serialization_model = copy.deepcopy(operation_model)
        output_shape = serialization_model.output_shape
        _fold_structured_payload(output_shape, parsed_response)
        endpoint = serialization_model.endpoint
        if endpoint is not None:
            endpoint.clear()
        serialization_model.input_shape = output_shape
        serialization_model.http['requestUri'] = '/'
        service_name = str(operation_model.service_model.service_name)
        payload_name = output_shape.serialization.get('payload')
        if protocol == 'rest-xml':
            root_name = self._xml_root_name(
                operation_model, output_shape, payload_name
            )
            output_shape.serialization['name'] = root_name
            namespace = _XML_NAMESPACES.get(service_name) or (
                operation_model.metadata.get('xmlNamespace')
            )
            if isinstance(namespace, str):
                namespace = {'uri': namespace}
            if namespace is not None:
                output_shape.serialization.setdefault(
                    'xmlNamespace', namespace
                )
            if payload_name is not None:
                payload_shape = output_shape.members[payload_name]
                payload_shape.serialization.setdefault('name', root_name)
                if namespace is not None:
                    payload_shape.serialization.setdefault(
                        'xmlNamespace', namespace
                    )
        serializer = botocore_serialize.create_serializer(
            protocol_name=protocol, include_validation=False
        )
        serialized = serializer.serialize_to_request(
            parsed_response, serialization_model
        )
        headers = {
            str(name): str(value)
            for name, value in serialized['headers'].items()
            if name.lower() not in ('x-amz-content-sha256',)
        }
        return headers, _body_bytes(serialized['body'])

    @staticmethod
    def _xml_root_name(operation_model, output_shape, payload_name) -> str:
        if operation_model.service_model.service_name == 's3':
            name = _S3_OUTPUT_ROOT_NAMES.get(operation_model.name)
            if name is not None:
                return name
        if payload_name is not None:
            payload_shape = output_shape.members[payload_name]
            for candidate in (
                payload_shape.serialization.get('name'),
                getattr(payload_shape, 'name', None),
            ):
                if candidate:
                    return str(candidate)
        return f'{operation_model.name}Result'

    def _serialize_json_output(self, operation_model, parsed_response):
        output_shape = operation_model.output_shape
        value = self._json_wire_value(parsed_response, output_shape)
        json_version = str(operation_model.metadata.get('jsonVersion', '1.1'))
        return (
            {'Content-Type': f'application/x-amz-json-{json_version}'},
            json.dumps(value, separators=(',', ':')).encode(),
        )

    def _serialize_cbor_output(self, operation_model, parsed_response):
        serializer = botocore_serialize.RpcV2CBORSerializer()
        body = serializer._serialize_body_params(
            parsed_response, operation_model.output_shape
        )
        return (
            {
                'smithy-protocol': 'rpc-v2-cbor',
                'Content-Type': 'application/cbor',
            },
            bytes(body),
        )

    def _json_wire_value(self, value: Any, shape: Any) -> Any:
        if shape.type_name == 'structure' and isinstance(value, Mapping):
            result: dict[str, Any] = {}
            for member_name, member_value in value.items():
                member_shape = shape.members.get(member_name)
                if member_shape is None:
                    result[str(member_name)] = _json_scalar(member_value)
                    continue
                wire_name = str(
                    member_shape.serialization.get('name', member_name)
                )
                result[wire_name] = self._json_wire_value(
                    member_value, member_shape
                )
            return result
        if shape.type_name == 'list' and isinstance(value, list):
            return [
                self._json_wire_value(item, shape.member) for item in value
            ]
        if shape.type_name == 'map' and isinstance(value, Mapping):
            return {
                str(key): self._json_wire_value(item, shape.value)
                for key, item in value.items()
            }
        if shape.type_name == 'blob':
            if isinstance(value, str):
                return value
            return base64.b64encode(bytes(value)).decode()
        if shape.type_name == 'timestamp' and isinstance(value, datetime):
            return _epoch(value)
        return _json_scalar(value)

    def _serialize_query_output(self, operation_model, parsed_response):
        output_shape = operation_model.output_shape
        attributes: dict[str, str] = {}
        namespace = operation_model.metadata.get('xmlNamespace')
        if isinstance(namespace, str):
            attributes['xmlns'] = namespace
        root = ElementTree.Element(
            f'{operation_model.name}Response', attributes
        )
        wrapper_name = output_shape.serialization.get('resultWrapper')
        result = (
            ElementTree.SubElement(root, str(wrapper_name))
            if wrapper_name is not None
            else root
        )
        protocol = operation_model.service_model.resolved_protocol
        for member_name, member_shape in output_shape.members.items():
            value = parsed_response.get(member_name)
            if value is None:
                continue
            wire_name = self._query_member_name(
                member_name, member_shape, 'query'
            )
            if protocol == 'ec2':
                wire_name = str(
                    member_shape.serialization.get('name', member_name)
                )
            self._append_xml_value(result, wire_name, member_shape, value)
        if protocol == 'query':
            metadata = ElementTree.SubElement(root, 'ResponseMetadata')
            ElementTree.SubElement(metadata, 'RequestId').text = 'adversarial'
        else:
            ElementTree.SubElement(root, 'requestId').text = 'adversarial'
        return (
            {'Content-Type': 'text/xml'},
            ElementTree.tostring(root, encoding='utf-8'),
        )

    def _append_xml_value(self, parent, wire_name, shape, value) -> None:
        if shape.type_name == 'list':
            items = value if isinstance(value, list | tuple) else [value]
            item_name = str(shape.member.serialization.get('name', 'member'))
            if shape.serialization.get('flattened'):
                for item in items:
                    self._append_xml_value(
                        parent, item_name or wire_name, shape.member, item
                    )
                return
            container = ElementTree.SubElement(parent, wire_name)
            for item in items:
                self._append_xml_value(
                    container, item_name, shape.member, item
                )
            return
        if shape.type_name == 'map':
            flattened = shape.serialization.get('flattened')
            container = (
                parent
                if flattened
                else ElementTree.SubElement(parent, wire_name)
            )
            entry_name = wire_name if flattened else 'entry'
            key_name = str(shape.key.serialization.get('name', 'key'))
            value_name = str(shape.value.serialization.get('name', 'value'))
            for key, item in value.items():
                entry = ElementTree.SubElement(container, entry_name)
                self._append_xml_value(entry, key_name, shape.key, key)
                self._append_xml_value(entry, value_name, shape.value, item)
            return
        element = ElementTree.SubElement(parent, wire_name)
        if shape.type_name == 'structure':
            if not isinstance(value, Mapping):
                element.text = str(value)
                return
            for member_name, member_shape in shape.members.items():
                if member_name not in value:
                    continue
                member_wire_name = str(
                    member_shape.serialization.get('name', member_name)
                )
                self._append_xml_value(
                    element, member_wire_name, member_shape, value[member_name]
                )
            return
        element.text = _xml_scalar(value, shape)

    def _fix_response(self, operation_name, status, headers, body, request):
        byte_range = request.headers.get('range') if request else None
        if (
            operation_name == 'GetObject'
            and byte_range is not None
            and 200 <= status < 300
        ):
            status = 206
            start, end = _parse_range(byte_range, len(body))
            total = max(len(body), end + 1)
            headers['Content-Range'] = f'bytes {start}-{end}/{total}'
        if not (
            operation_name in ('HeadBucket', 'HeadObject')
            and 'Content-Length' in headers
        ):
            headers['Content-Length'] = str(len(body))
        headers.setdefault('x-amzn-requestid', 'adversarial-request')
        return HTTPResponse.raw(body, status=status, headers=headers)

    def error_response(
        self,
        operation_model: Any,
        error: Mapping[str, Any],
        status: int = 400,
        headers: Mapping[str, str] | None = None,
        *,
        extra_fields: Mapping[str, Any] | None = None,
    ) -> HTTPResponse:
        """The protocol's error response for ``error`` (Code, Message).

        ``extra_fields`` are modeled error-shape members, serialized next
        to the code in the body.
        """
        protocol = str(operation_model.service_model.resolved_protocol)
        extra = {k: _json_scalar(v) for k, v in (extra_fields or {}).items()}
        code = str(error['Code'])
        message = str(error.get('Message', ''))
        response_headers: dict[str, str] = {}
        if protocol in ('json', 'rest-json'):
            body_obj = {'__type': code, 'message': message, **extra}
            body = json.dumps(body_obj).encode()
            json_version = operation_model.metadata.get('jsonVersion', '1.1')
            content_type = (
                'application/json'
                if protocol == 'rest-json'
                else f'application/x-amz-json-{json_version}'
            )
            response_headers = {
                'Content-Type': content_type,
                'x-amzn-errortype': code,
            }
        elif protocol == 'smithy-rpc-v2-cbor':
            body = encode_cbor({'__type': code, 'message': message, **extra})
            response_headers = {
                'Content-Type': 'application/cbor',
                'smithy-protocol': 'rpc-v2-cbor',
            }
        elif protocol in ('query', 'ec2'):
            body = self._query_error_body(operation_model, error, extra)
            response_headers = {'Content-Type': 'text/xml'}
        else:
            body = self._rest_xml_error_body(operation_model, error, extra)
            response_headers = {'Content-Type': 'application/xml'}
        response_headers['x-amzn-requestid'] = 'adversarial-request'
        if headers is not None:
            response_headers.update(
                {str(name): str(value) for name, value in headers.items()}
            )
        response_headers['Content-Length'] = str(len(body))
        return HTTPResponse.raw(body, status=status, headers=response_headers)

    def _query_error_body(self, operation_model, error, extra) -> bytes:
        protocol = operation_model.service_model.resolved_protocol
        if protocol == 'ec2':
            root = ElementTree.Element('Response')
            errors = ElementTree.SubElement(root, 'Errors')
            error_element = ElementTree.SubElement(errors, 'Error')
            for name in ('Code', 'Message'):
                value = error.get(name)
                if value is not None:
                    ElementTree.SubElement(error_element, name).text = str(
                        value
                    )
            ElementTree.SubElement(root, 'RequestID').text = 'adversarial'
            return ElementTree.tostring(root, encoding='utf-8')
        attributes: dict[str, str] = {}
        namespace = operation_model.metadata.get('xmlNamespace')
        if isinstance(namespace, str):
            attributes['xmlns'] = namespace
        root = ElementTree.Element('ErrorResponse', attributes)
        error_element = ElementTree.SubElement(root, 'Error')
        for name in ('Type', 'Code', 'Message'):
            value = error.get(name)
            if value is None and name == 'Type':
                value = 'Sender'
            if value is not None:
                ElementTree.SubElement(error_element, name).text = str(value)
        for name, value in extra.items():
            ElementTree.SubElement(error_element, name).text = str(value)
        ElementTree.SubElement(root, 'RequestId').text = str(
            error.get('RequestId', 'adversarial')
        )
        return ElementTree.tostring(root, encoding='utf-8')

    def _rest_xml_error_body(self, operation_model, error, extra) -> bytes:
        fields = [
            (name, error.get(name))
            for name in (
                'Code',
                'Message',
                'BucketName',
                'Key',
                'RequestId',
                'HostId',
            )
        ]
        fields.extend(extra.items())
        inner = ''.join(
            f'<{name}>{escape(str(value))}</{name}>'
            for name, value in fields
            if value is not None
        )
        if operation_model.service_model.service_name == 's3':
            return f'<Error>{inner}</Error>'.encode()
        return (
            f'<ErrorResponse><Error><Type>Sender</Type>{inner}</Error>'
            '<RequestId>adversarial</RequestId></ErrorResponse>'
        ).encode()


# -- helpers ----------------------------------------------------------
def _match_uri_template(template: str, raw_path: str) -> dict[str, str] | None:
    pattern = ''
    position = 0
    names: list[str] = []
    for match in _LABEL.finditer(template):
        pattern += re.escape(template[position : match.start()])
        label = match.group(1)
        greedy = label.endswith('+')
        name = label.removesuffix('+')
        group = f'g{len(names)}'
        names.append(name)
        pattern += f'(?P<{group}>.+)' if greedy else f'(?P<{group}>[^/]+)'
        position = match.end()
    pattern += re.escape(template[position:])
    path = raw_path
    if pattern.endswith('/') and not path.endswith('/'):
        path += '/'
    found = re.fullmatch(pattern, path)
    if found is None and path != '/' and path.endswith('/'):
        found = re.fullmatch(pattern, path.rstrip('/'))
    if found is None:
        return None
    return {
        name: unquote(found.group(f'g{index}'))
        for index, name in enumerate(names)
    }


def _split_literal_query(value: str) -> tuple[str, str]:
    name, separator, literal = value.partition('=')
    return name, literal if separator else ''


def _find_xml_child(children, name):
    return next((c for c in children if _xml_name(c.tag) == name), None)


def _xml_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _parse_copy_source(value: str) -> dict[str, str]:
    encoded_path, query_separator, encoded_query = value.lstrip('/').partition(
        '?'
    )
    decoded_path = unquote(encoded_path)
    access_point = _ACCESS_POINT_COPY_SOURCE.fullmatch(decoded_path)
    if access_point is not None:
        result = {'Bucket': access_point['bucket'], 'Key': access_point['key']}
    else:
        bucket, path_separator, key = encoded_path.partition('/')
        result = {
            'Bucket': unquote(bucket),
            'Key': unquote(key) if path_separator else '',
        }
    if query_separator:
        version_ids = parse_qs(encoded_query).get('versionId')
        if version_ids:
            result['VersionId'] = version_ids[0]
    return result


def _decode_sse_key(value: str) -> str | bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return value
    try:
        return decoded.decode('utf-8')
    except UnicodeDecodeError:
        return decoded


def _fold_structured_payload(output_shape, parsed_response) -> None:
    payload_name = output_shape.serialization.get('payload')
    if payload_name is None:
        return
    payload_shape = output_shape.members[payload_name]
    if payload_shape.type_name != 'structure':
        return
    top_level = output_shape.members.keys() - {payload_name}
    payload_members = payload_shape.members.keys() - top_level
    flat = payload_members & parsed_response.keys()
    if not flat:
        return
    existing = parsed_response.get(payload_name)
    if existing is None:
        payload: dict[str, Any] = {}
    elif isinstance(existing, Mapping):
        payload = dict(existing)
    else:
        raise WireBridgeError(
            f'invalid structured payload for {payload_name}: '
            f'{type(existing).__name__}'
        )
    for member_name in flat:
        payload[member_name] = parsed_response.pop(member_name)
    parsed_response[payload_name] = payload


def _body_bytes(body: Any) -> bytes:
    if body is None:
        return b''
    if isinstance(body, bytes):
        return body
    if isinstance(body, bytearray | memoryview):
        return bytes(body)
    if isinstance(body, str):
        return body.encode()
    if isinstance(body, io.BytesIO):
        return body.getvalue()
    read = getattr(body, 'read', None)
    if callable(read):
        value = read()
        return value.encode() if isinstance(value, str) else bytes(value)
    return bytes(body)


def _parse_range(value: str, body_length: int) -> tuple[int, int]:
    prefix, separator, range_value = value.partition('=')
    if prefix.lower() != 'bytes' or not separator:
        raise WireBridgeError(f'unsupported Range header: {value}')
    start_text, separator, end_text = range_value.partition('-')
    if not separator or not start_text:
        raise WireBridgeError(f'unsupported Range header: {value}')
    start = int(start_text)
    end = int(end_text) if end_text else start + body_length - 1
    return start, end


def _epoch(value: datetime) -> float | int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    stamp = value.timestamp()
    return int(stamp) if stamp == int(stamp) else stamp


def _json_scalar(value: Any) -> Any:
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, datetime):
        return _epoch(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode()
    if isinstance(value, Mapping):
        return {str(k): _json_scalar(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_json_scalar(item) for item in value]
    return value


def _xml_scalar(value: Any, shape: Any) -> str:
    if shape.type_name == 'boolean':
        return 'true' if value else 'false'
    if shape.type_name == 'blob':
        raw = value.encode() if isinstance(value, str) else bytes(value)
        return base64.b64encode(raw).decode()
    if shape.type_name == 'timestamp' and isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    return str(value)


def decode_aws_chunked(
    body: bytes, content_encoding: str | None
) -> tuple[bytes, dict[str, str]]:
    if content_encoding is None or 'aws-chunked' not in content_encoding:
        return body, {}
    decoded = bytearray()
    trailers: dict[str, str] = {}
    offset = 0
    while offset < len(body):
        match = _CHUNK_HEADER.match(body[offset:])
        if match is None:
            raise WireBridgeError('invalid aws-chunked request body')
        size = int(match.group(1), 16)
        offset += match.end()
        if size == 0:
            trailer_end = body.find(b'\r\n\r\n', offset)
            raw = (
                body[offset:]
                if trailer_end == -1
                else body[offset:trailer_end]
            )
            for line in raw.split(b'\r\n'):
                name, separator, value = line.partition(b':')
                if separator:
                    trailers[name.decode().lower()] = value.decode().strip()
            break
        end = offset + size
        if end + 2 > len(body) or body[end : end + 2] != b'\r\n':
            raise WireBridgeError('truncated aws-chunked request body')
        decoded.extend(body[offset:end])
        offset = end + 2
    return bytes(decoded), trailers


# -- CBOR -------------------------------------------------------------
def decode_cbor(body: bytes) -> Any:
    """Decode one CBOR data item with botocore's own decoder."""
    parser = RpcV2CBORParser()
    stream = parser.get_peekable_stream_from_bytes(body)
    return parser.parse_data_item(stream)


def decode_cbor_shape(body: bytes, shape: Any) -> dict[str, Any]:
    """Decode a CBOR body into params of ``shape`` (botocore's parser)."""
    parser = RpcV2CBORParser()
    value = decode_cbor(body)
    if not isinstance(value, Mapping):
        raise WireBridgeError(f'CBOR body for {shape.name} is not a map')
    return parser._parse_shape(shape, value)


def encode_cbor(value: Any) -> bytes:
    """Encode a plain Python value as CBOR (RFC 8949, definite lengths).

    Used for error bodies and hand-built adversarial payloads; modeled
    outputs go through ``RpcV2CBORSerializer`` instead.
    """
    out = bytearray()
    _cbor_item(out, value)
    return bytes(out)


def _cbor_head(out: bytearray, major: int, length: int) -> None:
    if length < 24:
        out.append((major << 5) | length)
    elif length < 0x100:
        out += bytes([(major << 5) | 24, length])
    elif length < 0x10000:
        out.append((major << 5) | 25)
        out += length.to_bytes(2, 'big')
    elif length < 0x100000000:
        out.append((major << 5) | 26)
        out += length.to_bytes(4, 'big')
    else:
        out.append((major << 5) | 27)
        out += length.to_bytes(8, 'big')


def _cbor_item(out: bytearray, value: Any) -> None:
    if value is None:
        out.append(0xF6)
    elif value is True:
        out.append(0xF5)
    elif value is False:
        out.append(0xF4)
    elif isinstance(value, int):
        if value >= 0:
            _cbor_head(out, 0, value)
        else:
            _cbor_head(out, 1, -1 - value)
    elif isinstance(value, float | Decimal):
        out.append(0xFB)
        out += struct.pack('>d', float(value))
    elif isinstance(value, bytes | bytearray | memoryview):
        raw = bytes(value)
        _cbor_head(out, 2, len(raw))
        out += raw
    elif isinstance(value, str):
        raw = value.encode('utf-8', 'surrogatepass')
        _cbor_head(out, 3, len(raw))
        out += raw
    elif isinstance(value, datetime):
        out.append(0xC1)
        _cbor_item(out, float(_epoch(value)))
    elif isinstance(value, list | tuple):
        _cbor_head(out, 4, len(value))
        for item in value:
            _cbor_item(out, item)
    elif isinstance(value, Mapping):
        _cbor_head(out, 5, len(value))
        for key, item in value.items():
            _cbor_item(out, key)
            _cbor_item(out, item)
    else:
        raise TypeError(f'cannot CBOR-encode {type(value).__name__}')
