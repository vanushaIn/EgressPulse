"""``python -m egresspulse`` command dispatcher."""

from __future__ import annotations

import argparse
import sys

from .constants import APP_NAME, VERSION


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="egresspulse",
        description=f"{APP_NAME} {VERSION}: synthetic connectivity and network-resilience probes.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("agent", "api", "probe", "profiles", "version"):
        subparsers.add_parser(name, add_help=False)
    namespace, rest = parser.parse_known_args(argv)
    if namespace.command == "agent":
        from .agent import main as agent_main

        return agent_main(rest)
    if namespace.command == "api":
        from .api import main as api_main

        return api_main(rest)
    if namespace.command == "probe":
        from .agent import probe_main

        return probe_main(rest)
    if namespace.command == "profiles":
        from .agent import profiles_main

        return profiles_main(rest)
    from .agent import version_main

    return version_main(rest)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
