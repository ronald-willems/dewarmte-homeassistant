# Agents.md (for AI coding agents)

This repository is a Home Assistant **custom integration** for DeWarmte (`custom_components/dewarmte`). Future agent work should follow Home Assistant’s developer best practices and keep CI (HACS + hassfest) green.

## Repository map (high-signal)

- `custom_components/dewarmte/`
  - `manifest.json`: integration metadata, requirements, config flow enabled.
  - `__init__.py`: integration setup, creates `DeWarmteDataUpdateCoordinator` per discovered device.
  - `config_flow.py`: UI setup flow (username/password + update interval).
  - Platforms: `sensor.py`, `binary_sensor.py`, `number.py`, `select.py`, `switch.py`, `climate.py`
  - `api/`: DeWarmte API client (`aiohttp`), auth, OpenAPI spec, models.
  - `translations/en.json`: strings for config flow / UI.
- CI:
  - `.github/workflows/hassfest.yaml`: runs Home Assistant hassfest validation.
  - `.github/workflows/validate.yaml`: runs HACS action validation.
  - `.github/workflows/release-check.yaml`: fails when a release tag does not match the `manifest.json` version.
- Docs/tests:
  - `docs/README.md`
  - `docs/WEBAPP_SCHEMA.md`: what the official web app requires from the settings API (required vs nullable fields, write bodies) — the reference when a user's payload differs from yours.
  - `tests/README.md` (includes optional “real website” scripts using `tests/secrets.yaml`)

## Non-negotiables (Home Assistant best practices)

Before implementing anything, read the relevant Home Assistant developer docs and follow them exactly:

- **Integration file structure**: `https://developers.home-assistant.io/docs/creating_integration_file_structure/`
- **Integration manifest**: `https://developers.home-assistant.io/docs/creating_integration_manifest/`
- **Config flows**: `https://developers.home-assistant.io/docs/config_entries_config_flow_handler/`
- **Fetching data / DataUpdateCoordinator**: `https://developers.home-assistant.io/docs/integration_fetching_data/`
- **Blocking operations with asyncio**: `https://developers.home-assistant.io/docs/asyncio_blocking_operations/`
- **Entity model & rules (no I/O in properties, unique_id patterns, device_info, etc.)**: `https://developers.home-assistant.io/docs/core/entity/`
- **Platform specifics (when changing entity behavior)**:
  - Climate: `https://developers.home-assistant.io/docs/core/entity/climate/`
  - Binary sensor: `https://developers.home-assistant.io/docs/core/entity/binary-sensor/`

### Async + I/O rules (must follow)

- **Never block the event loop**. No `time.sleep`, no synchronous network I/O, no disk I/O in async context. If something is blocking, use `await hass.async_add_executor_job(...)` as per the asyncio blocking guide.
- **Prefer async-native libraries** (this integration already uses `aiohttp` internally). Avoid adding new synchronous HTTP usage.
- **No network calls in entity properties**. Properties (like `native_value`, `is_on`, `current_option`, etc.) must return in-memory values (usually from coordinator data / cached settings).

## Integration-specific constraints (read this before changing code)

- **Multi-device setup**: `async_setup_entry` discovers devices and creates **one coordinator per device**, stored as a list in `hass.data[DOMAIN][entry.entry_id]`. Several platforms accept both a list and a single coordinator for backward compatibility—preserve this behavior unless you migrate it carefully.
- **Coordinator responsibilities**:
  - Polling returns `StatusData` via `_async_update_data`.
  - Settings are currently cached on the coordinator as `_cached_settings` for some device types.
  - Entities should read from `coordinator.data` and/or cached settings only.
- **Unique IDs must remain stable**: current entities use `f"{device_id}_{key}"`. If you rename keys, entity ids may change (breaking user dashboards/automations). If you must change entity identity, implement a migration strategy.
  - Precedent: when DeWarmte renamed the API field `cooling_thermostat_type` → `thermostat_type`, we kept the internal name (and entity key) `cooling_thermostat_type` and translated only at the API boundary (`from_api_response` reads `thermostat_type`; the cooling POST writes it back). Prefer this "map at the API layer" pattern over renaming entities.
- **Be careful with “AO/MP/PT/HC” device-type gating**: platforms filter entities based on `device.device_type` and some also check `product_id.startswith(("AO ", "MP ", "PT "))`. Maintain backward compatibility unless you can prove it’s safe.
- **Don’t store secrets**: test scripts may use a local `tests/secrets.yaml`. Never commit credentials; avoid printing secrets to logs.

## When editing config flow

Use the config flow docs as the source of truth:

- Support reauth/unique_id patterns where applicable (see `config_entries_config_flow_handler` docs).
- Ensure errors map to translation keys in `custom_components/dewarmte/translations/en.json`.
- Avoid calling “private” methods across modules unless there’s no alternative (e.g., avoid relying on internal auth methods unless you have to).

## When editing entities

Follow entity docs and platform docs:

- Use `CoordinatorEntity` for coordinator-driven updates.
- Keep entity properties cheap and deterministic; update state in `_handle_coordinator_update` only when needed.
- Set `_attr_has_entity_name = True` (already common here) and ensure `_attr_device_info` is set for device registry consistency.
- Entity names are set directly (`name=` in descriptions or `_attr_name`); `translations/en.json` covers the config/options flow, not entity names.

## Local dev loop: test → deploy → read logs

This section captures the working commands + gotchas so you don't rediscover them. Config lives in `tests/secrets.yaml` (DeWarmte creds), root `secrets.yaml` (`ha_samba_*`, `ha_api_token`), and `deploy.local.yaml` (`ha_samba_host`, `ha_api_url`). Use the repo `.venv`.

**1. Unit tests**
```bash
python -m pip install -r requirements_test.txt   # includes pytest-socket (conftest needs it)
python -m pytest tests/ -q
```
- `conftest.py` blocks sockets for mock tests; `--use-real-website` enables live calls.
- Stub style: `FakeResponse` / `RecordingSession` (records POST bodies) / `StubAuth` — see `tests/test_cooling_settings.py`.

**2. Verify parsing against the LIVE API (read-only, no writes)**
```bash
python scripts/probe-dewarmte-api.py
```
Logs in with `tests/secrets.yaml` and runs real responses through the actual client/parsers. **Run this first whenever users report breakage after a DeWarmte-side change** — a `settings parsed: FAILED` means the response schema shifted.

**3. Deploy to a real Home Assistant (SMB upload + restart)**
```bash
bash scripts/deploy-homeassistant.sh && bash scripts/ha-wait-ready.sh
```
- **Gotcha:** after the restart the API returns 200 within ~2s while only ~12 entities exist (early boot). Do **not** inspect entities yet — `ha-wait-ready.sh` polls until the entity count stabilizes (~25-30s).

**4. Read logs**
```bash
bash scripts/ha-logs.sh            # recent lines mentioning dewarmte
bash scripts/ha-logs.sh writes     # settings-write trail (POST bodies + responses/errors)
```
- **Gotcha:** `/api/error_log` returns 404 here and there is no writable `/config/home-assistant.log` (Core logs to the journal). The scripts read `/api/hassio/core/logs` via the long-lived token, which includes the integration's DEBUG lines.
- The client already logs at DEBUG (request URLs + bodies). To force the level at runtime (resets on restart):
  `POST /api/services/logger/set_level` body `{"custom_components.dewarmte":"debug"}`.
- A HAR file cannot capture HA's traffic (HA is a backend, not a browser); use the logs. HARs only capture the mydewarmte.com web app in a browser.

**4b. Check the imported energy history (read-only)**
```bash
python scripts/ha-energy-history.py totals                    # kWh per dewarmte: series + metadata
python scripts/ha-energy-history.py dst                       # stored hours on DST days: 23/25 (0 = no portal data)
python scripts/ha-energy-history.py align 2026-10-31 [day…]   # imported hours vs the live energy sensor
python scripts/ha-energy-history.py status                    # bell notification + options-screen status line
```
- `align` is the check for hour-shift bugs: matching hours differ by a few hundredths of a kWh, a shifted series by about the hour's whole consumption.
- Delete and re-import are not scripted: drive them through Configure → Energy history import, as a user would.

**5. Check what the official client expects**
```bash
python scripts/extract-webapp-schema.py            # required/nullable per field + write bodies
python scripts/extract-webapp-schema.py --dump     # + the raw deserializer
```
The web app at `mydewarmte.com` is a Flutter app, so `main.dart.js` contains the official client's own settings model. The script pulls out which fields it treats as required, which it accepts as null, and what it POSTs to each `settings/*` endpoint, and compares that against our `from_api_response`. Needs no credentials.

- **Use it when** a user reports breakage you cannot reproduce on your own account (e.g. a pump type or capability you don't own). If the official app requires a field, the API must be sending it — otherwise the web app would break for those users too, which is strong evidence against "the API omits this for my setup".
- Findings are written up in `docs/WEBAPP_SCHEMA.md` (with the bundle's sha256/date) and folded into `api/openapi.yaml`. Re-run the script and update both when the hash no longer matches.
- **Never commit `main.dart.js`**: 6+ MB of minified output, re-minified on every DeWarmte deploy, so symbol names (`u0`, `A.md`, `B.K6`) change and diffs are noise. The parsers in `scripts/webapp_bundle.py` hardcode none of them — they find models by the field names they read and detect the two dart2js helpers they need (map index, map literal) per bundle. Downloaded bundles live in the gitignored `.cache/dewarmte-watch/bundles/`.

**6. Watch for upstream changes before users report them**
```bash
python scripts/dewarmte-watch.py run            # fetch → snapshot → diff → Claude triage
python scripts/dewarmte-watch.py triage --show-prompt   # what Claude is asked, free
python scripts/dewarmte-watch.py diff           # changes vs the committed snapshot
python scripts/dewarmte-watch.py diff --base v2.4.3
python scripts/dewarmte-watch.py file-issues    # dry run; --yes creates them
```
DeWarmte ships features silently; this turns their deploys into a reviewable diff. `snapshots/` holds sorted, one-item-per-line text extracted from the bundle (API endpoints, write bodies, fields read per model, enum vocabularies, the settings model) and, when `tests/secrets.yaml` exists, from the live API (response key paths and `OPTIONS` choices — never values or device ids). The files are the diff tool: `git diff snapshots/` is the review, and committing `snapshots/` records that a version was looked at.
- `run` stops early when the bundle's Last-Modified and size match `snapshots/bundle.json`; `--force` overrides.
- `triage` groups the changes per topic (all sections a feature like `legionella` touches, together) and asks Claude, via headless Claude Code (`claude -p`, read-only Read/Grep/Glob in this repo, structured JSON output), for a verdict per topic: `bug` (breaking upstream change), `enhancement` with a fit of `core` / `good` / `marginal` / `out_of_scope`, or `no_issue`, plus whether an issue is needed. The rules it judges by are in `docs/PROJECT_SCOPE.md` (purpose, fit definitions, declined decisions like #31–#33); edit that file to steer the triage, not the script. Every verdict goes to `.cache/dewarmte-watch/triage.md`; only topics that need an issue get a draft in `.cache/dewarmte-watch/issues/`.
- Verdicts are cached per change set in `.cache/dewarmte-watch/triage/`, so reruns are free and a deleted (rejected) draft is never drafted again; `--retriage` asks again. Default model is the `opus` alias (newest Opus the installed CLI supports; `--model` overrides). A call costs about $0.10–0.50 in API-equivalent usage.
- Delete a draft to reject it; `file-issues --yes` posts the rest with `upstream-change` plus `bug` or `enhancement` and a `fit:<fit>` label (created on first use), moves each to `issues/filed/` with its URL, and never files the same change set twice (marker comment in the body).
- Deterministic vs AI: the diff, the topic grouping and the keys are plain code; the script also hands Claude computed facts (which names our code uses, at which `path:line`), but generic names like `title` or `request` give false hits, so the verdict is Claude's after checking the code.
- Flutter upgrades change the bundle hash without changing any section; that shows as "bundle changed, no snapshot changes" and only `bundle.json` needs committing.
- All logic lives in the script so a later GitHub Actions cron is glue only: run `fetch` + `snapshot --no-api` + `diff`, open a PR with the snapshot change, then `triage` and `file-issues` locally (triage needs a Claude Code login).

**Which values does a settings field accept?** The backend is Django REST Framework, so an authenticated `OPTIONS` on a write endpoint returns the field metadata — including the authoritative list of choices, without writing anything:

```
OPTIONS /v1/customer/products/{deviceId}/settings/cooling/
  -> actions.POST.cooling_control_mode.choices = [scheduled, thermostat, heating_only, cooling_only]
```

Use this before assuming an enum value is valid: these vocabularies change (`manual` was retired around May 2025, `forced` some time after — see the `cooling_control_mode` note in `openapi.yaml`). Only the write endpoints expose `actions`; `OPTIONS` on the read-only `settings/` returns nothing useful.

## When a user reports a bug

Users of this integration run hardware and accounts we cannot see: other pump types, other capabilities, other HA versions, installs updated through HACS rather than from source. That makes reports valuable and unverifiable at the same time. Work them in this order.

- **A report is a hypothesis, not a diagnosis.** Separate what the user *observed* (an error line, an entity stuck at `unknown`) from what they *concluded* ("the API must omit this field for my setup"). The observation is evidence; the conclusion is a guess, however confidently written and however plausible it sounds. Reporters usually have not read the source.
- **Prove the mechanism before changing anything.** You must be able to point at the line in the released code that produces the exact reported symptom. If you cannot explain how that version produces that error, you do not understand the bug yet, and any fix is a guess dressed as a fix. `git show <tag>:<file>` and a diff between the working and broken tags are usually enough to confirm or kill a theory in minutes.
- **Verify they are running the code they think they are.** A reported version number is metadata, not proof of what sits on disk — updates can fail partially, and rollbacks may not restore what the user expects. If a symptom is *impossible* for the source at that tag, suspect the install first and ask for a clean reinstall.
- **Ask for raw evidence, not more opinion.** Request the exact log line and the payload behind it (`custom_components.dewarmte: debug`, then the `Operation settings data:` line), and name the lines you want so the user doesn't have to guess. One payload usually ends the discussion faster than a round of theorising.
- **Use the evidence sources that don't need their hardware.** `scripts/probe-dewarmte-api.py` (does the live API still parse?), `scripts/extract-webapp-schema.py` + `docs/WEBAPP_SCHEMA.md` (what does the official client require?), and `OPTIONS` on a write endpoint (which values are valid?). If the official web app requires a field, the API sends it — that alone refutes most "the API omits X for my setup" theories.
- **Do not write defensive code "just to be safe".** Tolerance for a payload nobody has ever seen is permanent complexity paid for with a guess, and it usually has to stay forever because no one can prove it is unneeded. No evidence, no change.
- **Loud, specific failures are an asset — don't trade them away.** An exception naming the exact field is what makes a report diagnosable at all. Replacing strict access with silent fallbacks converts a precise failure into a vague one and makes the *next* report harder to solve. Prefer making a failure more visible (log level, error text) over making it survivable.
- **Separate the two kinds of fix.** A change justified independently of the report — better logging, a genuinely missing guard — can land immediately. A change that only makes sense if the report's hypothesis is true must wait for evidence. Say which kind you are proposing.
- **Close the loop in public.** If it turns out not to be a bug, say so on the issue with the reasoning and the actual cause. The next person to search that error message should land on the answer, not on an open issue that implies the code is broken.

## Testing and validation (local)

This repo’s CI runs:

- **hassfest** (metadata/manifest checks)
- **HACS action** (HACS validation rules)

Suggested local checks:

- Install deps:
  - `python -m pip install -r requirements.txt`
  - `python -m pip install -r requirements_test.txt`
- Run tests:
  - `pytest -v`

Notes:

- `tests/README.md` describes optional scripts that hit the real DeWarmte service using a local `tests/secrets.yaml`. These are for manual verification only.

## Commits

Work directly on `main` by default: this repo has a single developer, so feature branches only add a merge step. Use a branch only when asked to, or for experimental work that may be abandoned. This overrides any generic "branch first when on the default branch" guidance.

**Never commit or push unless the maintainer explicitly asks for it in the current request.** The maintainer reviews every code change in the working tree before it is committed. In practice:

- After making changes, stop and leave them uncommitted. Summarise what changed and where; the maintainer runs `git diff` and decides.
- A "commit it" covers only the changes on disk at that moment. Any later change, however small (a follow-up fix, a doc tweak, a rename), is uncommitted again until the maintainer says so. Do not infer permission from an earlier approval, from the size of the change, or from the fact that it finishes work the maintainer asked for.
- Agents don't run `git push` unless explicitaly asked; normally the maintainer pushes.

When the work belongs to a GitHub issue, start the commit subject with the issue number. This applies to feature requests as well as bugs:

```
#28: Add Operating State sensor
```

- Every commit made for that issue gets the prefix, not only the final one. The release notes are built from `git log <last tag>..HEAD`, and the prefix links each change to its issue there and on GitHub.
- Commit with `git commit -m "#28: ..."` (or `-F file`). Git treats lines starting with `#` as comments when it opens an editor (plain `git commit`, `--amend`, interactive rebase) and silently strips them, which takes the subject with them. If you must edit such a message, pass `--cleanup=whitespace`.
- Work that has no issue gets no prefix. Don't invent one.

## Releasing

Releases are made from `main` with `scripts/release.sh`, never by hand. HACS offers users the GitHub release tag, while Home Assistant shows the `manifest.json` version, so the two must match. The script makes sure they do.

```bash
scripts/release.sh 2.3.7 --title "Short title" --notes-file /path/to/notes.md [--prerelease] [--draft]
```

The script refuses to run unless you are on `main`, the tree is clean, `main` is not behind `origin`, the tag is new, the version is higher than the manifest's, and the tests pass. It then bumps `manifest.json`, commits `Release vX.Y.Z`, tags, pushes `main` and the tag, and runs `gh release create`. `release-check.yaml` fails the build if a tag ever disagrees with the manifest.

- **Don't bump the version in feature commits or on branches.** The release commit is the only place the version changes.
- **Agents: draft the title and notes, then stop for review.** Base them on `git log <last tag>..HEAD` and the linked issues. Check `gh release list` so you don't repeat what an earlier release already shipped. Write the notes in the scratchpad (not the repo) and show them to the maintainer. Run the script only after they approve, passing `--yes`, since the prompt can't be answered from an agent shell.
- **Style of previous releases:** a short title naming the main change (e.g. "Fixed Energy Sensors"), then a few bullets written for users: what changed for them, any requirement or caveat, and the issue reference (`#24`).
- Use `--prerelease` only for risky or bigger changes: anything that could break setup, existing entities or writes for users we cannot test, or a feature that touches several platforms at once. HACS only offers pre-releases to users who opt in, so a pre-release reaches fewer people and slows down confirmation.
- A small, contained change that is merely unconfirmed on hardware we don't have (new entities gated to one pump type, a parser that tolerates the new fields) ships as a normal release. Say in the notes that it is unconfirmed and ask for a report on the issue. Its worst case is an error toast for the people who try it, and the next release fixes it.

## How to work effectively in this repo (agent guidance)

- Start by identifying the platform(s) affected (`sensor.py`, `climate.py`, etc.) and whether the change touches:
  - config flow (`config_flow.py`)
  - coordinator behavior (`__init__.py` coordinator class)
  - API client (`custom_components/dewarmte/api/`)
  - manifest metadata (`manifest.json`)
- For any change involving polling, retries, or update frequency, re-check “Fetching data / DataUpdateCoordinator” docs and ensure you’re not increasing load unnecessarily.
- Keep logging helpful and low-noise; never log credentials/tokens.
