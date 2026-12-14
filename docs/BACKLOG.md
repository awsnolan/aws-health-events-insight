# Backlog

Follow-ups for the issue-focused HEIDI fork. The build is deployed and usable;
these are the known tweaks and gaps. Priority is rough, top-to-bottom within each
section.

> The **Ingestion robustness** and **Code hygiene** items below have executable
> specs in `tests/` (run `pytest`). They are `xfail`-marked until implemented, so
> fixing an item turns its test green (an XPASS that flags the marker for
> removal). See `tests/README.md`.

## Requested

1. **Fix panel ordering (issue/SLA analysis).**
   The `GridLayout` in `HealthModuleIssueQSAnalysis.yaml` currently flows KPIs →
   downtime-by-service + by-region → per-service bar → detail table. The
   per-service bar lands awkwardly directly above the detail table. Decide a
   deliberate reading order (e.g. KPIs, then the three bars grouped, detail table
   last) and set it via the `Layouts` `Elements` order / `ColumnIndex`/`RowIndex`.

2. **[DONE] Output mode: CSV/JSON to S3 instead of QuickSight.**
   Implemented as the `OutputMode` parameter (`s3` | `quicksight` | `both`,
   default `s3`). `s3` deploys only the scheduled `S3ExtractModule` Lambda and
   skips every QuickSight resource (datasource, datasets, analyses, and the
   `AthenaQuicksightAssumeRole`). The core `awshealthevent` Glue table was moved
   from `HealthModuleDataSetSetup.yaml` into `DataCollectionModule.yaml` so it
   exists independent of QuickSight — that decoupling is what makes the lean
   ~16-resource S3-only footprint possible. Replaces the old
   `EnableIssueDashboards`/`EnableS3Extract` toggles. See FORK-NOTES.md.

3. **Relabel panels — neutral vocabulary.**
   Remove presumptive/loaded terms: avoid "credit" (don't presuppose a credit
   will be pursued) and "outage". Settle on neutral language (e.g. "service
   event" / "service impact" / "service health event") and apply consistently
   across: analysis visual titles, KPI narratives, and the ticketing module's
   user-facing strings. Note the module/stack is named `CreditModule` and the
   Jira ticket text says "SLA service credit" — fold those into the same rename.

4. **Jira wiring — finish and validate end to end.**
   The credit/ticketing module is written and opt-in but not yet deployed or
   tested. To close out:
   - Create the `heidi-jira` secret; deploy with `EnableCreditModule=yes`.
   - Verify ticket create + idempotent update (re-emitted events comment, not
     duplicate), 429 retry/backoff, and DLQ capture on failure.
   - Confirm the `issue` EventPattern matches both real-time and backfilled
     events.
   - Decide ticket **grain** (per event vs per account vs per entity) — at 500+
     accounts a single public event could fan out to hundreds of tickets.
   - Add volume scoping (`eventScopeCode = PUBLIC`, severity) to avoid Jira
     flood.
   - Apply the neutral vocabulary from item 3.

5. **Monthly service-availability CSV (minutes available per in-scope service).**
   Validation log: October 2026 first showed Route 53 at 0 minutes available.
   Cause: two `MULTIPLE_SERVICES` events reported in `me-central-1` and
   `me-south-1` (open since March) list Route 53, and the global row counted
   events from any region. Fixed so global services count only events Health
   reports as `global`; August to November re-run and all show Route 53 at full
   minutes. The excluded events are listed in the response under
   `global_service_events_in_other_regions_not_counted`.

   **Decision: events that stay open (confirmed).** An open event counts as
   continuous impact, to the end of the month (or to now for the current month),
   and is flagged in `open_event_count`. Caveat for readers: Health can leave an
   event open long after impact ends (two `MULTIPLE_SERVICES` events were open
   about 8 months), so a row with `open_event_count` above 0 should be checked
   against the event before it is used.

   **Finding: services missing from the availability CSV.** The scope file
   (`services_in_use.csv`) is built from services seen in Health events, so an SLA
   service with no events (AppFlow, Kendra, Location, Timestream, DataZone) had no
   row and so no availability row, and Macie, EFS and Transcribe were set to `N`.
   Fixed by adding/flipping them in the live file (and a Transcribe row in
   `service_names.csv`, SLA URL shared with Polly). Open: make the Lambda list names-file
   services that have no scope row, so this shows up in the run response; Comprehend
   needs its Health service code.

   **Scope vs SLA.** A service can be tracked without an SLA when the customer
   asks for it (Certificate Manager, IAM Identity Center); `service_names.csv`
   records this as `sla_status=none` with a blank URL.

   **Decisions (confirmed later).** New services seen in events are added to the
   scope file as `in_use=N`. `RegionScope` is observed by the availability output:
   events from regions not listed are dropped (counts reported), and a global
   service has no row unless `global` is listed. `services-match.txt` is not
   tracked (gitignored).

   Status: **deployed; Athena query validated.** Deployed with
   `EnableAvailabilityExtract=yes` via OneClickSetup. First run wrote 2026-10 and
   2026-11 for 112 in-scope services (224 rows, one per service per month), with
   no skipped or unparsed events. Remaining: reconcile impacted services by hand
   against the Health console. Size was M (about 4-5 dev days).

   **Goal.** For a chosen calendar month, write one CSV listing every in-scope
   service (`in_use=Y` in `services_in_use.csv`) with the minutes it was available.
   Example for October 2026 (31 days x 24 x 60 = 44,640 minutes): Simple Queue
   Service with no events shows 44640. Directory Service with one 34-minute event
   in Sydney shows 44606.

   **Basis and caveat.** Minutes are derived from the Health event's recorded
   open-to-resolved window, not measured impact (see the caveat block under
   "Data quality / SLA correctness"). Name the column `minutes_available`, add a
   `basis` column with the value `health_event_window`, and carry the caveat in
   the docs for this output.

   **Calculation rules.**
   - Month window is `[first day 00:00:00, next month 00:00:00)` in UTC, so
     `period_minutes` is days x 1440 (no DST).
   - Use the service-grain rows (already exploded for `MULTIPLE_SERVICES` and
     normalised with `canon()`), `issue` category only, latest version per
     `(event_arn, affected_account)`.
   - Select events that overlap the month, not events that start in it. Clip each
     event to the month window, so an event running 23:50 on 30 Sep to 00:10 on
     1 Oct counts 10 minutes in October.
   - Merge overlapping intervals per service (and region) before summing. Two
     events at 10:00-10:20 and 10:10-10:40 are 40 minutes, not 50. The merge also
     collapses the same public event reported once per affected account, so no
     separate de-duplication step is needed.
   - `minutes_impacted` = merged seconds / 60, rounded once at the end (not per
     event). `minutes_available` = `period_minutes` - `minutes_impacted`.
   - An event with `end_time` null counts to the end of the month (or to run time
     for the current month) and is counted in `open_event_count`. This resolves
     the "Duration of open events" item below for this output.
   - Current month is month-to-date: `period_minutes` is minutes elapsed to run
     time, and `month_complete` = `N`.
   - **One scope file for both outputs.** The service list is the same
     `services_in_use.csv` the issue/service extract uses, at the same S3 key
     (`DataCollection-metadata/ReferenceOds/ServicesInUse/services_in_use.csv`),
     read fresh on every run. No copy, no second list. An operator edit to
     `in_use` changes both outputs on their next run.
   - **Same rules, same code behaviour.** In scope means `in_use` = `Y`
     (case-insensitive, trimmed), via the same `flag_for()` logic. Matching uses
     the same `canon()` + `ALIAS` normalisation, so `MULTIPLE_SERVICES` long names
     land on the same key in both outputs. `N`, blank and `UNREVIEWED` services
     get no row.
   - **Read-only on the reference.** Only the existing extract Lambda creates and
     rewrites the file (enumeration, `new_services.csv`). The availability Lambda
     only reads it, so there is a single writer and no race. Its role gets
     `s3:GetObject` on that key, not `PutObject`.
   - Rows come from the reference, not from observed events, so services with
     zero events still appear at full minutes. A service must be in the file to
     appear. Requires `ServiceUsageMode` other than `off`; fail with a clear
     error if the file is missing or empty.
   - One difference to document: the issue extract always keeps account-specific
     events, whatever the service's flag. The availability output has rows only
     for `Y` services, so an account-specific event on an `N` service produces no
     row.
   - Display name is the reference `service_name` column, which the operator can
     edit (e.g. `SQS` to `Simple Queue Service`).

   **Output.** `heidi-extracts/availability/month=YYYY-MM/latest/availability.csv`
   plus a `run=<ts>/` copy. Columns: `month`, `service`, `service_key`, `region`
   (per decision 1), `period_minutes`, `minutes_impacted`, `minutes_available`,
   `availability_pct`, `event_count`, `open_event_count`, `month_complete`,
   `basis`.

   **Decisions (confirmed).**
   1. *Grain:* one row per in-scope service per region in `RegionScope` for
      regional services. Global services (Route 53, CloudFront, IAM, Billing;
      `GLOBAL_SERVICES` in the Lambda) get a single `global` row instead, counting
      only events Health reports as `global`, and no regional rows. A regional service never
      gets a `global` row; a global-region event on one reduces each of its
      region rows. If `RegionScope` is empty, regional services get one `all` row
      where impact in any region counts. (An earlier build gave every service a
      `global` row; corrected.)
   2. *Time zone:* UTC. (A Sydney-calendar month would differ: daylight saving
      starts on 4 October 2026, giving 44,580 minutes for a Sydney October.)
   3. *"Recovered" components of `MULTIPLE_SERVICES` events:* count them at the
      full event window, so the figure is a conservative upper bound on
      downtime. The structured data has no per-service recovery time.
   4. *Long-open events:* count them (visible via `open_event_count`) rather than
      cap. Revisit once real data shows how often it happens.

   **Design (durability).**
   - Separate Lambda in `S3ExtractModule.yaml`, not an addition to the existing
     extract function. A fault in the new code must not stop the issue/service
     extracts, and the inline function is already about 300 lines. Gate it on a
     new `EnableAvailabilityExtract` parameter (default `no`), passed through
     `HeidiRoot.yaml`, `ParametersDataCollection.txt` and the README table.
   - Query Athena for overlapping events only, then do the interval math in
     Python in pure functions (`month_window`, `clip`, `merge`, `build_rows`) with
     no I/O. That keeps the logic unit-testable and independent of the Athena
     result shape.
   - Idempotent and recomputable: the output is a pure function of the lake plus
     the reference CSV plus the month. Re-running a month overwrites `latest/` and
     adds a `run=` copy, so late-closing events are picked up by a rerun and the
     history shows how the figure moved.
   - Invocation: the daily schedule writes the current (month-to-date) and
     previous month. On-demand and backfill by invoking with
     `{"months": ["2026-10"]}` or `{"from": "2026-01", "to": "2026-10"}`. Validate
     input against `^\d{4}-(0[1-9]|1[0-2])$` before it reaches SQL or an S3 key.
   - Reuse `canon()`, `ALIAS` and `flag_for()` by copy, plus tests asserting the
     two inline copies are identical and that both functions get the same
     `SERVICES_IN_USE_KEY` value from one template parameter or constant. These
     tests are what keeps "same services_in_use.csv" true over time. Move to a
     shared packaged module only if a third consumer appears.
   - IAM: same scoped Athena/Glue statements as the existing role, as a separate
     role for the new function. S3 write is limited to the
     `heidi-extracts/availability/` prefix, and read-only elsewhere, including
     the reference key.
   - Months older than about 90 days only have data if the lake already held it
     at the time. Document that backfill (`HealthEventBackFill*.py`) must have run
     for them.

   **Work breakdown.**
   | # | Task | Est. |
   |---|---|---|
   | 1 | Decisions 1-4 confirmed (recorded above) | done |
   | 2 | Pure interval functions + unit tests for the cases below | done |
   | 3 | Athena overlap query + wiring to the reference CSV and region scope | done (validated on Athena) |
   | 4 | Lambda, role, schedule, parameter and `HeidiRoot.yaml` pass-through; template tests | done |
   | 5 | Deploy, run for a real closed month, reconcile 2-3 services by hand against the Health console | deployed and run; reconciliation pending |
   | 6 | README section, caveat text, `FORK-NOTES.md` update, sample output | done (no sample output yet) |

   **Test cases (written first, in `tests/`).**
   - No events gives `period_minutes` and 100%. October 2026 gives 44640.
   - One 34-minute event gives 44606.
   - Event spanning a month boundary counts only the in-month part, in both months.
   - Overlapping events merge. Adjacent events (end equals next start) add up.
   - Same event across several accounts counts once.
   - `MULTIPLE_SERVICES` event hits each component service.
   - Global event reduces every region row of that service.
   - Open event in a closed month clips to month end and is flagged. Open event in
     the current month runs to run time.
   - February in a leap and a non-leap year. Current month is `month_complete=N`.
   - Service marked `N` or unreviewed is absent. Service in the reference with no
     events is present at full minutes.
   - Parity: for a fixture reference file, the set of `Y` services in the
     availability output equals the set flagged `Y` by the issue extract's
     `flag_for()`. The availability role has no write access to the reference key.
   - Invalid `months` input is rejected.

   **Official service names (customer feedback).** The `service` column shows the
   approved official name instead of the Health code, from a curated, exact-match
   file (`service_names.csv`), with a `name_source` column showing `curated` or
   `reference`. Open: services with no approved name still show their code. Add
   rows to `service_names.csv` as names are approved. `WAF` is mapped from the
   source file's `awswaf` entry, confirmed by the owner.

   **Out of scope.** Measured availability, SLA tier or credit calculation,
   QuickSight datasets for this output, per-account availability, and
   `scheduledChange` events.

   **Depends on / overlaps.** "UTC column labels" (naming), "Duration of open
   events" (resolved here for this output), "Health is not an authoritative SLA
   record" (caveat text).

## Additional (identified during the build)

### Dashboard / analysis
- **UTC column labels:** `start_time` / `end_time` are UTC (parsed from Health's
  `GMT` strings into timezone-naive timestamps — no offset applied) but carry no
  timezone label. Rename to `start_time_utc` / `end_time_utc` in the S3 extract
  output (both the issue and service datasets) and set the same names/titles in
  the QuickSight datasets and analysis, so non-technical operators don't mistake
  them for local time. Cosmetic only — no logic change, and `duration_hours` is
  unaffected (difference of two UTC values). Touch points: `S3ExtractModule.yaml`
  (ISSUE_FIELDS/SERVICE_FIELDS + SQL aliases), `HealthModuleIssueDataSetSetup.yaml`,
  `HealthModuleServiceDataSetSetup.yaml`, `HealthModuleIssueQSAnalysis.yaml`.
- **Relative-date control:** swap the absolute `DATE_RANGE` picker for a
  `RelativeDatesFilter` + `RelativeDateTimeControl` ("Last 3/6/12 months") to
  remove the padded absolute-slider bounds (2016–2036). Better UX for review.
- **"Open" KPI:** add a count of currently-open events (`end_time` null) — needs
  a visual-scoped filter.
- **Timeline visual:** interruptions over time (by `start_time`) for trend.
- **Status filter vs per-service bar:** the status filter is single-dataset
  because the service dataset names the column `service_status`. Align naming (or
  add a cross-dataset mapping) if status should also filter the per-service bar.

### Data quality / SLA correctness
- **Health is not an authoritative SLA/outage record.** Coverage of public
  service events is incomplete and ~90-day retained. Credit candidates must be
  corroborated against the AWS Health Dashboard service-history posts. Document
  this caveat where the dashboard is consumed.
- **`start_time`/`end_time`/`duration_hours` are the event's recorded lifecycle,
  not measured impact.** `start_time` is when AWS opened the Health event
  (can trail actual onset), `end_time` is when AWS marked it resolved (can run
  past real recovery, or be null while the event is simply still open for
  tracking — not necessarily ongoing impact). So `duration_hours` is an
  event-open→resolved span, a triage signal, NOT certified downtime for a credit
  calculation. Observed in this data: the CONNECT ap-northeast-1 event shows a
  ~38-minute structured span while its description narrates a ~1.5-hour impact
  window. Surface the caveat text block below next to the duration column
  (dashboard + extract docs), and pair it with the `_utc` relabel item above.

  > **Caveat — event times vs. service impact.** The start, end, and duration
  > shown here come from the AWS Health event's recorded open→resolved window
  > (in UTC), not a measurement of customer-facing service impact. They can
  > start late, end late, or stay open for tracking after impact has ended.
  > Before pursuing an SLA service credit, confirm the actual impact period and
  > affected resources in the event's full description and the AWS Health
  > Dashboard service-history post for that event.
- **MULTIPLE_SERVICES parse is regex-on-free-text** and AWS wording isn't
  contractual. **[PARTIALLY DONE]** `ServiceUsageMode` flags a `MULTIPLE_SERVICES`
  issue row `UNREVIEWED` when parsing yields no (or unclassified) components,
  rather than silently dropping it. A standalone monitor/alert for zero-parse
  events is still worth adding.
- **[DONE] Service-usage filtering** (`ServiceUsageMode` = off/flag/filter):
  enumerate observed services from the data, operator curates `in_use` in a
  reference CSV, each row flagged `Y`/`N`/`UNREVIEWED`, new services detected and
  reported each run (fail-open, shown-and-flagged). Normalization + a
  tool-maintained alias map bridge Health service codes vs. the long names in
  MULTIPLE_SERVICES free text. Alias map is intentionally incomplete; extend it
  as new long-name forms appear.
- **Global events:** the real-time rule is region-scoped; many service events
  surface via us-east-1. Ensure us-east-1 capture so going-forward `issue`
  coverage is complete.
- **Duration of open events:** `end_time` is null while ongoing, so
  `duration_hours` is null until closed. Decide how open events contribute to
  downtime metrics (e.g. compute against `now()`).

### Ingestion robustness (org scale, 500+ accounts)
- Backfill scripts have **no retry/backoff** on Health API throttling, and treat
  an API exception as end-of-data → **silent early stop / data loss**. Add
  backoff and distinguish "throttled" from "done".
- `put_events` responses are **never checked for `FailedEntryCount`** (silent
  drops under load), and entries are sent one at a time (batch up to 10).
- No handling for the **256 KB EventBridge entry limit** on very large events.
- **No DLQ** on the member→central forwarding rule; burst delivery failures are
  unrecoverable.
- Only `HealthEventBackFillOrg.py` uses the org APIs and it's **unreferenced** by
  README/OneClickSetup; the README's "org backfill" template actually uses the
  single-account API.

### Code hygiene / consistency
- Dead code: commented-out first `backfill()` in `HealthEventBackFill.py`; stray
  `print(event_data)`.
- Three overlapping backfill implementations and three tag-enrichment
  implementations — consolidate and point the README at the better ones.
- **[DONE]** Lambda runtime pins standardized to `python3.14` across all
  templates (was a mix of 3.11/3.12/3.14). Verify `python3.14` is an available
  Lambda managed runtime in the target region before deploying.

### Deployment / Lake Formation
- **Named-principal LF grants did not take effect** in the LF-only account; only
  `IAM_ALLOWED_PRINCIPALS` restored access (which relaxes LF governance on the
  DB). Investigate the cause (hybrid mode / grant propagation) before relying on
  named grants in a governed prod account.
- **[DONE]** LF grants are now reproducible as code —
  `AWS::LakeFormation::PrincipalPermissions` resources in
  `DataCollectionModule.yaml` grant `IAM_ALLOWED_PRINCIPALS` on the database and
  each table, gated by the `LakeFormationGoverned` parameter (default `no`). A
  fresh deploy in an LF-only account no longer needs the manual grant step. The
  deploying principal must still be an LF data-lake admin to create the database
  (inherent chicken-and-egg, documented).

### Architecture (if HealthCompass is adopted separately)
- HEIDI (`issue` → SLA/credit) and HealthCompass (`scheduledChange` PLE → ITSM
  cleanup) operate on disjoint event categories. Keep them independent; there is
  no shared-pipeline or ticket-status join that serves the credit workflow.
