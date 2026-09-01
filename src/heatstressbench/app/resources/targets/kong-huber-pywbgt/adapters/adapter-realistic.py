# SPDX-License-Identifier: Apache-2.0
"""Native-use entry point; adapter-report binds HSB_IMAGE_ID as image_id."""

# Validation is delegated to adapter.py: config.get("format_version") != 3 and
# operation liljegren-outdoor-wbgt-v1 are checked before execution.

from adapter import *  # noqa: F403

if __name__ == "__main__":
    import sys

    main(sys.argv[1:])  # noqa: F405
