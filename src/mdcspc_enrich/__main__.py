"""Allow `python -m mdcspc_enrich` to run the CLI."""

from .cli import main

raise SystemExit(main())
