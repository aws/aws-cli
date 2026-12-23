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
import unittest

from awscli.customizations.amplifygen3.telemetry.partition import (
    TELEMETRY_PARTITION,
    _partitions,
    is_telemetry_partition,
    region_partition,
)


class _FakeSession:
    """A session that reports ``region`` and nothing else.

    The gate needs only the resolved region; the partition data is read
    straight from botocore rather than through the session, so there is no
    endpoint resolver to stand in for.
    """

    def __init__(self, region):
        self._region = region

    def get_config_variable(self, name):
        assert name == 'region'
        return self._region


class TestIsTelemetryPartition(unittest.TestCase):
    def _send(self, region):
        return is_telemetry_partition(_FakeSession(region))

    def test_commercial_regions_are_measured(self):
        for region in [
            'us-west-2',
            'us-east-1',
            'eu-west-1',
            'ap-southeast-2',
            'sa-east-1',
        ]:
            with self.subTest(region=region):
                self.assertEqual(region_partition(region), TELEMETRY_PARTITION)
                self.assertTrue(self._send(region))

    def test_other_partitions_are_not_measured(self):
        """The collection endpoint is commercial, so a session pointed at
        another partition must not emit across the boundary."""
        for region in [
            'cn-north-1',
            'cn-northwest-1',
            'us-gov-west-1',
            'us-gov-east-1',
            'us-iso-east-1',
            'us-isob-east-1',
        ]:
            with self.subTest(region=region):
                self.assertNotEqual(
                    region_partition(region), TELEMETRY_PARTITION
                )
                self.assertFalse(self._send(region))

    def test_no_region_of_any_other_partition_is_measured(self):
        """Data-driven guard over every region botocore lists.

        The hand-written cases above name the partitions that exist today.
        This one fails when a new partition or region is added upstream and
        the gate would let it through, so keeping up with the partition list
        is CI's job rather than a reviewer's.
        """
        offenders = []
        checked = 0
        for partition in _partitions():
            if partition['id'] == TELEMETRY_PARTITION:
                continue
            for region in partition.get('regions', {}):
                checked += 1
                if is_telemetry_partition(_FakeSession(region)):
                    offenders.append(f"{region} ({partition['id']})")
        # Guards the guard: an empty region list would make this vacuous.
        self.assertGreater(checked, 10)
        self.assertEqual(offenders, [], '; '.join(offenders))

    def test_unknown_region_is_not_measured(self):
        """A region in no partition is not evidence of the commercial one."""
        self.assertIsNone(region_partition('xx-fake-1'))
        self.assertFalse(self._send('xx-fake-1'))

    def test_absent_region_is_measured(self):
        """Leaving the region unset is ordinary in commercial, and the other
        partitions cannot be reached without configuring one."""
        for region in [None, '']:
            with self.subTest(region=region):
                self.assertTrue(self._send(region))

    def test_unreadable_region_is_not_measured(self):
        class BrokenConfig:
            def get_config_variable(self, name):
                raise RuntimeError('config unavailable')

        self.assertFalse(is_telemetry_partition(BrokenConfig()))

    def test_partition_data_is_read_once_per_process(self):
        """The lookup sits on the startup path of every command, so the file
        read must not repeat. A fresh ``Loader`` per call would defeat
        botocore's own per-instance cache."""
        _partitions()
        before = _partitions.cache_info()
        for _ in range(50):
            region_partition('us-west-2')
        after = _partitions.cache_info()
        self.assertEqual(after.misses, before.misses)
        self.assertEqual(after.hits, before.hits + 50)
