"""Allow `python -m mdcspc_enrich_polars` to run the CLI."""

from .cli import main

raise SystemExit(main())
