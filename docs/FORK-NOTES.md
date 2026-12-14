# Fork notes — HEIDI for Availability

This fork is branded **HEIDI for Availability**: it reorients HEIDI toward AWS
service-availability / SLA review by scoping the analysis, output, and action
layers to service-interruption (`issue`) events, while ingestion stays broad.

Changes maintained in this fork on top of upstream `aws-health-events-insight`,
plus the operational prerequisites that are not captured by the CloudFormation
templates themselves.

> Placeholders used below: `<ACCOUNT_ID>`, `<REGION>`, `<DB>` (default
> `heidi-datacollectiondb`), `<DEPLOY_ROLE_ARN>`. Substitute your own values.

## Changes in this fork

- **`src/Setup/utils/DataCollectionSetup.py`** — `get_organization_details()`
  now falls back to prompting for the Organization ID when the deploying
  identity cannot call `organizations:DescribeOrganization` (scoped roles, or
  accounts where Organizations read is denied). Previously the setup crashed.
  For a single-account deployment any value is accepted; the Organization ID
  only populates the `aws:PrincipalOrgID` condition on the central event bus,
  which governs cross-account event fan-in.

- **`src/HealthModule/HealthModuleServiceDataSetSetup.yaml`** (new) — a
  service-grain QuickSight dataset deployed as code. See
  [Service-grain dataset](#service-grain-dataset) below.

- **`src/DataCollectionModule/HeidiRoot.yaml`** — wires the new service-grain
  dataset in as a nested stack (`HealthModuleServiceDataSetSetup`), gated by the
  existing `EnableHealthModule` condition and dependent on
  `HealthModuleDataSetSetup` (which creates the `awshealthevent` Glue table).

## Lake Formation prerequisites (governed accounts)

Required only when the target account's AWS Glue Data Catalog is governed by
Lake Formation. Check with:

```
aws lakeformation get-data-lake-settings --region <REGION> \
  --query "DataLakeSettings.{CreateDBDefault:CreateDatabaseDefaultPermissions,CreateTableDefault:CreateTableDefaultPermissions}"
```

Empty arrays indicate **LF-only mode** (no IAM fallback) — explicit Lake
Formation grants are then mandatory for the deploy to succeed.

### 1. Database creation (deploy-time)

The deploying role must be able to create the Glue database. Make it a Lake
Formation **data lake administrator** (Lake Formation console → Administrative
roles and tasks → Data lake administrators), or grant catalog-level
`CREATE_DATABASE`. Without this, the `AthenaDataCollectionDB` resource fails with
`Insufficient Lake Formation permission(s): Required Create Database on Catalog`.

### 2. QuickSight read access (dataset-creation-time)

Creating the QuickSight dataset(s) runs a validation query through Athena under
the data-source role (`AthenaQuicksightAssumeRole`, assumed by QuickSight). In
LF-only mode that role, and the QuickSight service roles, need read grants on
the database and its tables, or dataset creation fails with
`Insufficient Lake Formation permission(s): Required Describe on <DB>`.

Reliable approach that is independent of the auto-generated role name — restore
IAM-based access on the database and each table (the roles already carry the
necessary IAM permissions):

```
# Database
aws lakeformation grant-permissions --region <REGION> \
  --principal DataLakePrincipalIdentifier=IAM_ALLOWED_PRINCIPALS \
  --resource '{"Database":{"CatalogId":"<ACCOUNT_ID>","Name":"<DB>"}}' \
  --permissions ALL

# Each table (wildcard is NOT allowed for IAM_ALLOWED_PRINCIPALS, so iterate)
for T in $(aws glue get-tables --region <REGION> --database-name <DB> \
            --query "TableList[].Name" --output text); do
  aws lakeformation grant-permissions --region <REGION> \
    --principal DataLakePrincipalIdentifier=IAM_ALLOWED_PRINCIPALS \
    --resource "{\"Table\":{\"CatalogId\":\"<ACCOUNT_ID>\",\"DatabaseName\":\"<DB>\",\"Name\":\"$T\"}}" \
    --permissions ALL
done
```

**Codified as of this fork:** deploy with `LakeFormationGoverned=yes` and these
grants are created automatically by `AWS::LakeFormation::PrincipalPermissions`
resources in `DataCollectionModule.yaml` — `ALL` (Super) to
`IAM_ALLOWED_PRINCIPALS` on the database and each table. The manual commands
below remain useful for retrofitting an existing deploy or for a table that was
recreated out of band. The deploying principal must still be an LF data-lake
admin to create the database.

> **Why `ALL` and not a least-privilege `SELECT`+`DESCRIBE`?** Validated the
> hard way: granting only `SELECT`+`DESCRIBE` to `IAM_ALLOWED_PRINCIPALS` leaves
> Lake Formation actively enforcing column-level access, and Athena then fails
> with `COLUMN_NOT_FOUND: Column 'detail'...` on the struct columns. Only `ALL`
> (Super) makes LF defer to IAM for the resource, which is the behaviour the
> stack needs. Least-privilege for this principal is a trap here.

Granting to `IAM_ALLOWED_PRINCIPALS` relaxes Lake Formation governance on
this database back to IAM control. That is acceptable for a sandbox/test, but in
a governed production account prefer explicit named-principal grants
(`DESCRIBE` on the database, `SELECT` on the tables) to the QuickSight Athena
role and QuickSight service roles, and keep LF enforcement on. Note: during this
session the named-principal grants were applied correctly but were not honored
for the validation query, and only the `IAM_ALLOWED_PRINCIPALS` fallback
unblocked it — investigate that behavior before relying on named grants in prod.

## Redeploy / retry behaviour

The setup deploys with `--disable-rollback`. A failed create leaves the stack in
`CREATE_FAILED` (not `ROLLBACK_COMPLETE`), which can be **retried in place** —
re-run the deploy and CloudFormation resumes from the failed resource, keeping
already-created resources. Do **not** delete the stack to retry; deleting
destroys the database/tables/role and forces the Lake Formation grants to be
redone.

## Service-grain dataset

`HealthModuleServiceDataSetSetup.yaml` creates a second QuickSight dataset at
**(event, service) grain**, alongside the existing event-grain dataset. It:

- Deduplicates to the latest row per event (`rank() ... = 1`), matching the
  event-grain dataset.
- For `service = 'MULTIPLE_SERVICES'` events, parses the event description and
  emits one row per service, with `service_status` of `affected` (services
  listed as `(Disrupted)`) or `recovered` (listed under "now operating
  normally").
- Passes single-service events through with `service_status = 'single'`.

Use the event-grain dataset for event counts and durations; use this dataset for
per-service rollups. Do not merge the two grains in one analysis or event-level
metrics will double-count.

**Caveat:** the service list is extracted from free-text with two regexes
(`affected by this event: ...` and `now operating normally: ...`). AWS wording is
consistent for region-wide operational events but is not a contract. Treat an
event whose `MULTIPLE_SERVICES` description yields no parsed services as "needs
manual review," and corroborate anything used for SLA/credit claims against the
authoritative AWS Health Dashboard service-history post for that event.

## Issue-focused SLA build

Scopes the analytical and action layers to service-interruption events
(`eventTypeCategory = 'issue'`) for SLA / service-credit evaluation, while
ingestion and the S3 lake remain broad (all categories kept). "Broad lake,
narrow SPICE and dashboard."

- **`src/HealthModule/HealthModuleIssueDataSetSetup.yaml`** (new) — event-grain,
  issue-only QuickSight dataset. Deduped to latest row per event; emits service,
  region, scope (PUBLIC / account-specific), start/end, normalized status, and
  computed `duration_hours`.
- **`src/HealthModule/HealthModuleServiceDataSetSetup.yaml`** (changed) — now
  scoped to `issue` (added `WHERE detail.eventtypecategory = 'issue'` in the
  `latest` CTE). Still explodes `MULTIPLE_SERVICES` operational issues into one
  row per affected service; single-service issue events pass through.
- **`src/CreditModule/CreditTicketModule.yaml`** (new) — EventBridge rule on the
  central bus filtered to `issue` → idempotent Lambda → Jira "evaluate for SLA
  service credit" ticket. One ticket per `eventArn` (DynamoDB idempotency table);
  later updates comment instead of duplicating. Jira creds in Secrets Manager,
  DLQ on the rule target and Lambda, reserved concurrency = 2, 429 retry/backoff.
- **`src/DataCollectionModule/HeidiRoot.yaml`** (changed) — wires the issue
  dataset (under `EnableHealthModule`) and the credit module (opt-in via new
  `EnableCreditModule` parameter, default `no`, with `JiraBaseUrl`,
  `JiraProjectKey`, `JiraSecretArn`).

### Deploying the credit module

Opt-in; default deploys are unaffected. Create the Jira secret, then enable:

```
aws secretsmanager create-secret --name heidi-jira --region <REGION> \
  --secret-string '{"email":"<jira-user-email>","apiToken":"<token>"}'
```

Add to the SAM deploy parameter overrides:
`EnableCreditModule=yes JiraBaseUrl=https://<org>.atlassian.net JiraProjectKey=<KEY> JiraSecretArn=<secret-arn>`

The rule matches `aws.health`, `heidi.health`, and `awshealthtest` sources with
`detail.eventTypeCategory = issue`, so backfilled and real-time interruptions
both create tickets. Scope further to region-wide events by adding
`eventScopeCode: ["PUBLIC"]` to the rule's `EventPattern`.

### Issue SLA analysis (visuals as code)

- **`src/HealthModule/HealthModuleIssueQSAnalysis.yaml`** (new) — a QuickSight
  `AWS::QuickSight::Analysis` built on the issue and service-grain datasets. One
  sheet with: KPIs (distinct interruptions, summed downtime hours, accounts
  impacted), downtime-hours-by-service and interruptions-by-region bars, a
  per-service breakdown bar off the exploded service dataset, and an interruption
  detail table. Time/region/service/status filter controls scope the
  issue-dataset visuals.
- **`src/DataCollectionModule/HeidiRoot.yaml`** (changed) — wires the analysis as
  a nested stack under `EnableHealthModule`, dependent on both dataset stacks and
  fed their output ARNs.

QuickSight analysis definitions validate only at deploy (cfn-lint coverage is
partial). Expect to iterate on schema nits (field-well shapes, filter/layout
specifics) during the first deploy.

### Dashboard polish & S3 output option

- **Panel labels** use neutral vocabulary (no "credit"/"outage"/"downtime"):
  "service events", "impact hours", "accounts affected", "SLA review".
- **Layout** uses explicit grid indices for deterministic placement.
- **`src/OutputModule/S3ExtractModule.yaml`** (new) — scheduled Lambda that runs
  the issue and service-grain SQL via Athena and writes CSV or JSON to
  `s3://<DataCollectionBucket>/heidi-extracts/<dataset>/run=<ts>/`. CSV uses a
  plain Athena query result copied to the prefix; JSON uses `UNLOAD`. Reads via
  IAM (covered by the existing `IAM_ALLOWED_PRINCIPALS` grant).
- **`HeidiRoot.yaml` `OutputMode`** (single switch, default `s3`):
  - `s3` (default) — deploys only the scheduled S3 extract. No QuickSight
    datasource, datasets, or analyses are created, and the QuickSight-only
    `AthenaQuicksightAssumeRole` is skipped. This is the lean ~16-resource
    footprint and the mode the operator will normally use. `QuickSightAnalysisAuthor`
    is not required (defaults to `na`).
  - `quicksight` — deploys the QuickSight datasets and SLA/issue analyses, no
    S3 extract.
  - `both` — everything.
  - `ExtractFormat` (CSV|JSON) and `ExtractSchedule` apply whenever `s3`/`both`.
  - This replaces the old `EnableIssueDashboards` / `EnableS3Extract` pair.
- **Lambda runtimes** standardized to `python3.14` across all templates (was a
  mix of 3.11/3.12/3.14). Confirm `python3.14` is an available Lambda managed
  runtime in your target region before deploying.
- **`LakeFormationGoverned` parameter** (default `no`): set `yes` in LF-only
  accounts to auto-create the LF grants (DB + tables, `IAM_ALLOWED_PRINCIPALS`)
  as `AWS::LakeFormation::PrincipalPermissions` resources — no manual grant step.
- **Glue table decoupling**: the core `awshealthevent` Glue table now lives in
  `DataCollectionModule.yaml` (alongside `accountsinfo`/`taginfo`), not in
  `HealthModuleDataSetSetup.yaml`. That is what lets the S3 extract run with zero
  QuickSight resources — the extract and QuickSight both read the same table, but
  the table no longer depends on the QuickSight dataset stack.
- **Lake Formation note for S3-only mode**: the extract Lambda role
  (`S3ExtractRole`) reads the Glue DB/tables via Athena. In LF-only accounts it
  needs LF data access the same way QuickSight did. The current working
  workaround is the `IAM_ALLOWED_PRINCIPALS ALL` grant on the DB and each table
  (see the LF section above); grants-as-code is still backlog.

### Service-usage filtering (`ServiceUsageMode`)

Lets the operator keep only events for services the business actually uses,
without having to pre-name services correctly (Health's `detail.service` is a
short code, e.g. `CLOUDFRONT`, while `MULTIPLE_SERVICES` events carry long
marketing names in free text — exact-string matching is hopeless).

- **`off`** (default): no change — all events, no usage column.
- **`flag`**: adds a `service_in_use` column (`Y`/`N`/`UNREVIEWED`) to both
  extracts; nothing is dropped (shown-and-flagged).
- **`filter`**: as `flag`, plus drops PUBLIC events whose service the operator
  explicitly marked `in_use=N`. `ACCOUNT_SPECIFIC` events are always kept (AWS
  only sends those to accounts with affected resources, so they are inherently
  "used").
- **`allowlist`**: keep only services marked `in_use=Y` (plus account-specific,
  which flag `Y`). Everything else — `N` and `UNREVIEWED` — is dropped from the
  main extract but still listed in the new-services report, so nothing is lost
  silently. This is the "show only the services I run" mode.

**Region scope (`RegionScope`)** — independent of `ServiceUsageMode`, applies in
every mode. A comma-separated allowlist of region codes (e.g.
`global,ap-southeast-2`); empty (default) keeps all regions. Rows outside the
list are hard-dropped from both extracts. Regions are canonical codes with no
spelling/alias problem, so this is a plain parameter, not the curated-reference
machinery. Use the literal `global` for global-service events (Billing, IAM,
CloudFront, Route 53). Melbourne is `ap-southeast-4`, Sydney `ap-southeast-2`.

How the name-matching problem is solved:
- **Enumerate, don't invent.** Each run the Lambda enumerates the services
  actually present in the data (the service-grain query is already exploded +
  single-service, so it is the complete real-service universe) and writes a
  `services_in_use.csv` reference the operator curates by editing one `in_use`
  column. The values come from the data, so matching is exact by construction.
- **Normalize** both sides to a canonical key (uppercase, strip non-alphanumerics,
  drop `AWS`/`AMAZON` prefix) so casing/spacing/prefix variants collapse.
- **Alias map** (tool-maintained, in the Lambda) bridges the long marketing
  names from `MULTIPLE_SERVICES` free text onto the short codes
  (`Elastic Compute Cloud` → `EC2`). Incomplete by design.
- **New-service detection (new services start as `N`).** A service seen for the
  first time is appended to `services_in_use.csv` with `in_use=N`, so it is out of
  scope for the availability CSV until an operator sets it to `Y`. Each run lists
  such services in `heidi-extracts/service-review/latest/new_services.csv` (and in
  the Lambda response / CloudWatch log) and refreshes `.../services_observed.csv`.
  Services already in the file, including rows an operator left blank (shown as
  `UNREVIEWED`), are never changed. This replaced an earlier fail-open design that
  kept new services flagged `UNREVIEWED`; the consequence is that in `filter` mode
  a brand-new service is dropped from the extract until reviewed. A service that
  has an SLA but has never appeared in an event has no row until someone adds it.
- A `MULTIPLE_SERVICES` issue row is kept/flagged on its components: `Y` if any
  component is in use, `N` only if every parsed component is explicitly excluded,
  else `UNREVIEWED` (including when parsing yielded no components — the manual-
  review guard).

Reference file: `DataCollection-metadata/ReferenceOds/ServicesInUse/services_in_use.csv`
(sample at `src/ReferenceOds/ServicesInUse/services_in_use_sample.csv`). The
Lambda reads and rewrites it in place, preserving `in_use` decisions.

Deploy-validated: the extract Lambda was invoked in `OutputMode=s3` and wrote
both `issue.csv` and `service.csv` to `heidi-extracts/<dataset>/{latest,run=<ts>}/`.
One gotcha surfaced — after the `awshealthevent` table is recreated (e.g. the
two-phase migration that moved it into `DataCollectionModule.yaml`, or any
output-mode switch that drops/recreates it), the new table has **no Lake
Formation grant**, so Athena returns `TABLE_NOT_FOUND` until the
`IAM_ALLOWED_PRINCIPALS` grant is re-applied to it (see the LF section). This
makes the LF-grants-as-code backlog item effectively required for S3-only
redeploys, not optional.

## Monthly availability extract

`AvailabilityFunction` (opt-in via `EnableAvailabilityExtract`, in
`OutputModule/S3ExtractModule.yaml`) writes
`heidi-extracts/availability/month=YYYY-MM/{latest,run=<ts>}/availability.csv`.
Backlog item 5 has the full spec and decisions; the points worth knowing when
maintaining it:

- **Separate function and role** from `S3ExtractFunction`, so a fault here cannot
  stop the issue/service extract. It can write only under
  `heidi-extracts/availability/` and `heidi-extract-tmp/`.
- **Same scope file.** It reads `services_in_use.csv` (same key) on every run and
  never writes it. `ALIAS`, `canon()` and `flag_for()` are copies of the extract
  function's; `tests/test_availability.py` fails if they drift or if the
  `SERVICES_IN_USE_KEY` values differ.
- **Global services** (`GLOBAL_SERVICES`: Route 53, CloudFront, IAM, Billing) get
  one `global` row and no regional rows. That row counts only events Health
  reports with region `global`. An earlier build counted any region, which put
  open `MULTIPLE_SERVICES` events from `me-central-1` and `me-south-1` on the
  Route 53 row (44,640 minutes impacted for October). Such events are listed in
  `global_service_events_in_other_regions_not_counted` instead (only when
  `RegionScope` is empty; otherwise they are dropped by the region scope, below).
  All other services get regional rows
  only, never a `global` row. The set is short and tool-maintained; the Lambda
  response lists `global_events_for_non_global_services` so it can be extended,
  and `services_without_rows` for in-scope services with no applicable region
  (e.g. `RegionScope=global` with a regional service).
- **Region scope is applied to events.** When `RegionScope` is set, events whose
  region is not listed are dropped before any calculation (the response shows
  `events_dropped_by_region_scope`: region to number of distinct events). That
  includes `global`-region events if `global` is not listed, and a global service
  then has no row at all. An empty `RegionScope` keeps every region.
- **Official names are curated, never inferred.** AWS Health returns only a short
  service code, and no AWS source maps codes to display names, so
  `src/ReferenceOds/ServiceNames/service_names.csv` is a human-approved list
  (columns `service_key`, `official_name`, `source_code`). The Lambda matches
  `service_key` exactly (no `canon()`, no case folding, no aliasing); duplicate
  keys fail the run; an unlisted service keeps the shared file's value and is
  marked `name_source=reference`. The initial rows were derived from
  `services-match.txt` (code upper-cased with any `:global` qualifier removed;
  `elasticfilesystem` keyed as `EFS`, the key the shared file uses; `awswaf`
  keyed as `WAF`, confirmed by the owner). `devops-agent` was left out because it
  has no key. Rows added by
  hand carry `source_code=user-approved`. The Lambda response lists
  `services_without_official_name`.
- **SLA URLs are retained** in the `sla_url` column of `service_names.csv` (from
  `services-match.txt`) for future use. The Lambda ignores the column and the
  availability CSV does not output it. `sla_status` says why a URL is or is not
  there: `sla` (a URL is required) or `none` (the owner confirmed the service has
  no SLA, so the URL is blank). Any other value, or a URL that disagrees with the
  status, fails `tests/test_availability.py`, so a blank URL is never ambiguous.
  `none` today: `CERTIFICATEMANAGER`, `IAMIDENTITYCENTER`. Only `devops-agent`
  from the source is not in the file (no key, no URL).
- **Scope rule: the customer decides, not the SLA.** Having an SLA is not what puts
  a service in scope; `in_use=Y` is. `RAM`, `STS`, `CLOUDSHELL` and `DATAPIPELINE`
  are `N` because the customer does not want them. `CERTIFICATEMANAGER` and
  `IAMIDENTITYCENTER` have no SLA but are `Y` because the customer asked to see
  their availability, so their `sla_status` is `none`. Every in-scope (`Y`)
  service needs a row in `service_names.csv`; if one is missing the Lambda lists
  it under `services_without_official_name`: add its approved name, or set it
  to `N`.
- **Calculation** is in pure functions (`month_window`, `merged_seconds`,
  `build_rows`) with no I/O. Events overlapping the month are clipped, merged per
  service and region, then rounded once to whole minutes. All times are UTC.
- **Gaps are surfaced, not hidden.** `MULTIPLE_SERVICES` events whose affected
  list did not parse contribute nothing; their ARNs are logged and returned in the
  Lambda response (`unparsed_multi_service_events`). Rows that cannot be parsed
  are counted in `skipped_events`.
- **Event times are lifecycle, not measured impact** (see the caveat in
  `BACKLOG.md`). Open events are counted to the end of the month or to now, and
  flagged in `open_event_count`.
