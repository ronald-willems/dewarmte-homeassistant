# Project scope

What this integration is for, and what it deliberately leaves to the DeWarmte app. `scripts/dewarmte-watch.py triage` sends this file to Claude with every upstream change, so the verdicts follow it. Edit this file to change how changes are judged; don't add special cases to the script.

## Purpose

Let a DeWarmte owner **monitor and control their heat pump from Home Assistant**, so it can take part in dashboards, the Energy dashboard and automations alongside the rest of the house. Supported products: Pomp AO, Pomp MP, Pomp T and Heatcycle. New products should get support from this integration. Every product on the MyDeWarmte account becomes a device. 

The integration is a client of the same API the official web app (mydewarmte.com) uses. It never replaces the app: account management, onboarding and anything that needs a person in the loop stays there.

## How an upstream change is judged

Each change in the DeWarmte web app or API gets one verdict.

### Bug: a breaking change for us

Something we read or write was removed, renamed, retyped or restricted upstream, so the integration fails or silently shows wrong values. Examples: a settings field we parse disappeared, an enum value we send is no longer accepted, an endpoint we call moved. A bug always needs an issue, whatever the fit.

A change that merely touches a name we also use is not automatically a bug. Check whether our code actually depends on the part that changed.

### Enhancement: something new upstream that we could support

Rated by how well it fits the purpose:

- **core**: monitoring or control of the pump that HA users expect and can automate on. New measurements (temperatures, power, flow, states), new settings on an existing settings screen, new device types or pump capabilities, and fields that make an existing entity more correct. Examples from the past: legionella protection settings (#29), the settings state (#30), the operating state (#28).
- **good**: useful and fits the entity model, but fewer users benefit or the value is indirect. Diagnostics, extra attributes of an existing feature, energy or history data in a new shape.
- **marginal**: technically possible, but niche, already covered by another HA integration, or awkward to model as entities. Usually no issue unless users ask for it.
- **out_of_scope**: belongs in the web app, not in HA. Account and profile management, onboarding, terms, invoices and subscriptions, installer and support flows, OAuth connections to third parties, marketing, feedback forms, app navigation and UI-only features. No issue.

### No issue

The change adds no capability a user could see and breaks nothing for us: web app internals (routes, analytics, remote config, Firebase, feature flags, translations), refactors that read the same data differently, or a field we already handle correctly. Most diffs after a DeWarmte deploy are mostly this. Saying "no issue" is the expected outcome for noise; don't draft an issue just because something changed.

The line between this and `enhancement` + `out_of_scope`: a new user-facing feature of the web app (a form, a screen, a flow) is an enhancement, even when it is out of scope, so the triage report shows it was considered. Plumbing that serves no feature of its own is `no_issue`.

## Decisions already made

Don't propose these again unless the upstream change removes the reason they were declined.

- **Cooling schedules** (#31, not planned): read-only exposure adds nothing an automation can act on, and writing them needs undocumented validation rules. The web app owns schedules; we pass `cooling_schedules` back unchanged on cooling writes.
- **Tado rooms and connection** (#32, not planned): the official HA Tado integration already provides the rooms, with control. Connecting Tado needs terms and an OAuth redirect, which belongs in the web app.
- **Pump nickname as device name** (#33, won't do): changes default entity ids for new installs; renaming the device in HA does the same job.
- **Heating preference and hybrid heating screens** (#34): investigated and documented. New fields on these screens are enhancements of a known feature, not new features.

## Constraints that shape the work

These come from `AGENTS.md` and matter when judging effort and risk:

- Entity unique ids (`{device_id}_{key}`) must stay stable, because automations from users depend on it. When DeWarmte renames a field, we map it at the API layer instead of renaming the entity.
- No defensive code for payloads nobody has seen. A change justified only by a guess about other users' accounts waits for evidence.
- Writes go through the settings endpoints; the official web app's write bodies (`docs/WEBAPP_SCHEMA.md`) are the reference.
- Device-type gating (AO/MP/PT/HC) must keep working for pump types we cannot test.
