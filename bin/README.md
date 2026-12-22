# Transport engine binary staging directory

The upstream transport engine binary is **not** part of this repository. To run
the managed transport presets in the container stack, place the binary here so
that `docker-compose.yml` can mount this directory read-only at
`/opt/egresspulse/bin`:

```text
bin/aether        # Linux binary (compose / Kubernetes)
bin/aether.exe    # Windows binary (PyInstaller agent on Windows)
```

`AETHER_BINARY` is a soft hint: when the binary is absent the agent logs a
warning and runs direct baseline probes (lab/CI mode). Pass `--aether` (or set
`EGRESSPULSE_AETHER`) to require the binary and fail fast instead.

Binaries in this directory are git-ignored.
