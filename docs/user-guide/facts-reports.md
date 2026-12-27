# Facts Reports

A `FactsReport` is created by every collection run and accumulates one
`FactsReportEntry` per detected fact. The model lives at
`netbox_facts/models/facts_report.py`.

## Report fields

| Field | Notes |
|---|---|
| `collection_plan` | FK to `CollectionPlan`. |
| `job` | FK to the `core.Job` that produced the report. Set after the run completes. |
| `status` | One of `pending`, `completed`, `partial`, `applied`, `failed`. |
| `created_by` | User who triggered the run, when available. |
| `completed_at` | Timestamp set when the report reaches a terminal status. |
| `summary` | Cached counts by action: `{new, changed, confirmed, stale}`. Recomputed by `update_summary()`. |
| `error_message` | Populated when a top-level collection failure aborts the run, and when a run finished without collecting from a single device (see [Run outcomes](#run-outcomes)). |

## Entry fields

| Field | Notes |
|---|---|
| `report` | FK to the parent report. |
| `action` | `new`, `changed`, `confirmed`, or `stale`. |
| `status` | `pending`, `applying`, `applied`, `skipped`, or `failed`. `applying` is set while the entry's apply handler runs. |
| `collector_type` | The collector that produced this entry. Selects the apply handler family. |
| `entry_kind` | What kind of object the entry concerns: `device`, `interface`, `interface_mac`, `lag`, `ip_address`, `mac_address`, `vrf`, `inventory_item`, `module`, `cable`, `l2_circuit`, `bgp_peer_ip`, `bgp_router`, `bgp_scope`, `bgp_peer`, `ospf_neighbor`, or `other`. Set at detect time; selects the apply handler within the collector type. |
| `device` | The device the fact was detected on. Reachable in reverse as `device.facts_entries`. |
| `object_type` / `object_id` | Generic FK to the NetBox object the entry refers to. Nullable for `new` entries that have not been applied yet. |
| `object_repr` | Human-readable label (e.g. `Interface ge-0/0/0`, `MACAddress 00:11:22:33:44:55`). Display only -- apply never parses it. |
| `display_title` | Read-only. One-line title composed from the kind, the label and the action (e.g. `Interface xe-0/0/1 changed`). |
| `detected_values` | JSON. What the device reported. |
| `current_values` | JSON. What NetBox currently has. Empty for `new` entries. Refreshed by a rediff. |
| `change_hash` | Read-only. Content identity of the proposed change, stamped at detect time: the entry kind, the label, and the detected payload minus the keys an apply never acts on. Drives [skip memory](#skip-memory). Blank on entries recorded before the field existed. |
| `error_message` | Populated on apply failure (max 1000 chars). |
| `apply_error` | Read-only JSON. Structured form of the last apply failure: `{"<field>": ["message", ...], "error_type": "validation"}` for validation errors, `{"__all__": ["message"], "error_type": "error"}` for infrastructure failures. Cleared on a successful apply. |
| `created`, `applied_at` | Timestamps. |

## Indexes

The entry table indexes `(report, action)`, `(report, status)`,
`(report, entry_kind)`, and `(object_type, object_id)` for the common UI
filter paths. The outcome table indexes `(report, outcome)`.

## Run outcomes

A report's entries say what a run found; they cannot say what it tried. A
run therefore records one `FactsReportDeviceOutcome` per device it
attempted, so "eight of these twelve devices never answered" survives the
job log it was written to. The model lives at
`netbox_facts/models/outcomes.py`.

| Field | Notes |
|---|---|
| `report` | FK to the parent report. Reachable in reverse as `report.device_outcomes`. |
| `device` | The device the run attempted. |
| `outcome` | What became of it; see the table below. |
| `duration` | Seconds spent dialing and collecting. Null for a device that was never dialed. |
| `entry_count` | How many report entries this device's pass produced. |
| `message` | One line of evidence: the connection or authentication error as reported, or the reason's own label when there is nothing more to say. |

The outcomes are the collector's own skip reasons made durable -- the same
categories its run-summary log line tallies:

| Outcome | Meaning | Dialed? |
|---|---|---|
| `ok` | Collected from. | yes |
| `unreachable` | Every connection attempt failed. | yes |
| `auth_failed` | The device refused the credentials. | yes |
| `driver_error` | The NAPALM driver named by the device's platform is not installed. | no |
| `error` | Collecting from the device failed in a way the run did not foresee: an unexpected payload, a write NetBox rejected, a driver exception NAPALM does not translate. | usually |
| `skipped_no_ip` | No usable IP address for the plan's connection target. | no |
| `skipped_no_driver` | The device has no platform and the plan names no driver. | no |
| `skipped_incompatible` | The collector has no implementation for the device's driver. | no |

A device is dialed only once its driver and an address have been resolved,
which is why the pre-dial outcomes carry no `duration`: there was no
connection to time. `unreachable` and `auth_failed` do carry one -- how
long a device took to not answer is worth knowing.

An `error` ends that device's collection only; the run carries on with the
next device. `message` names the exception, the run log repeats it, and the
full traceback goes to the `netbox_facts` application logger. Entries the
device produced before the error are kept on the report. The one thing that
still stops the whole run is the job timeout.

The report page shows three numbers for a run -- collected, failed and
skipped -- where failed covers `unreachable`, `auth_failed`,
`driver_error` and `error`, and skipped covers the `skipped_*` ones. The
first is a fault to chase, the second is plan scope to fix. The **Devices**
tab lists the rows themselves, badged with the number of devices
attempted, with the outcome as a colored badge, the dial time and the
entries each device produced.

### Status when nothing was collected

A run that collected from no device at all finishes **Failed**, with the
distribution in `error_message`:

```
0 of 12 devices collected: 8 unreachable, 4 no NAPALM driver from platform
```

Previously such a run finished `Pending` like any other detect-only run,
which reads as a clean run that found nothing. Partial failure is left as
it was -- one device collected still makes a report worth reviewing -- and
the device counts are what make the shortfall visible. No new report status
is involved: a run that collected nothing wears the same `failed` as a run
that crashed, and the `netbox_facts.report_ready` event is still raised for
it, so an event rule can act on exactly that case.
filter paths, plus `(device, entry_kind, change_hash)` for the skip-memory
lookup -- which spans every report a plan has produced, so it is indexed
with the device rather than with the report.

## Status reconciliation

`FactsReport.status` is derived from its entries by
`netbox_facts.helpers.applier.update_report_status()`:

| Entry distribution | Resulting status |
|---|---|
| All `pending` (or no entries) | `Pending` |
| All `applied` | `Applied` |
| All `failed` | `Failed` |
| No `pending`, contains `applied` | `Applied` |
| No `pending`, no `applied` (mix of `skipped` / `failed`) | `Completed` |
| Otherwise | `Partial` |

A collection run closes its report through the same derivation, with two
exceptions: a run that collected from no device is `Failed`, and an
apply-mode run that produced no entries is `Applied`.

`completed_at` is stamped when a run finishes, and again when the report leaves the review states
(`Pending` and `Partial`) and lands on `Applied`, `Completed`, or `Failed`.
It is left as it stands while the report sits in a review state, so a
report that reopens into `Partial` after an un-skip keeps the completion
timestamp it already recorded rather than clearing it.

## Notifications

A collection run raises a NetBox event as soon as it has finished writing
its report, so reviewers can be told that a report is waiting instead of
polling the list. The event type is `netbox_facts.report_ready`, shown as
**Facts report ready for review**. It is raised once per run -- started
from the UI, the API, or the scheduler alike -- after the final status and
the summary counts have been saved, and it is not raised for a run that
failed before finalizing.

Build an event rule under **Operations > Integrations > Event Rules**:

1. **Object types**: `Facts Report`.
2. **Event types**: `Facts report ready for review`.
3. **Action**: the webhook, script, or notification group that should
   carry the message (Slack, ServiceNow, email, and so on).
4. **Conditions**: optional, to narrow which reports notify you.

The payload is the report as the REST API serializes it:

| Key | Notes |
|---|---|
| `id`, `url`, `display` | Identify the report; `url` is its API path, relative to your NetBox host. |
| `collection_plan` | ID of the plan that produced the report. |
| `status` | `pending` when entries await review; for a plan that is not detect-only, `applied`, or `partial` when some entries still await review. |
| `summary` | Counts by action: `{"new": N, "changed": N, "confirmed": N, "stale": N}`. |
| `error_message`, `created`, `completed_at` | As stored on the report. |

`entry_count` and the device counts (`device_count`, `device_ok_count`,
`device_failed_count`, `device_skipped_count`) are annotated onto the API
queryset rather than stored on the report, so they are absent from the
payload; use `summary` for the entry counts, and `status` plus
`error_message` for a run that reached nothing.

Conditions are evaluated against that payload, so a rule that fires only
when a detect-only run found something to review looks like:

```json
{
  "and": [
    {"attr": "status", "value": "pending"},
    {"attr": "summary.changed", "op": "gt", "value": 0}
  ]
}
```

If `Facts Report` does not appear in the event rule object type picker
after an upgrade, run `python manage.py migrate` once: NetBox records the
features a model supports on its object type as part of the migration
step.

## Reviewing entries in the UI

A report's entries are split across four tabs -- Pending, Applied,
Skipped and Failed -- each badged with its count. All four are always
shown, including at zero, so the tab you are working does not move as
entries change status. The entry-status counts on the report page link to
the matching tab. A fifth tab, **Devices**, precedes them and lists the
run's per-device outcomes rather than its entries; the device counts on
the report page link to it.

Each tab carries a filter form over `device`, `action`, `status`,
`collector_type` and `entry_kind`, plus a `q` search matching the entry
label (`object_repr`) or the device name; the quick-search box above the
table posts the same `q`. Filters can be stored as NetBox saved filters
and recalled from the selector beside the quick search.

The **Export** button writes the entries currently selected by those
filters, exactly as the NetBox object lists do: "Current View" exports the
columns you have configured, "All Data" every available column, and any
export template defined for `Facts Report Entry` is offered below those.
CSV output uses the delimiter from your user preferences, and deployments
that set `STREAMING_EXPORTS` stream the rows instead of buffering them.

## The entry detail page

Every row in a report's entry tabs links to a page for that single entry,
at `/plugins/facts/facts-report-entry/<id>/`. It is where you review a
pending change before applying it, or find out why one failed.

- **Overview** -- the entry's title, kind, action and status, the device
  and report it belongs to, the collector type that produced it, the
  NetBox object it resolves to once applied, and the detection and apply
  timestamps.
- **Changes** -- the comparison key by key, with what NetBox holds beside
  what the device reported. A key is marked `Modified` when both sides
  differ, `Added` when only the device reported it, and `Removed` when
  only NetBox still holds it; `(not set)` marks a side that holds no
  value at all. Keys whose value did not move are not listed, and a
  `confirmed` entry lists none. This is the same comparison the entry
  table's Details column summarizes in one line.
- **Raw evidence** -- the full `detected_values` and `current_values`
  payloads as stored, in collapsible blocks. They include the keys the
  Changes panel hides, such as `raw_output` and the collector's internal
  identity fields.

A `failed` entry also shows what the apply hit. A validation failure is
rendered field by field exactly as NetBox rejected it; an infrastructure
failure (an unreachable dependency, a missing handler) is shown as a
single general message. Entries written before `apply_error` existed fall
back to their flat `error_message`.

Viewing an entry requires `netbox_facts.view_factsreport`: entries carry
no permissions of their own and are visible exactly when their report is,
object-level constraints included. Breadcrumbs and the **Back to Report**
button return to the report tab the entry is listed on.

## Applying entries from the UI

A report offers two apply paths:

- **Apply Selected** (entry tabs) -- tick the pending entries you want and
  submit. The selected entries are applied inline, in the web request, and
  the result is reported immediately. Use it for a handful of entries.
- **Apply All Pending** (report detail) -- applies every pending entry in
  the report. The button submits a single flag; the server resolves the
  pending entries itself, so nothing about the report size is carried in
  the request. You are first shown a confirmation page stating how many
  entries will be applied. Nothing is mutated until you confirm.

Confirming **Apply All Pending** enqueues a background job
(`Facts Report Apply`) and returns you to the report with a message
linking to that job. Progress, log output, and the final
`{"applied": N, "failed": N}` counts are visible on the job. Only one
apply job may be queued, scheduled, or running per report: submitting
again while one is in flight is refused with a warning rather than
queueing a second pass over the same entries.

Both paths require the `netbox_facts.apply_factsreport` permission.

### Retrying and un-skipping

Resolving an entry is not final. Each entry tab offers only the
transitions its entries can make:

| Tab | Controls |
|---|---|
| Pending | **Apply Selected**, **Skip Selected**, **Rediff Selected** |
| Failed | **Retry Selected** |
| Skipped | **Un-skip Selected** |
| Applied | none |

**Retry** returns the selected failed entries to pending, clears the
recorded failure (`error_message` and `apply_error`), and re-applies them
in the same request, so a retry that fails again shows the new error
rather than the old one. Fix whatever NetBox rejected -- a missing VRF, a
cable that is already connected -- and retry the entry rather than
re-running the whole collection.

**Un-skip** returns the selected skipped entries to pending without
applying anything; they reappear on the Pending tab for review.

Both are gated on `netbox_facts.apply_factsreport`, like apply and skip.

### Rediff

A pending entry records what the device reported and what NetBox held at
the moment of detection. Between the run and the review, NetBox moves:
somebody sets the serial by hand, creates the interface, assigns the
address. Applying a stale entry then writes a change nobody needs, or
fails on a dependency that has changed underneath it.

**Rediff Selected** (and the per-row **Rediff** button) re-reads the
NetBox side of the selected pending entries. No device is contacted --
the device's own report is already stored -- so a rediff is cheap, needs
no credentials, and works for devices that are currently unreachable.
For each entry it:

- refreshes `current_values` from the live NetBox object, so the Changes
  panel and the Details column show what applying the entry would do
  *now*;
- points the entry at the NetBox object it resolves to, when one exists;
- leaves `detected_values`, `action` and `change_hash` untouched -- those
  record what the run found, which a rediff does not re-collect.

An entry that NetBox already satisfies is marked **applied**. There is
nothing left for the apply handler to write: the serial already matches,
the interface already carries the MAC, the address is already assigned,
or the stale object is already gone. An apply of such an entry would
either write nothing and land on `applied` anyway, or fail on a duplicate
it cannot create twice, so rediff records the outcome directly and the
entry leaves the queue. The `action` is kept as detected, so the row
still reads "Interface xe-0/0/1 changed"; `applied_at` records when the
rediff resolved it.

Some kinds cannot be re-analyzed without the device and are left exactly
as they are, reported as "cannot be re-analyzed without collecting from
the device": cables (both ends of a live topology), L2 circuits, BGP
routers, scopes and peers, and OSPF neighbors. Device serials, chassis
inventory items, modules, interfaces, interface MACs, neighbor MACs, LAG
memberships, IP addresses and VRFs are all re-analyzed.

Rediff is gated on `netbox_facts.apply_factsreport`: it writes to entries.

### Per-row and cross-page selection

Every row carries the shortcuts for its own status -- apply, skip and
rediff on a pending row, retry on a failed one, un-skip on a skipped one
-- so a single entry can be resolved without ticking a checkbox first. A
row button acts on that row only, even when other rows are ticked.

When a tab spans more than one page, ticking the header checkbox reveals
a **Select all N matching entries** option. Submitting with it ticked
sends only the flag: the server re-resolves the selection from the
report, the tab's status, and the filters currently applied to the tab,
so the action covers every matching entry rather than just the visible
page. The transition itself is still gated by status -- a select-all
retry only touches entries that actually failed.

## Skip memory

A skipped entry used to come back, identical, on every later run of the
plan -- which trains reviewers to ignore the queue. Each entry now
carries a `change_hash`: the content identity of the change it proposes,
computed at detect time from the entry kind, the entry label, and the
detected payload.

Before recording an entry, a detect-only run asks whether the same plan
has a **skipped** entry for the same device, kind and hash. If it has,
the entry is not recorded at all, and the run's summary line says so:

```
Run summary: 12 of 12 devices collected; suppressed 7 previously skipped changes
```

The rules that follow from that:

- **Only a skip suppresses.** Applied, failed and pending entries are
  history, not a decision to stop being told.
- **Suppression lasts only while the payload holds still.** The hash
  leaves out what a device reports differently every run without changing
  what an apply would do -- link state, speed, MTU, neighbor age, raw
  command output -- so a flapping interface does not resurface a skipped
  entry, but a new serial, a new LAG parent or a new address does. The
  description of a missing interface is left out for the same reason.
- **Memory is per plan and per device.** Another plan's review decisions,
  and the same change on another device, are different decisions.
- **Un-skipping forgets.** The entry leaves the `skipped` status, so it
  stops suppressing anything; the next run records the change again.
- **Entries recorded before the field existed never suppress.** Their
  hash is blank, and a change with no identity can speak for no later
  change. No backfill is attempted: a hash cannot be reconstructed for a
  payload that was stored without one.
- **Runs that apply as they collect are never suppressed.** A plan with
  `detect_only` off writes to NetBox and records what it wrote;
  suppressing those entries would apply a change and keep no record of
  it.

## Device page integration

Reports are organised by collection run, but operators work device by
device. Two entry points bring the review queue to them.

### The Facts tab

A device the plugin has recorded facts for carries a **Facts** tab, badged
with the number of entries for that device still awaiting a decision. The
tab shows:

- **Pending entries** -- the same table the report tabs use, filtered to
  this device. Entries are reviewed from their report, so the tab is a
  reading view: apply and skip stay on the report page.
- **Last Collected** -- the most recent collection timestamp per collector
  type, taken from the reports that produced this device's own entries. It
  answers "when was this device last seen by an ARP run", not "when did
  some ARP plan last run".
- **Collection Plans** -- the enabled plans whose scope currently resolves
  to this device, with each plan's last run.

The tab is visible to users holding `netbox_facts.view_factsreport`, and
appears only once the plugin holds at least one entry for the device, so it
does not clutter the pages of devices no plan has ever collected. It is
deliberately keyed off "has any entry", not "has a pending entry": a device
that has been collected and is simply clean still shows the tab with a `0`
badge, because that is exactly the device whose freshness and plan-coverage
panels are worth reading.

The listed entries respect object-level permissions; the tab's badge does
not, because NetBox hands a tab badge only the object it is counting for. A
user restricted to a subset of entries can therefore see a badge higher
than the rows below it.

A plan's scope is a set of assignment dimensions rather than a stored
device list, so answering "does this plan cover this device" means
resolving the plan. The tab caps how many enabled plans it resolves for
one page view and says so when the cap is reached, rather than letting a
deployment with hundreds of plans turn a device page into a sweep.

### The dashboard widget

**Pending Facts Changes** is a dashboard widget, available from the widget
picker on the NetBox home page like any other. It shows two numbers -- the
total entries awaiting a decision and the reports holding them -- and both
link to the report list filtered to the reports awaiting review (status
`pending` or `partial`). Counts respect the viewing user's object
permissions.

## REST endpoints

- `GET /api/plugins/facts/factsreports/` -- list/filter reports.
- `GET /api/plugins/facts/factsreports/<id>/` -- single report.
- `POST /api/plugins/facts/factsreports/<id>/apply/` -- apply selected
  pending entries. Body: `{"entries": [pk, ...]}`.
- `POST /api/plugins/facts/factsreports/<id>/skip/` -- bulk-skip selected
  pending entries. Same body.
- `POST /api/plugins/facts/factsreports/<id>/retry/` -- return selected
  failed entries to pending and re-apply them. Same body; responds with
  `{"applied": N, "failed": N}`.
- `POST /api/plugins/facts/factsreports/<id>/unskip/` -- return selected
  skipped entries to pending without applying them. Same body; responds
  with `{"unskipped": N}`.
- `POST /api/plugins/facts/factsreports/<id>/rediff/` -- re-analyze
  selected pending entries against current NetBox state, contacting no
  device. Same body; responds with
  `{"resolved": N, "refreshed": N, "unsupported": N}` -- entries NetBox
  already satisfies (now `applied`), entries whose comparison was
  refreshed, and entries whose kind cannot be re-analyzed without the
  device.
- `GET /api/plugins/facts/factsreportentries/` -- list/filter entries.
- `GET /api/plugins/facts/factsreportentries/<id>/` -- single entry.
- `GET /api/plugins/facts/factsreportdeviceoutcomes/` -- list/filter the
  per-device outcomes of a run.
- `GET /api/plugins/facts/factsreportdeviceoutcomes/<id>/` -- single
  outcome.

The `apply`, `skip`, `retry`, `unskip`, and `rediff` endpoints validate
that all submitted entry PKs belong to the report (returns `400` if not)
and are throttled to 30 requests per minute per user. Each one acts only
on the entries in the status it applies to and ignores the rest, so a
mixed selection is safe.

These five endpoints are plain `POST` actions on the `FactsReport`
viewset, so NetBox's token permission class authorizes them the same way
it authorizes any other write: `POST` requires `netbox_facts.add_factsreport`.
A token or user with only `view_factsreport` gets `403`. This is the
standard REST mapping, not the UI's `apply_factsreport` custom permission
-- the two are independent, so granting one does not grant the other.
The `CollectionPlan` run endpoint
(`POST /api/plugins/facts/collectionplans/<id>/run/`) follows the same
rule against its own model's `add_collectionplan` permission,
independently of the UI's `run_collector` permission.

The entry endpoint is read-only: entries are produced by a collection run
and resolved through the report-level lifecycle actions, never created or
edited directly. It is how an API client discovers the entry PKs to pass
in those request bodies, for example:

```
GET /api/plugins/facts/factsreportentries/?report=12&status=pending
```

Supported filters are `q`, `report`, `action`, `status`,
`collector_type`, `entry_kind`, and `device`. `q` matches a substring of
`object_repr` or of the device name; `action`, `status`,
`collector_type`, `entry_kind`, and `device` accept multiple values
(repeat the parameter). Results are limited to the entries the requesting
user is permitted to view.

The outcome endpoint is read-only for the same reason: outcomes are
written once, when a run finalizes its report. Its filters are `q`,
`report`, `outcome`, and `device`, where `q` matches a substring of the
device name or of the recorded message, and `outcome` and `device` accept
multiple values. It answers the device-side question an entry list cannot:

```
GET /api/plugins/facts/factsreportdeviceoutcomes/?report=12&outcome=unreachable
```

A report's own representation carries the same counts as the report page:
`device_count`, `device_ok_count`, `device_failed_count` and
`device_skipped_count`, all read-only.

## GraphQL

The plugin contributes five object types to NetBox's GraphQL schema. Type
names share a global namespace with core and every other plugin, so each
one carries a `Facts` prefix:

| Type | Query fields |
|---|---|
| `FactsMACAddressType` | `facts_mac_address`, `facts_mac_address_list` |
| `FactsMACVendorType` | `facts_mac_vendor`, `facts_mac_vendor_list` |
| `FactsCollectionPlanType` | `facts_collection_plan`, `facts_collection_plan_list` |
| `FactsReportType` | `facts_report`, `facts_report_list` |
| `FactsReportEntryType` | `facts_report_entry`, `facts_report_entry_list` |

`napalm_args` is excluded from `FactsCollectionPlanType`: it holds
connection credentials, which are never exposed through GraphQL. Queries
are filtered by the requesting user's object permissions, the same as the
REST endpoints.

## Filters

The list view supports these filters via `FactsReportFilterSet`:

- `q` -- substring match on `collection_plan__name`.
- `collection_plan` -- one or more plan IDs.
- `status` -- one or more `ReportStatusChoices` values.

The entry tabs (within a report) support `q` -- a substring match on
`object_repr` or on the device name -- plus `device`, `action`, `status`,
`collector_type`, and `entry_kind`, via `FactsReportEntryFilterSet` and
the filter form each tab renders.

The Devices tab filters through `FactsReportDeviceOutcomeFilterSet` on
`q`, `report`, `outcome`, and `device`, taken from the URL; unlike the
entry tabs it renders no filter form of its own, so narrowing it means
appending the parameter (for example `?outcome=unreachable`).

All three filtersets build on NetBox's `BaseFilterSet`, so saved filters
and the standard lookup expressions apply. None builds on
`NetBoxModelFilterSet`: reports, entries, and outcomes are plain models
with no tags, custom fields, or change log for it to filter on.

## Retention

Reports are kept forever unless retention is enabled. Setting
`report_retention_days` to a positive number of days in
`PLUGINS_CONFIG["netbox_facts"]` activates the **Facts Report Retention**
system job, which runs daily and deletes reports created more than that many
days ago, along with their entries.

Reports that still hold at least one `pending` entry are exempt regardless of
age, so retention never discards work awaiting review. Apply or skip the
outstanding entries and the report becomes eligible on the next pass. See
[Configuration](../getting-started/configuration.md) for the setting itself.
