"""`python3 -m slotwatch <command>`: the visa slot caller CLI."""

import sys

# Checked before importing anything newer than this file, so it must still parse on old Pythons:
# that is why it uses % formatting and no f-strings.
if sys.version_info < (3, 9):
    sys.stderr.write(
        "\n  x Python 3.9 or newer is needed (you have %s). Get it from https://www.python.org/downloads/\n\n"
        % sys.version.split()[0]
    )
    sys.exit(1)

from slotwatch.cli import main  # noqa: E402

main()
