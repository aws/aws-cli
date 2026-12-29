"""Additional tests for request serialization.

While there are compliance tests in tests/unit/protocols where
the majority of the request serialization/response parsing is tested,
this test module contains additional tests that go above and beyond the
spec.  This can happen for a number of reasons:

* We are testing python specific behavior that doesn't make sense as a
  compliance test.
* We are testing behavior that is not strictly part of the spec.  These
  may result in a a coverage gap that would otherwise be untested.

"""

import base64
import datetime
import decimal
import io
import json
import struct

import dateutil.tz
from botocore import serialize
from botocore.exceptions import ParamValidationError
from botocore.model import ServiceModel
from botocore.serialize import SERIALIZERS

from tests import unittest


class BaseModelWithBlob(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'query', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Blob': {'shape': 'BlobType'},
                    },
                },
                'BlobType': {
                    'type': 'blob',
                },
            },
        }

    def serialize_to_request(self, input_params):
        service_model = ServiceModel(self.model)
        request_serializer = serialize.create_serializer(
            service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, service_model.operation_model('TestOperation')
        )

    def assert_serialized_blob_equals(self, request, blob_bytes):
        # This method handles all the details of the base64 decoding.
        encoded = base64.b64encode(blob_bytes)
        # Now the serializers actually have the base64 encoded contents
        # as str types so we need to decode back.  We know that this is
        # ascii so it's safe to use the ascii encoding.
        expected = encoded.decode('ascii')
        self.assertEqual(request['body']['Blob'], expected)


class TestBinaryTypes(BaseModelWithBlob):
    def test_blob_accepts_bytes_type(self):
        body = b'bytes body'
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assert_serialized_blob_equals(request, blob_bytes=body)

    def test_blob_accepts_str_type(self):
        body = 'ascii text'
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assert_serialized_blob_equals(
            request, blob_bytes=body.encode('ascii')
        )

    def test_blob_handles_unicode_chars(self):
        body = '\u2713'
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assert_serialized_blob_equals(
            request, blob_bytes=body.encode('utf-8')
        )


class TestBinaryTypesJSON(BaseModelWithBlob):
    def setUp(self):
        super().setUp()
        self.model['metadata'] = {
            'protocol': 'json',
            'apiVersion': '2014-01-01',
            'jsonVersion': '1.1',
            'targetPrefix': 'foo',
        }

    def test_blob_accepts_bytes_type(self):
        body = b'bytes body'
        request = self.serialize_to_request(input_params={'Blob': body})
        serialized_blob = json.loads(request['body'].decode('utf-8'))['Blob']
        self.assertEqual(
            base64.b64encode(body).decode('ascii'), serialized_blob
        )


class TestBinaryTypesWithRestXML(BaseModelWithBlob):
    def setUp(self):
        super().setUp()
        self.model['metadata'] = {
            'protocol': 'rest-xml',
            'apiVersion': '2014-01-01',
        }
        self.model['operations']['TestOperation']['input'] = {
            'shape': 'InputShape',
            'locationName': 'OperationRequest',
            'payload': 'Blob',
        }

    def test_blob_serialization_with_file_like_object(self):
        body = io.BytesIO(b'foobar')
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assertEqual(request['body'], body)

    def test_blob_serialization_when_payload_is_unicode(self):
        # When the body is a text type, we should encode the
        # text to bytes.
        body = '\u2713'
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assertEqual(request['body'], body.encode('utf-8'))

    def test_blob_serialization_when_payload_is_bytes(self):
        body = b'bytes body'
        request = self.serialize_to_request(input_params={'Blob': body})
        self.assertEqual(request['body'], body)


class TestTimestampHeadersWithRestXML(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'rest-xml', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'TimestampHeader': {
                            'shape': 'TimestampType',
                            'location': 'header',
                            'locationName': 'x-timestamp',
                        },
                    },
                },
                'TimestampType': {
                    'type': 'timestamp',
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_accepts_datetime_object(self):
        request = self.serialize_to_request(
            {
                'TimestampHeader': datetime.datetime(
                    2014, 1, 1, 12, 12, 12, tzinfo=dateutil.tz.tzutc()
                )
            }
        )
        self.assertEqual(
            request['headers']['x-timestamp'], 'Wed, 01 Jan 2014 12:12:12 GMT'
        )

    def test_accepts_iso_8601_format(self):
        request = self.serialize_to_request(
            {'TimestampHeader': '2014-01-01T12:12:12+00:00'}
        )
        self.assertEqual(
            request['headers']['x-timestamp'], 'Wed, 01 Jan 2014 12:12:12 GMT'
        )

    def test_accepts_iso_8601_format_non_utc(self):
        request = self.serialize_to_request(
            {'TimestampHeader': '2014-01-01T07:12:12-05:00'}
        )
        self.assertEqual(
            request['headers']['x-timestamp'], 'Wed, 01 Jan 2014 12:12:12 GMT'
        )

    def test_accepts_rfc_822_format(self):
        request = self.serialize_to_request(
            {'TimestampHeader': 'Wed, 01 Jan 2014 12:12:12 GMT'}
        )
        self.assertEqual(
            request['headers']['x-timestamp'], 'Wed, 01 Jan 2014 12:12:12 GMT'
        )

    def test_accepts_unix_timestamp_integer(self):
        request = self.serialize_to_request({'TimestampHeader': 1388578332})
        self.assertEqual(
            request['headers']['x-timestamp'], 'Wed, 01 Jan 2014 12:12:12 GMT'
        )


class TestTimestamps(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'query', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Timestamp': {'shape': 'TimestampType'},
                    },
                },
                'TimestampType': {
                    'type': 'timestamp',
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_accepts_datetime_object(self):
        request = self.serialize_to_request(
            {
                'Timestamp': datetime.datetime(
                    2014, 1, 1, 12, 12, 12, tzinfo=dateutil.tz.tzutc()
                )
            }
        )
        self.assertEqual(request['body']['Timestamp'], '2014-01-01T12:12:12Z')

    def test_accepts_naive_datetime_object(self):
        request = self.serialize_to_request(
            {'Timestamp': datetime.datetime(2014, 1, 1, 12, 12, 12)}
        )
        self.assertEqual(request['body']['Timestamp'], '2014-01-01T12:12:12Z')

    def test_accepts_iso_8601_format(self):
        request = self.serialize_to_request(
            {'Timestamp': '2014-01-01T12:12:12Z'}
        )
        self.assertEqual(request['body']['Timestamp'], '2014-01-01T12:12:12Z')

    def test_accepts_timestamp_without_tz_info(self):
        # If a timezone/utc is not specified, assume they meant
        # UTC.  This is also the previous behavior from older versions
        # of botocore so we want to make sure we preserve this behavior.
        request = self.serialize_to_request(
            {'Timestamp': '2014-01-01T12:12:12'}
        )
        self.assertEqual(request['body']['Timestamp'], '2014-01-01T12:12:12Z')

    def test_microsecond_timestamp_without_tz_info(self):
        request = self.serialize_to_request(
            {'Timestamp': '2014-01-01T12:12:12.123456'}
        )
        self.assertEqual(
            request['body']['Timestamp'], '2014-01-01T12:12:12.123456Z'
        )


class TestJSONTimestampSerialization(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {
                'protocol': 'json',
                'apiVersion': '2014-01-01',
                'jsonVersion': '1.1',
                'targetPrefix': 'foo',
            },
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Timestamp': {'shape': 'TimestampType'},
                    },
                },
                'TimestampType': {
                    'type': 'timestamp',
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_accepts_iso_8601_format(self):
        body = json.loads(
            self.serialize_to_request({'Timestamp': '1970-01-01T00:00:00'})[
                'body'
            ].decode('utf-8')
        )
        self.assertEqual(body['Timestamp'], 0)

    def test_accepts_epoch(self):
        body = json.loads(
            self.serialize_to_request({'Timestamp': '0'})['body'].decode(
                'utf-8'
            )
        )
        self.assertEqual(body['Timestamp'], 0)
        # Can also be an integer 0.
        body = json.loads(
            self.serialize_to_request({'Timestamp': 0})['body'].decode('utf-8')
        )
        self.assertEqual(body['Timestamp'], 0)

    def test_accepts_partial_iso_format(self):
        body = json.loads(
            self.serialize_to_request({'Timestamp': '1970-01-01'})[
                'body'
            ].decode('utf-8')
        )
        self.assertEqual(body['Timestamp'], 0)


class TestJSONFloatSerialization(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {
                'protocol': 'json',
                'apiVersion': '2014-01-01',
                'jsonVersion': '1.1',
                'targetPrefix': 'foo',
            },
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Double': {'shape': 'DoubleType'},
                        'Float': {'shape': 'FloatType'},
                    },
                },
                'DoubleType': {
                    'type': 'double',
                },
                'FloatType': {
                    'type': 'float',
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_accepts_decimal_with_precision_above_floats(self):
        float_string = '0.12345678901234567890'
        float_as_float = float(
            float_string
        )  # This has less precision; it will be lost on serialization
        float_as_decimal = decimal.Decimal(float_string)
        body = json.loads(
            self.serialize_to_request({'Float': float_as_decimal})[
                'body'
            ].decode('utf-8')
        )
        self.assertEqual(decimal.Decimal(body['Float']), float_as_float)

    def test_accepts_decimal_with_precision_above_doubles(self):
        double_string = '0.12345678901234567890'
        double_as_float = float(
            double_string
        )  # This has less precision; it will be lost on serialization
        double_as_decimal = decimal.Decimal(double_string)
        body = json.loads(
            self.serialize_to_request({'Double': double_as_decimal})[
                'body'
            ].decode('utf-8')
        )
        self.assertEqual(decimal.Decimal(body['Double']), double_as_float)


class TestInstanceCreation(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'query', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Timestamp': {'shape': 'StringTestType'},
                    },
                },
                'StringTestType': {'type': 'string', 'min': 15},
            },
        }
        self.service_model = ServiceModel(self.model)

    def assert_serialize_valid_parameter(self, request_serializer):
        valid_string = 'valid_string_with_min_15_chars'
        request = request_serializer.serialize_to_request(
            {'Timestamp': valid_string},
            self.service_model.operation_model('TestOperation'),
        )

        self.assertEqual(request['body']['Timestamp'], valid_string)

    def assert_serialize_invalid_parameter(self, request_serializer):
        invalid_string = 'short string'
        request = request_serializer.serialize_to_request(
            {'Timestamp': invalid_string},
            self.service_model.operation_model('TestOperation'),
        )

        self.assertEqual(request['body']['Timestamp'], invalid_string)

    def test_instantiate_without_validation(self):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol'], False
        )

        try:
            self.assert_serialize_valid_parameter(request_serializer)
        except ParamValidationError:
            self.fail(
                "Shouldn't fail serializing valid parameter without validation".format()
            )

        try:
            self.assert_serialize_invalid_parameter(request_serializer)
        except ParamValidationError:
            self.fail(
                "Shouldn't fail serializing invalid parameter without validation".format()
            )

    def test_instantiate_with_validation(self):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol'], True
        )
        try:
            self.assert_serialize_valid_parameter(request_serializer)
        except ParamValidationError:
            self.fail(
                "Shouldn't fail serializing valid parameter with validation".format()
            )

        with self.assertRaises(ParamValidationError):
            self.assert_serialize_invalid_parameter(request_serializer)


class TestHeaderSerialization(BaseModelWithBlob):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'rest-xml', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'ContentLength': {
                            'shape': 'Integer',
                            'location': 'header',
                            'locationName': 'Content-Length',
                        },
                    },
                },
                'Integer': {'type': 'integer'},
            },
        }
        self.service_model = ServiceModel(self.model)

    def test_always_serialized_as_str(self):
        request = self.serialize_to_request({'ContentLength': 100})
        self.assertEqual(request['headers']['Content-Length'], '100')


class TestRestXMLUnicodeSerialization(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'rest-xml', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Foo': {'shape': 'FooShape', 'locationName': 'Foo'},
                    },
                    'payload': 'Foo',
                },
                'FooShape': {
                    'type': 'list',
                    'member': {'shape': 'StringShape'},
                },
                'StringShape': {
                    'type': 'string',
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_restxml_serializes_unicode(self):
        params = {'Foo': ['\u65e5\u672c\u8a9e\u3067\u304a\uff4b']}
        try:
            self.serialize_to_request(params)
        except UnicodeEncodeError:
            self.fail("RestXML serializer failed to serialize unicode text.")


class TestTimestampPrecision(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {'protocol': 'query', 'apiVersion': '2014-01-01'},
            'documentation': '',
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'http': {
                        'method': 'POST',
                        'requestUri': '/',
                    },
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'UnixTimestamp': {'shape': 'UnixTimestampType'},
                        'IsoTimestamp': {'shape': 'IsoTimestampType'},
                        'Rfc822Timestamp': {'shape': 'Rfc822TimestampType'},
                    },
                },
                'IsoTimestampType': {
                    'type': 'timestamp',
                    "timestampFormat": "iso8601",
                },
                'UnixTimestampType': {
                    'type': 'timestamp',
                    "timestampFormat": "unixTimestamp",
                },
                'Rfc822TimestampType': {
                    'type': 'timestamp',
                    "timestampFormat": "rfc822",
                },
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_to_request(self, input_params):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        return request_serializer.serialize_to_request(
            input_params, self.service_model.operation_model('TestOperation')
        )

    def test_whole_seconds_serialize_without_fraction(self):
        test_datetime = datetime.datetime(2024, 1, 1, 12, 0, 0)
        request = self.serialize_to_request(
            {'UnixTimestamp': test_datetime, 'IsoTimestamp': test_datetime}
        )
        self.assertEqual(request['body']['UnixTimestamp'], 1704110400)
        self.assertIsInstance(request['body']['UnixTimestamp'], int)
        self.assertEqual(
            request['body']['IsoTimestamp'], '2024-01-01T12:00:00Z'
        )

    def test_millisecond_precision_is_preserved(self):
        test_datetime = datetime.datetime(2024, 1, 1, 12, 0, 0, 123000)
        request = self.serialize_to_request(
            {'UnixTimestamp': test_datetime, 'IsoTimestamp': test_datetime}
        )
        self.assertEqual(request['body']['UnixTimestamp'], 1704110400.123)
        self.assertEqual(
            request['body']['IsoTimestamp'], '2024-01-01T12:00:00.123000Z'
        )

    def test_microsecond_precision_is_preserved(self):
        test_datetime = datetime.datetime(2024, 1, 1, 12, 0, 0, 123456)
        request = self.serialize_to_request(
            {'UnixTimestamp': test_datetime, 'IsoTimestamp': test_datetime}
        )
        self.assertEqual(request['body']['UnixTimestamp'], 1704110400.123456)
        self.assertEqual(
            request['body']['IsoTimestamp'], '2024-01-01T12:00:00.123456Z'
        )

    def test_unix_timestamp_fraction_round_trips_through_repr(self):
        # The float must render with exactly the digits the caller provided
        # (no binary floating point noise) when written to a request body.
        test_datetime = datetime.datetime(2024, 1, 1, 12, 0, 0, 123456)
        request = self.serialize_to_request({'UnixTimestamp': test_datetime})
        self.assertEqual(
            str(request['body']['UnixTimestamp']), '1704110400.123456'
        )

    def test_unix_timestamp_before_epoch_with_fraction(self):
        test_datetime = datetime.datetime(1969, 12, 31, 23, 59, 59, 250000)
        request = self.serialize_to_request({'UnixTimestamp': test_datetime})
        self.assertEqual(request['body']['UnixTimestamp'], -0.75)

    def test_rfc822_timestamp_always_uses_second_precision(self):
        # RFC822 format doesn't support sub-second precision.
        test_datetime = datetime.datetime(2024, 1, 1, 12, 0, 0, 123456)
        request = self.serialize_to_request({'Rfc822Timestamp': test_datetime})
        self.assertEqual(
            request['body']['Rfc822Timestamp'],
            'Mon, 01 Jan 2024 12:00:00 GMT',
        )


class TestRpcV2CBORTimestampSerialization(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {
                'protocol': 'smithy-rpc-v2-cbor',
                'apiVersion': '2014-01-01',
                'serviceId': 'MyService',
                'targetPrefix': 'sampleservice',
                'documentation': '',
            },
            'operations': {
                'TestOperation': {
                    'name': 'TestOperation',
                    'input': {'shape': 'InputShape'},
                }
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Timestamp': {'shape': 'TimestampType'},
                    },
                },
                'TimestampType': {'type': 'timestamp'},
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_timestamp(self, value):
        request_serializer = serialize.create_serializer(
            self.service_model.metadata['protocol']
        )
        request = request_serializer.serialize_to_request(
            {'Timestamp': value},
            self.service_model.operation_model('TestOperation'),
        )
        # Skip the leading map header and "Timestamp" key; return the
        # encoded value only.
        body = bytes(request['body'])
        prefix = b'\xa1\x69Timestamp'
        self.assertTrue(body.startswith(prefix))
        return body[len(prefix) :]

    def test_whole_seconds_serialize_as_tagged_integer(self):
        encoded = self.serialize_timestamp(
            datetime.datetime(2024, 1, 1, 12, 0, 0)
        )
        # Tag 1, then uint32 1704110400
        self.assertEqual(encoded, b'\xc1\x1a\x65\x92\xa9\x40')

    def test_fractional_seconds_serialize_as_tagged_double(self):
        encoded = self.serialize_timestamp(
            datetime.datetime(2024, 1, 1, 12, 0, 0, 500000)
        )
        # Tag 1, then float64 1704110400.5
        self.assertEqual(
            encoded, b'\xc1\xfb' + struct.pack('>d', 1704110400.5)
        )

    def test_negative_timestamp_serializes_as_tagged_negative_integer(self):
        encoded = self.serialize_timestamp(
            datetime.datetime(1969, 12, 31, 23, 59, 59)
        )
        # Tag 1, then negative integer -1 (major type 1, value 0)
        self.assertEqual(encoded, b'\xc1\x20')


class TestRpcV2CBORHostPrefix(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {
                'protocol': 'smithy-rpc-v2-cbor',
                'apiVersion': '2014-01-01',
                'serviceId': 'MyService',
                'targetPrefix': 'sampleservice',
                'documentation': '',
            },
            'operations': {
                'TestHostPrefixOperation': {
                    'name': 'TestHostPrefixOperation',
                    'input': {'shape': 'InputShape'},
                    'endpoint': {'hostPrefix': '{Foo}'},
                },
                'TestNoHostPrefixOperation': {
                    'name': 'TestNoHostPrefixOperation',
                    'input': {'shape': 'InputShape'},
                },
            },
            'shapes': {
                'InputShape': {
                    'type': 'structure',
                    'members': {
                        'Foo': {'shape': 'StringType', 'hostLabel': True},
                    },
                },
                'StringType': {'type': 'string'},
            },
        }
        self.service_model = ServiceModel(self.model)

    def test_host_prefix_added_to_serialized_request(self):
        operation_model = self.service_model.operation_model(
            'TestHostPrefixOperation'
        )
        serializer = serialize.create_serializer('smithy-rpc-v2-cbor')

        params = {'Foo': 'bound'}
        serialized = serializer.serialize_to_request(params, operation_model)

        self.assertEqual(serialized['host_prefix'], 'bound')

    def test_no_host_prefix_when_not_configured(self):
        operation_model = self.service_model.operation_model(
            'TestNoHostPrefixOperation'
        )
        serializer = serialize.create_serializer('smithy-rpc-v2-cbor')

        params = {'Foo': 'bound'}
        serialized = serializer.serialize_to_request(params, operation_model)

        self.assertNotIn('host_prefix', serialized)


class TestRpcV2CBORContentType(unittest.TestCase):
    def setUp(self):
        self.model = {
            'metadata': {
                'protocol': 'smithy-rpc-v2-cbor',
                'apiVersion': '2014-01-01',
                'serviceId': 'MyService',
                'targetPrefix': 'sampleservice',
                'documentation': '',
            },
            'operations': {
                'Buffered': {
                    'name': 'Buffered',
                    'input': {'shape': 'BufferedShape'},
                    'output': {'shape': 'BufferedShape'},
                },
                'EventStreamOutput': {
                    'name': 'EventStreamOutput',
                    'input': {'shape': 'BufferedShape'},
                    'output': {'shape': 'EventStreamShape'},
                },
                'EventStreamInput': {
                    'name': 'EventStreamInput',
                    'input': {'shape': 'EventStreamShape'},
                    'output': {'shape': 'BufferedShape'},
                },
                'EventStreamDuplex': {
                    'name': 'EventStreamDuplex',
                    'input': {'shape': 'EventStreamShape'},
                    'output': {'shape': 'EventStreamShape'},
                },
            },
            'shapes': {
                'BufferedShape': {
                    'type': 'structure',
                    'members': {'Foo': {'shape': 'StringType'}},
                },
                'EventStreamShape': {
                    'type': 'structure',
                    'members': {
                        'Foo': {'shape': 'StringType'},
                        'Events': {'shape': 'Events'},
                    },
                },
                'Events': {
                    'type': 'structure',
                    'eventstream': True,
                    'members': {'Event': {'shape': 'Event'}},
                },
                'Event': {'type': 'structure', 'event': True, 'members': {}},
                'StringType': {'type': 'string'},
            },
        }
        self.service_model = ServiceModel(self.model)

    def serialize_headers(self, operation_name):
        operation_model = self.service_model.operation_model(operation_name)
        serializer = serialize.create_serializer('smithy-rpc-v2-cbor')
        request = serializer.serialize_to_request(
            {'Foo': 'bar'}, operation_model
        )
        return request['headers']

    def test_buffered_request_and_response(self):
        headers = self.serialize_headers('Buffered')
        self.assertEqual(headers['Content-Type'], 'application/cbor')
        self.assertEqual(headers['Accept'], 'application/cbor')

    def test_event_stream_response(self):
        headers = self.serialize_headers('EventStreamOutput')
        self.assertEqual(headers['Content-Type'], 'application/cbor')
        self.assertEqual(
            headers['Accept'], 'application/vnd.amazon.eventstream'
        )

    def test_event_stream_request(self):
        headers = self.serialize_headers('EventStreamInput')
        self.assertEqual(
            headers['Content-Type'], 'application/vnd.amazon.eventstream'
        )
        self.assertEqual(headers['Accept'], 'application/cbor')

    def test_event_stream_request_and_response(self):
        headers = self.serialize_headers('EventStreamDuplex')
        self.assertEqual(
            headers['Content-Type'], 'application/vnd.amazon.eventstream'
        )
        self.assertEqual(
            headers['Accept'], 'application/vnd.amazon.eventstream'
        )
