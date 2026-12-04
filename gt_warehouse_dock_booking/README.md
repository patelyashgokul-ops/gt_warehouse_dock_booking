# Warehouse Dock Booking

Golok Technology · `gt_warehouse_dock_booking` · 20.0.6.0.0 · USD 129 · OPL-1

Coordinate loading and unloading appointments, physical dock occupancy, vehicle
milestones and warehouse performance in Odoo 20 Community. Replace disconnected
appointment sheets with shared schedules and an auditable operational workflow.

## Requirements and installation

Use Odoo 20 Community with standard Inventory, Mail and Web modules. No Enterprise
module or additional addon is required. PDF reports need a working Odoo-supported
wkhtmltopdf installation. Configure an outgoing mail server before enabling email.

1. Back up your database and filestore. Test installation on a staging database.
2. Extract the delivered archive into an addons directory: it must contain one
   `gt_warehouse_dock_booking` folder with its manifest directly inside.
3. Add that parent directory to the server's addons path and restart Odoo.
4. Update the Apps list and install **Warehouse Dock Booking**.
5. An administrator assigns the appropriate Warehouse Dock Booking groups to users.
6. Open the application and configure a warehouse schedule and its physical doors.

Production installation does not require demo data. Configure each company's
warehouses before allowing schedulers to confirm appointments.

## Access groups

| Group | Main responsibilities |
|---|---|
| Scheduler | Create drafts, confirm, reschedule and cancel before arrival |
| Gate Operator | Register vehicle arrival and departure |
| Dock Operator | Start and complete physical loading/unloading |
| Manager | Configuration, all operational roles, no-show closure, audited corrections, notifications, dashboard and reports |

Users may combine roles. A Manager inherits the other three roles. Standard
Inventory access is separate: grant only the stock permissions needed for linked
receipts/deliveries. An addon role alone does not grant unrestricted stock access.
Records are restricted to the user's authorized and currently active companies.
Select the appropriate companies in Odoo before working on their appointments.

## Warehouse and dock setup

Under **Configuration → Warehouse Schedules**, select a standard warehouse, its
company and a valid IANA timezone. Add working periods for each open weekday.
Missing weekdays are closed. Use separate periods for breaks. For an overnight
shift such as Monday 22:00–Tuesday 06:00, enter Monday 22:00–24:00 and Tuesday
00:00–06:00. Intervals cannot overlap and use minute precision. Ambiguous or
nonexistent daylight-saving working endpoints are treated as closed; review those
days in advance. Set arrival grace, no-show grace and waiting-alert thresholds.

Under **Configuration → Dock Doors**, create one record per physical vehicle bay.
Choose Loading, Unloading or Both. Codes are unique within a warehouse, including
archived doors. An optional internal stock location must belong to that warehouse.
Archive configuration instead of deleting it. Configuration changes cannot
invalidate future reserved appointments or active physical operations.

Under **Maintenance Blocks**, set a door, valid start/end and meaningful reason.
Active blocks prevent incompatible reservations and operation starts. Archive a
block only when the unavailability has actually ended or was withdrawn.

Odoo stores timestamps in UTC. Standard calendar/form inputs follow the user's
display timezone. Appointment rows also identify warehouse-local time; dashboard
date filters use each warehouse's timezone. Reports identify their period, cutoff
and timestamp conventions. Keep user and warehouse timezones deliberate.

## Scheduling appointments

Create an appointment in **Scheduling → All Appointments**. Select its company,
warehouse, compatible dock, loading/unloading type, planned interval and vehicle
registration. Driver, trailer, carrier, transport references and notes are optional.
Drafts do not reserve capacity. Availability is advisory until confirmation.

Confirm to reserve the slot. The server rechecks working hours, maintenance,
compatibility, existing bookings and any linked transfers. Adjacent slots are
allowed; overlapping reservations on one physical door are rejected.

Use **Reschedule** on a confirmed appointment, choose its new door/time and enter
a reason. Rescheduling is atomic and preserves old/new snapshots. If the dialog
is stale, close it, refresh the appointment and open a new dialog. Use **Cancel**
with a reason before arrival to release the reservation. Departed/completed history
retains its approved planned reservation; cancellation and finalized no-show
release theirs. Terminal appointments cannot be reopened.

For an unplanned vehicle, select **Walk-in** and follow the same confirmation and
capacity checks. A walk-in has no capacity or security bypass.

## Inventory links

Link authorized standard receipts or deliveries from the same warehouse/company
and appropriate direction. One transfer cannot belong to two active appointments.
Historical associations remain after exclusivity is released. Cancelled or changed
transfers need review; a Manager with the necessary Inventory access can acknowledge
the specific cancelled-transfer issue before operation start where supported.

An appointment does **not** automatically validate, cancel or modify a stock
transfer. Standard Inventory processing remains separate. Completing a stock
transfer does not release a physically occupied dock.

## Vehicle workflow

`Draft → Confirmed → Arrived → In Progress → Operation Completed → Departed`

1. The Gate Operator verifies the vehicle and registers arrival. Early and late
   arrival are recorded as actual facts; eligible no-show candidates can still arrive.
2. The Dock Operator starts loading/unloading when the physical door is clear.
   The server acquires occupancy and rejects another operation on that door.
3. Complete the operation **only when the physical dock has been cleared**. This
   releases occupancy; it does not mean the vehicle has left the premises.
4. The Gate Operator registers departure after completion.

A planned slot ending does **not** release physical occupancy. If Truck A remains
in progress beyond 10:00, Truck B cannot start at 10:15 on that door. After A clears
and completes, B can start subject to current checks. Starting outside working
hours or in another planned slot requires a Manager's recorded reason. Active
maintenance, physical occupancy and company rules cannot be overridden.

The MVP has no post-arrival abort/reversal workflow. If a vehicle cannot complete,
retain the truthful lifecycle and coordinate with a Manager/support. Do not create
false completion timestamps, edit the database or reopen terminal appointments.

## Timing, alerts and corrections

Waiting = operation start − arrival; operation = end − start; turnaround =
departure − arrival. Arrival/start delay and dock overrun are measured against
the corresponding planned boundary. For arrival 08:45, start 09:10, end 10:20,
departure 10:35 against 09:00–10:00, results are 25/70/110 minutes, zero arrival
delay, 10-minute start delay and 20-minute overrun. Live unfinished durations are
separate from finalized samples; missing history is not a completed zero sample.

Use **Operations** queues for waiting vehicles, in-progress operations, awaiting
departure and exceptions. Refresh after changes. Late arrival, excessive waiting,
overrun and no-show eligibility are monitoring conditions. No-show closure is an
explicit Manager action with a reason; cron never fabricates a lifecycle event.

Managers use the correction wizard for existing actual timestamps and permitted
vehicle/driver/carrier details. Review proposed changes, enter a reason and apply.
Chronology, future-time and historical occupancy checks remain enforced. Corrections
preserve immutable before/after audit events and do not reverse lifecycle state.

## Workspace, calendar and Kanban

The workspace shows the selected reservation interval alongside current waiting,
occupancy and exception queues. Select the warehouse and refresh. Calendar dates
use your display timezone; use the rescheduling action to change confirmed slots.
Kanban shows operational states. Moving a card cannot bypass lifecycle actions.

## Notifications

Managers configure warehouse notification settings, authorized recipients,
internal activities and optional external email recipients. Start with email
disabled, validate recipient company/scope, then enable only required events.
Monitor and preparation scheduled actions run every five minutes in bounded
batches; large queues may need additional runs. Refresh screens manually.

Notification history distinguishes preparation, queued mail, SMTP acceptance,
failed and skipped outcomes. SMTP acceptance does not prove inbox delivery.
Activities and event intents are deduplicated. Manager retry is limited to failed
preparation with no previously queued message; uncertain dispatch requires mail
administrator review. Do not repeatedly create or resend messages to guess delivery.

## Dashboard, reports and utilization

Managers open **Dashboard → Warehouse Dock Control Center**. Choose company,
warehouses, doors, dates and business filters, then Refresh. Drill-down and Print
use the last successful scope. Current physical conditions are separate from the
historical planned-start cohort. Cancelled/no-show counts, eligible duration
samples and missing-policy warnings explain the denominators.

Actual utilization = occupied working minutes ÷ available working minutes × 100.
Available time excludes unioned maintenance and future unelapsed hours. Occupancy
is intersected with available intervals. Combined percentages use summed minutes,
not the average of door percentages: 360/480 plus 120/240 gives 66.67%, not 62.5%.
Carrier/operation filters show their share of total physical capacity.

Effective configuration history starts when captured; it is never reconstructed
from today's settings. Periods with incomplete historical coverage show N/A with
an explanation. Archived doors and known historical revisions remain relevant.
This is current corrected truth, not historical as-of-state replay.

Native pivot/graph provide additive totals and eligible sample counts. Their date
grouping follows user timezone; warehouse-local weighted ratios belong in the
dashboard and PDF reports. Print Daily Dock Operations, Dock Utilization or Vehicle
Waiting & Turnaround through **Reporting → Print Operational Report**.

Interactive analytics are bounded to 366 days, 10,000 booking rows, 500 doors and
20,000 capacity revisions per request. Narrow filters when asked; dropdown identity
options are bounded to 1,000. No production throughput guarantee is made.

## Scope

No public carrier portal, full yard management, GPS/ANPR/weighbridge integration,
detention invoicing, automatic stock validation, AI scheduling, Enterprise Gantt,
labour optimization or automatic no-show closure is included. Physical capacity is
one vehicle per configured door. Results depend on operational discipline and
accurate configuration.

## Troubleshooting and support

| Symptom | Check and safe action |
|---|---|
| No compatible door | Check warehouse, direction, active doors, schedule, reservations and maintenance; choose another valid interval |
| Overlap rejected | Inspect confirmed/history reservations for that door; reschedule or cancel only a legitimately cancelled pre-arrival appointment |
| Outside hours / schedule missing | Manager reviews warehouse timezone, open weekdays and split overnight periods; save a valid schedule |
| Maintenance rejection | Verify door and effective dates; reschedule, or have the Manager correct genuinely incorrect configuration |
| Dock occupied | Inspect the in-progress appointment and physical bay; complete only after it is cleared |
| No-show unavailable | Check confirmed state, elapsed frozen grace and Manager role; record arrival if the vehicle actually arrived |
| Unauthorized action | Administrator checks role and active companies; stock links also require appropriate Inventory access |
| Transfer already linked / invalid | Inspect the other active appointment, company, warehouse, direction and transfer state; resolve the real conflict |
| Missing email recipient | Manager checks enabled settings, authorized recipients, partner email and company scope |
| Queue failure | Review sanitized notification history and outgoing mail configuration; retry only eligible preparation, ask mail administrator about dispatch |
| Utilization N/A | Check coverage explanation, baseline, working periods and denominator; choose a fully covered elapsed period |
| Historical capacity incomplete | Retain N/A; do not backdate an invented schedule |
| PDF unavailable | Administrator verifies supported wkhtmltopdf, report server access and server logs; retry a smaller authorized report |
| Upgrade failed | Stop rollout, retain logs, restore tested database/filestore backup and contact support |

If a check does not resolve the issue, contact **Golok Technology** at
[patelyash.gokul@gmail.com](mailto:patelyash.gokul@gmail.com?subject=Support%20Request%20-%20Warehouse%20Dock%20Booking).
Provide addon/Odoo versions, sanitized error logs, the affected screen and steps
to reproduce. Never send passwords, API secrets, private credentials or unnecessary
complete production database copies.

## Upgrades and removal

Back up database and filestore together; rehearse every upgrade on staging using
the same source, dependencies and package. Replace the addon folder, restart and
upgrade through supported Odoo mechanisms. Confirm active occupancy, reservations,
history, notifications and reports before reopening scheduling.

Normal uninstallation can remove addon configuration, appointments and audit data.
Export required records and take a backup first. Reinstallation does not recover
deleted addon history. Standard Inventory records must remain intact.

## Demo

[Request a Demo](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Warehouse%20Dock%20Booking&body=Hello%20Golok%20Technology%2C%0D%0A%0D%0AI%20would%20like%20to%20schedule%20a%20demonstration%20of%20Warehouse%20Dock%20Booking.%0D%0A%0D%0ACompany%3A%0D%0ANumber%20of%20warehouses%3A%0D%0ANumber%20of%20loading%2Funloading%20docks%3A%0D%0APreferred%20demonstration%20time%3A%0D%0A%0D%0AThank%20you.)
