import pytest
from botocore import exceptions as botocore_exceptions
from botocore.vendored.requests.packages import urllib3
from botocore.vendored.requests.packages.urllib3 import (
    exceptions as urllib3_exceptions,
)


@pytest.mark.parametrize(
    "new_exception, old_exception",
    (
        (
            botocore_exceptions.ReadTimeoutError,
            urllib3_exceptions.ReadTimeoutError,
        ),
    ),
)
def test_http_client_exception_mapping(new_exception, old_exception):
    # assert that the new exception can still be caught by the old vendored one
    with pytest.raises(old_exception):
        raise new_exception(endpoint_url=None, proxy_url=None, error=None)


def test_vendored_urllib3_does_not_report_a_version():
    # The vendored package only keeps urllib3's exception classes. Reporting
    # the old urllib3 version makes security scanners flag a vulnerable
    # urllib3 that isn't really there.
    assert urllib3.__version__ == ''
