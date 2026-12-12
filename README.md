<a href="https://mitis.dev/en/open-source/#charts">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.png">
    <img src="docs/assets/banner-light.png" width="100%" alt="mitis — Helm charts for Kubernetes.">
  </picture>
</a>

<div align="center">
  <p><b>One file per service, from development to production.</b><br>
  Typed Helm charts for running services on Kubernetes<br>
  and promoting releases across environments.</p>
  <p><a href="docs/prerequisites.md">Prerequisites</a> · <a href="#quick-start">Quick start</a> · <a href="https://mitis.dev/en/open-source/#charts">More from mitis</a></p>
  <p>
    <a href="https://github.com/mitis-cloud/charts/pkgs/container/charts%2Fservice"><img alt="service chart" src="https://img.shields.io/github/v/tag/mitis-cloud/charts?filter=service-v*&style=flat-square&labelColor=101725&label=service&color=2854f5"></a>
    <a href="https://github.com/mitis-cloud/charts/pkgs/container/charts%2Fdelivery"><img alt="delivery chart" src="https://img.shields.io/github/v/tag/mitis-cloud/charts?filter=delivery-v*&style=flat-square&labelColor=101725&label=delivery&color=2854f5"></a>
    <a href="https://github.com/mitis-cloud/charts/actions/workflows/ci.yaml"><img alt="Build" src="https://img.shields.io/github/actions/workflow/status/mitis-cloud/charts/ci.yaml?branch=main&style=flat-square&labelColor=101725&label=build"></a>
    <a href="https://github.com/mitis-cloud/charts/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/mitis-cloud/charts?style=flat-square&labelColor=101725&color=2854f5"></a>
    <a href="LICENSE"><img alt="License" src="https://img.shields.io/github/license/mitis-cloud/charts?style=flat-square&labelColor=101725&color=2854f5"></a>
  </p>
</div>

## Why

- **One file per service.** Image, capacity, ports, health, configuration, storage, helpers and jobs live together, in plain words.
- **Typed and closed.** Unknown fields fail validation, so a typo is an error, not a silent no-op.
- **Literal by default.** The charts never run Helm `tpl` over your input, and there is no raw-manifest escape hatch to drift into.
- **Secrets declared where they're used.** Reference SSM parameters, facts or formatted strings directly; the chart generates the External Secrets plumbing.
- **Same files, any engine.** Deploy with Helmfile today; promote with Argo CD and Kargo when you're ready.

## Before you start

These charts are opinionated: adopting them means adopting a defined platform. They render application resources and **never create cloud resources or install controllers**. Your cluster needs Kubernetes 1.35+, and by default External Secrets Operator, Stakater Reloader, the AWS Load Balancer Controller and external-dns, plus whatever the features you enable require.

**Read [Prerequisites and boundary](docs/prerequisites.md) first.** It lists every dependency, the feature that triggers it, and exactly where the charts stop and your infrastructure begins.

## Charts

| Chart | What it does | Package |
| --- | --- | --- |
| [**service**](charts/service/README.md) | A continuous service with its inputs, storage, helpers and jobs, or a resource-only service | `oci://ghcr.io/mitis-cloud/charts/service` |
| [**service-library**](charts/service-library/README.md) | The service chart's templates as a library, for charts that compose several services into one application | `oci://ghcr.io/mitis-cloud/charts/service-library` |
| [**delivery**](charts/delivery/README.md) | Argo CD applications and independent Kargo promotion units across explicit environments | `oci://ghcr.io/mitis-cloud/charts/delivery` |
| [**environment**](charts/environment/README.md) | One environment's namespace, exposure profiles, isolation and maintenance switch, composed by Crossplane | `oci://ghcr.io/mitis-cloud/charts/environment` |

The charts are public on GHCR, published from tested Git tags through CI, and pull anonymously. Each chart is versioned independently and licensed Apache-2.0.

## Quick start

A complete, deployable service:

```yaml
image:
  repository: traefik/whoami
  tag: v1.12.0
capacity:
  instances: 1
ports:
  http: 80
health:
  readiness: {http: /, port: http}
```

Render the working example from this checkout:

```sh
helm template api charts/service -f examples/service/api.yaml
```

Or pull a released chart:

```sh
helm pull oci://ghcr.io/mitis-cloud/charts/service --version 0.3.0
helm pull oci://ghcr.io/mitis-cloud/charts/delivery --version 0.1.0
```

From there, add `http` for external exposure, `environment` for configuration, and `storage`/`mounts` for files. Use named ports for internal access. Dedicated init containers, sidecars and jobs stay in the same service file. A process with an independent purpose gets its own file, even when it shares an image.

## Layering

Values flow from chart defaults, to the canonical service file, to environment defaults, to service/environment overrides. Every first-party layer uses the same vocabulary.

- Maps merge; lists replace.
- Set an environment variable, file, job, storage or mount entry to `null` to omit it.
- Files supplied through Argo CD must be plain YAML, because Argo does not evaluate Helmfile `.gotmpl` files.

**Vendor charts** are consumed directly with their own values. Anything they cannot express runs as a separate companion release of `service`. See [native vendor charts](docs/deployment.md#native-vendor-charts). The service chart has no vendor or branding namespace. A product that wants one definition for an application made of several processes composes them through the [service library](charts/service-library/README.md); the [integration guide](docs/integrations.md#composing-services-in-a-product-chart) shows how, and also documents the input-rendering helpers for products that package a vendor chart.

## Guides

| Guide | Covers |
| --- | --- |
| [Prerequisites and boundary](docs/prerequisites.md) | Required controllers, CRDs and infrastructure; what the charts never create |
| [Service reference](charts/service/README.md) | Every field of the service chart |
| [Storage](docs/storage.md) | Shared, existing and temporary storage; ownership and retention |
| [Deployment](docs/deployment.md) | Helmfile, Argo CD, jobs and native layering |
| [Integrations](docs/integrations.md) | Infrastructure conventions and controller prerequisites |
| [Delivery reference](charts/delivery/README.md) | Argo CD and Kargo promotion |
| [Roadmap](ROADMAP.md) | What's tracked next |

## Develop and verify

Tool pins: Helm 4.3.0, kubeconform 0.8.0, Go 1.27.2 and Python 3.14, checked against current stable integration references on 2026-10-14. Go supplies native template-expansion checks and builds kubeconform. Existing consumer and controller versions are compatibility constraints; these charts don't upgrade them.

```sh
python3 -m pip install -r requirements-test.txt
make check package
pre-commit run --all-files
```

`make check` exercises:

- packaged examples and negative contracts;
- image inheritance, data ownership, engine-specific hooks, replica ownership and promotion isolation;
- input transformations through the real ESO v2 engine, at the `2.2.0` compatibility baseline pinned in `tests/eso/go.mod`;
- Kubernetes 1.35 resources, selected pinned upstream CRD schemas, and Kargo's native step-configuration schemas.

Upstream schemas download into the ignored `.cache/`. No cluster or cloud credentials are needed.

> [!NOTE]
> Render validation does not certify runtime behaviour. Readiness, traffic transitions, reloader behaviour, ApplicationSet reconciliation and live data adoption need evidence from a real environment. Examples using `example.invalid` are rendering fixtures with application-owned commands to replace before deployment; the whoami example uses a real pinned public image.

## Release

1. After required checks and review, bump only the affected chart's version.
2. Tag the tested commit `<chart>-v<version>`, or `platform-v<version>` for the Crossplane package `ghcr.io/mitis-cloud/platform:v<version>`.
3. The tag workflow validates and packages the chart, rejects an existing version, pushes with GitHub Actions' package-scoped token, and pulls back the exact archive.

Never overwrite a released tag or package. A correction needs a new version.

GHCR creates new packages as private, even for public repositories. The package owner sets visibility to public once, then an anonymous pull verifies it. Chart pins and application image pins are independent.
