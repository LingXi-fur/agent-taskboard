import sys

if len(sys.argv) >= 2 and sys.argv[1] == "__complete-ids":
    from .completion import main_complete_ids

    from ._stdout import deliver

    raise SystemExit(deliver(main_complete_ids, sys.argv[2:]))

from .cli import main

raise SystemExit(main())
