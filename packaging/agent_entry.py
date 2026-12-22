"""PyInstaller entry point for the standalone EgressPulse Agent.

Only the agent command-line interface is bundled; the FastAPI control plane is
deployed separately (container image or ``egresspulse api``).
"""

from egresspulse.agent import main

if __name__ == "__main__":
    raise SystemExit(main())
