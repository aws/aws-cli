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
import argparse
import logging
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.surface import surface  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Write the CLI API surface snapshot.'
    )
    parser.add_argument('--out', type=Path, default=surface.SNAPSHOT)
    args = parser.parse_args(argv)
    # Keep the CLI's debug records off the terminal.
    logging.getLogger().addHandler(logging.NullHandler())
    text = surface.render(surface.build())
    with open(args.out, 'w', encoding='ascii', newline='\n') as f:
        f.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
