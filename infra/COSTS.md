# Infrastructure cost notes

Indicative monthly costs for the Terraform skeleton in `infra/terraform`.
Prices are in RUB for the `ru-central1` region and are **estimates only**:
verify them with the Yandex Cloud pricing calculator before budgeting. The
numbers below assume 730 hours per month and were checked in December 2026.

## Resource drivers

| Resource | SKU / configuration | Indicative cost |
| --- | --- | --- |
| Managed Kubernetes master | zonal master, 1 instance | ~6,000 ₽ / month |
| Managed worker | 2 vCPU (50% core fraction), 4 GiB RAM, 50 GB network-ssd, public IP | ~2,300–2,700 ₽ / month |
| VPS node (k3s) | 2 vCPU (50%), 4 GiB RAM, 40 GB network-ssd, public IP | ~1,100–1,500 ₽ / month |
| Static public IP | reserved IPv4 (`yandex_vpc_address`) | ~200 ₽ / month |
| Object Storage | standard storage | ~2 ₽ / GB / month |
| Object Storage requests | PUT/GET operations | ~0.01–0.05 ₽ per 1,000 requests |
| Internet egress | traffic leaving Yandex Cloud | ~1.2–1.5 ₽ / GB |

Prometheus, Grafana, Alertmanager and the agent DaemonSet run on the same
nodes. Budget roughly 0.5 vCPU and 1 GiB RAM per node for the monitoring stack
on top of the application requests in the manifests.

## Reference configurations

| Configuration | Composition | Indicative cost |
| --- | --- | --- |
| Dev, managed K8s, 1 worker | master + 1 worker + static IP + 10 GB bucket | ~8,600 ₽ / month (~$95) |
| Prod, managed K8s, 3 workers | master + 3 workers + static IP + 50 GB bucket | ~14,000 ₽ / month (~$155) |
| Dev, single VPS with k3s | 1 VPS + static IP + 10 GB bucket | ~1,500 ₽ / month (~$17) |
| Prod, 3 VPS with k3s | 3 VPS + static IP + 50 GB bucket | ~4,000 ₽ / month (~$45) |

## Probe traffic

Each full probe cycle downloads 2 MiB and uploads 1 MiB per profile by
default. With the default 60-second interval and three profiles:

```
3 profiles × 3 MiB × 1,440 cycles/day ≈ 12.96 GiB/day ≈ 389 GiB/month
389 GiB × ~1.5 ₽/GiB ≈ 580 ₽/month of egress
```

Reduce `EGRESSPULSE_INTERVAL`, `download_bytes` or `upload_bytes` to cut both
egress cost and probe volume. For a first deployment, a 5-minute interval with
1 MiB down / 0.5 MiB up is usually enough for availability monitoring and
reduces traffic by roughly 80%.

## Cost controls

* Use the VPS + k3s path for dev and lab environments; the managed master is
  the dominant fixed cost.
* Keep the artifact bucket lifecycle rule (90 days) and enable versioning only
  where state history is required.
* Scale managed workers to zero during off-hours with a scheduled node group
  autoscaler, or stop VPS instances when not in use.
* Prometheus retention is 15 days in the base manifest and 30 days in the prod
  overlay; longer retention needs a PVC or remote_write to object storage.
