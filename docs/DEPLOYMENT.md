# Cloud Deployment

The repo ships an optional cloud deployment. It puts the engine behind an HTTP JSON API with a React/TypeScript frontend. That's the DarkHours app running at [darkhours.app](https://darkhours.app).

**The stack:**

- **Compute.** FastAPI on AWS Lambda, shipped as a zip package (Python 3.13, arm64). CDK asset bundling pip-installs the dependencies at deploy time, so there's no application container. CloudFront fronts it, with WAFv2 rate limiting plus the AWS-managed IP-reputation, known-bad-inputs, and Core (`AWSManagedRulesCommonRuleSet`) rule groups — the Core rule set runs in COUNT, not BLOCK, until a quiet stretch of WAF logs confirms it isn't flagging legitimate traffic (e.g. uptime monitors without a `User-Agent`). Async jobs run on a second zip Lambda fed by SQS, with a dead-letter queue behind it.
- **Storage.** DynamoDB holds the cache and geocode store. S3 holds the VIIRS and Falchi rasters as tiled raw-binary grids. `gridraster.py` range-reads them in place, no GDAL at runtime. See [docs/RASTERIO_REPLACEMENT.md](RASTERIO_REPLACEMENT.md).
- **Routing and geocoding.** Amazon Location GeoRoutes (`CalculateRoutes`) computes drive time and road distance to each reachable POI in `find_nearby`, and flags car ferry and unpaved legs. An AWS Location place index handles geocoding, suggestions, and reverse-geocoding. Each leg result caches for 24 hours.
- **Frontend.** A React/TypeScript SPA (Vite) served from S3 through CloudFront. The nearby-results view orders sites by drive time, shows road distance, and links Google Maps directions from origin to site for each one.
- **Wildcard redirect.** A second, minimal CloudFront distribution (its own `*.darkhours.app` ACM cert, no origin traffic ever reaches it) 301s any subdomain to the apex — `blog.darkhours.app/x` → `darkhours.app/blog/x`, everything else `sub.darkhours.app/x` → `darkhours.app/x`. It's separate from the main distribution because CloudFront allows only one function per (behavior, event type), and every behavior on the main distribution already has one. Shares the main distribution's WebACL (no extra base/per-rule cost — WAF bills per Web ACL, not per attached distribution).
- **Response header hardening.** Two CloudFront response-headers policies: `SpaSecurityHeaders` (HSTS w/ includeSubDomains, nosniff, frame-deny, referrer-policy, a CSP scoped to what `apps/web` actually loads — Plausible, Google Fonts, the same-origin API, AWS RUM's dataplane endpoint — and a Permissions-Policy that allows only the geolocation used by "use my location") on the SPA behavior, and `BaseSecurityHeaders` (same minus CSP/Permissions-Policy) on every other behavior, since the `/blog*` origin is a separately-deployed site whose script/style needs aren't auditable from this repo.
- **Resilience.** EventBridge keep-warm pings hit both Lambdas every 4 minutes. A separate scheduled warmer Lambda refreshes satellite TLEs every 6 hours. A provider-health Lambda probes the upstream weather and space-weather APIs every 5 minutes.
- **Observability.** Structured JSON logs, a CloudWatch dashboard with metric alarms and SNS notification, and CloudWatch RUM on the frontend. See [docs/OBSERVABILITY.md](OBSERVABILITY.md).

**HTTP API.** Served same-origin behind CloudFront. Long computations return `202` and a job id:

| Endpoint | Mode | Purpose |
|---|---|---|
| `GET /night` | sync | Full single-night report (`location` or `lat`+`lon`, `date`, optional `targets`/`satellites`; `date_only=true` refetches just the date-dependent fields) |
| `GET /suggest?q=` | sync | Place-name typeahead suggestions |
| `GET /nearby` | async (202 + job) | Dark-sky search, radius 5 to 120 mi |
| `GET /calendar` | async (202 + job) | Multi-night outlook, up to 30 days |
| `GET /jobs/{job_id}` | sync | Poll an async job (`pending` / `done` / `error`) |
| `GET /share` | sync, HTML | Link-preview tags for a shared night (`q` or `lat`+`lon`, `date`, and `s`, the report's numbers), then opens the app |
| `GET /share-card.jpg` | sync, JPEG | The preview picture for the same parameters |
| `GET /healthz` | sync | Cache round-trip plus provider health snapshot |
| `POST /warmup` | sync | Keep-warm ping target (EventBridge) |

The CLI's `--show-nearby` takes up to 150 mi. The web API caps the radius at 120 mi.

**Repository layout:**

- `cdk/` holds the Python CDK stacks. `PyNightSkyLambda` (API, worker, CloudFront, WAF, queues, alarms), `PyNightSkyCicd` (GitHub OIDC deploy role), `PyNightSkyWarmer` (TLE refresh), `PyNightSkyProviderHealth` (provider probes).
- `apps/api/` is the FastAPI application (Mangum ASGI adapter).
- `apps/worker/` is the async job worker (SQS-triggered).
- `apps/web/` is the DarkHours React SPA. See [apps/web/README.md](../apps/web/README.md).
- `Dockerfile.worker` is used only for the Trivy security scan and the throwaway perf-test recipe. It's not part of the deployment.

**CI/CD.** A push to `main` starts the deploy workflow, which runs in a separate repo. It runs the test suite, builds the SPA, assumes the deploy role through GitHub OIDC (no long-lived AWS keys), and runs `cdk deploy PyNightSkyLambda`. No Docker build or registry push happens. A separate `security.yml` workflow runs Bandit, pip-audit, Semgrep, gitleaks, and Trivy on every branch.

Want your own instance? Deploy the CDK stacks into your own AWS account with `PYNIGHTSKY_BACKEND=aws`. Resource names (bucket, table, place index, queue URL) come in through environment variables and are deliberately kept out of the source.
