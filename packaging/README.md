# Packaging the standalone agent

`egresspulse-agent.spec` builds a single-file executable of the probe agent for
operators who run without Python. The FastAPI control plane is not bundled; it
stays a container/`egresspulse-api` workload.

```bash
python -m pip install pyinstaller
pyinstaller --noconfirm packaging/egresspulse-agent.spec
./dist/EgressPulseAgent --version        # EgressPulse Agent 1.0.0
./dist/EgressPulseAgent --help
```

On Windows the output is `dist\EgressPulseAgent.exe`. The upstream transport
engine binary is not bundled: place `aether.exe` next to the executable or pass
`--aether <path>`; without it the agent logs a warning and runs direct baseline
probes (lab/CI mode).

The executable is unsigned. Sign it with your organisation's code-signing
certificate before distributing it, and publish checksums alongside releases.
Build outputs (`dist/`, `build/`) are git-ignored.
