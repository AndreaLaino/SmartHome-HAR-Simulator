# Testing the simulator

Run commands from the repository root using Python 3.10 or later with Tkinter
installed. On Windows, the existing environment can be used directly as
`.venv\Scripts\python.exe` if `python` points to the Windows Store launcher.

```bash
python -m pip install -e ".[test]"
python -m unittest discover -s tests -v
```

The default suite runs without opening windows. Hardware, HTTP, AWS, and LLM
requests are mocked at their boundaries. Data-dependent tests create their own
small CSV, JSON, and pickle fixtures in temporary directories. They do not need
credentials, recorded household data, or user preferences. Real Tk smoke tests
are opt-in and are skipped by the default command.

## Coverage

```bash
python -m coverage run -m unittest discover -s tests -v
python -m coverage report
python -m coverage html
```

Open `htmlcov/index.html` to inspect uncovered lines and branches. The report
includes application code and UI code; headless tests do not execute every
dialog or widget construction path. Coverage is a diagnostic, not a guarantee
that real devices, cloud services, or graphical behavior work in every setting.

## Focused runs

```bash
python -m unittest discover -s tests -p test_simulation_runtime.py -v
python -m unittest discover -s tests -p test_scenario_persistence.py -v
python -m unittest discover -s tests -p "test_sensor_*.py" -v
python -m unittest discover -s tests -p test_automatic_replay.py -v
python -m unittest discover -s tests -p test_cloud_import.py -v
```

| Area | Regression and integration tests |
| --- | --- |
| Application lifecycle | `test_application_lifecycle.py`, `test_preferences.py`, `test_confirmations.py` |
| Avatar, sensor map, and default scenario paths independent of the launch directory | `test_launch_directory.py` |
| Clock, sensor ticks, fast-forward, session isolation | `test_simulation_runtime.py`, `test_core_simulator.py` |
| Saved home through appliance cycle, HAR history, and log replay | `test_simulator_workflow.py` |
| Scenario persistence, malformed inputs, save sessions | `test_scenario_persistence.py`, `test_scenario_io.py` |
| Activity intervals and shutdown | `test_activity.py` |
| Learned HAR, paired RF/Gradient Boosting, cross-house features, PIR object coverage, recordings and model validation, metadata summaries/cache invalidation, operation-local encoding reuse with unchanged models and metrics | `test_learned_har.py`, `test_independent_har.py`, `test_har_comparison.py`, `test_har_pir_context.py`, `test_har_category_features.py`, `test_har_storage.py`, `test_learned_har_live.py` |
| Source-training input overlap warnings before fitting, synthetic noise versus exact recorded inputs, time-context separation, missing/zero readings, multilabel independence, untouched recognition, UI-thread delivery and cancellation | `test_har_observability.py`, `test_tk_smoke.py`, `test_learned_har_ui.py` (GUI opt-in for widgets) |
| Geometry, zoom, rooms and room types from appliances, passive fixtures and presence-only halls, editing and selection | `test_geometry.py`, `test_room_recognition.py`, `test_device_inspector.py`, `test_edit_history.py`, `test_segment_creation.py`, `test_segment_editing.py`, `test_room_ui.py`, `test_tool_palette.py` |
| Non-electrical objects, external sensor links, legacy loading and clock/HAR continuity | `test_fixtures.py`, `test_har_category_features.py`, `test_tk_smoke.py` (GUI opt-in) |
| Temperature, consumption, prediction, profiles, hardware | `test_temperature.py`, `test_sensor_regressions.py`, `test_sensor_profile_loading.py`, `test_hardware_integrations.py` |
| Isolated synthetic temperature, appliance On/Off, missing readings, shared Manual dynamics, zero-time refreshes, elapsed-time invariance across normal/fast/fractional steps, routine source generation and comparison controls | `test_temperature.py`, `test_simulation_runtime.py`, `test_har_temperature.py`, `test_routine_temperature.py`, `test_har_inspection_ui.py` (GUI) |
| Graph data, interaction logging, replay and export | `test_graph_data.py`, `test_session_logging.py`, `test_automatic_replay.py` |
| Cloud import and optional LLM processing | `test_cloud_import.py`, `test_llm_smartmeter.py`, `test_cycle_pipeline.py` |
| Actual Tk widgets | `test_tk_smoke.py`, `test_learned_har_ui.py` (opt-in) |
| Daily routines, Gemini boundary, simplified controls and automatic preview validation, loading progress and direct map activation, new-activity vocabulary policy and persistence, isolated actions, measured appliance starts with variable watts and missing readings, reversed appliance-cycle contexts, unattended negatives, virtual observations, compact sessions, selective archive loading and equivalent evaluation, automatic training/activation and Manual recognition | `test_routines.py`, `test_tk_smoke.py` (GUI opt-in) |
| Observed clocks versus elapsed time, midnight rollover, full-day flexible experiment coverage with matched controls, source-only reproducible synthetic window clock augmentation, preserved strict controls/recordings and ambiguous habitual context, unfamiliar-hour sensor recognition, clock-aware recognition and legacy feature compatibility | `test_har_temporal.py`, `test_routines.py`, `test_tk_smoke.py`, `test_har_inspection_ui.py` (GUI opt-in for widgets) |
| Routine-generated models on an independent day and in a house with other names and type spellings, no cooking from an appliance running with nobody home | `test_har_routine_transfer.py` |
| Weekly routine consistency compared only within the same weekday, leave-one-out usual routine, tolerance before counting for short activities, time-weighted scores, dated synthetic days that continue across saves, CSV/CASAS imports split at midnight with simulator activity names, CASAS conversion script, person profiles with one activity history across houses, overwrite/skip/add for dates already present, house filter, House setup model/person choice, dated activity log saved with each simulation, and the live activity line | `test_routine_consistency.py`, `test_convert_casas_script.py`, `test_simulator_workflow.py`, `test_tk_smoke.py` (GUI opt-in) |
| Appliance use from measured watts and PIR coverage, explicit zero and missing readings, independence from internal appliance states, and presence at a separate fixture through its Weight sensor or PIR | `test_har_simulator_use.py` |
| Activity labels written in lowercase with underscores across the panel, recordings, routines, Gemini proposals and the shared registry | `test_har_storage.py`, `test_routines.py`, `test_tk_smoke.py` (GUI opt-in) |
| House folders, legacy archive lookup, and per-model sensor requirements CSV with objects and sensors from the source routine | `test_har_storage.py`, `test_tk_smoke.py`, `test_learned_har_ui.py` (GUI opt-in for training workflows) |
| Missing presence/load versus cached occupancy, repeated-timestamp history replacement, configured Weight scale in Manual samples/logs, PIR-only interaction, strict passive-object source variation, changed-profile identities, compact training/evaluation and profile switch-time anchoring | `test_har_category_features.py`, `test_learned_har_live.py`, `test_simulation_runtime.py`, `test_routines.py`, `test_har_comparison.py`, `test_har_inspection.py` |
| Semantic sensor-event export: dictionary categories, rooms and observed devices, value changes only, power events only on on/off or changes of a tenth of rated power, missing versus zero readings, separate ground truth, activity intervals across midnight, unknown frames and generator episodes, the latest generation of independent days by default with its day numbers, the same generation as the window dataset (house edits start a new one; invalid, frameless, unnumbered or repeated days stop both), sensors described differently across sessions reported, and replacing only an earlier export that holds nothing else (no folders under its file names, no files added meanwhile), after success, putting it back if the final move fails | `test_export_har_dataset.py` |
| Door contacts and handling: Switch linked to appliances and the Front Door (dialogs, Manual click toggle, map doors ignored), `Device_Entrance` added to existing dictionaries, `handle` periods with appliances not switched on and linked contacts open, load/unload contents memory with cycle end times and retried random conflicts, overlap with running cycles, unchanged fridge profile, map-door clicks never toggling a nearby contact, reuse of days saved before `Device_Entrance` (and with room polygons), impossible original plans reported and kept editable, contacts known in unlabelled gaps, device and door clicks never toggling an overlapping contact, Gemini schema and sensor requirements | `test_routines.py`, `test_simulation_runtime.py`, `test_geometry.py`, `test_fixtures.py`, `test_har_storage.py`, `test_tk_smoke.py` (GUI opt-in) |
| Fixed-window dataset: dictionary-fixed columns identical across houses, unavailable versus unobserved versus inactive sensors, power normalized to rated power, door-open-after-cycle signal per device (loading versus unloading, unknown after missing readings), door-open-after-presence signal (leaving versus entering, frozen while the door is open), older days without later built-in categories, renamed routines keeping reused days in the generation, majority labels with unknown left empty, activations across window boundaries, raw-ID table, duplicate and dictionary checks, days added later to the same generation and house edits or other starting temperatures starting a new one, and replacing only an earlier dataset that holds nothing else, after success, putting it back if the final move fails | `test_build_window_dataset.py` |
| HAR experiments: day-level folds of nearly equal size with every day tested once for any number of days, the fold count closest to the requested test share and the effective share of the repetitions run, exactly one house ID per house and one house under two names refused, no day in both training and test, unknown windows excluded, semantic transfer versus raw IDs, modalities hidden in training and test, per-activity scores over the repetitions that test the activity, output files and replacing only earlier results that hold nothing else | `test_run_har_experiments.py` |
| Two-house sensor probes, neutral recorded-scene templates, cached metadata lists, selected-file loading and freshness, appliance On/Off and reproducible power profiles, standalone window lifecycle, frozen-model inputs, missing readings, labels, independent histories, tree image inventory and cancellation | `test_har_inspection.py`, `test_har_tree_export.py`, `test_har_inspection_ui.py` (GUI opt-in) |

## Real Tk smoke tests

These tests build actual widgets in a withdrawn window and exercise the
application with temporary storage and hardware access disabled. Run them on a
desktop or a virtual display.

PowerShell:

```powershell
$env:SIMULATOR_GUI_TESTS = "1"
python -m unittest discover -s tests -p test_tk_smoke.py -v
Remove-Item Env:SIMULATOR_GUI_TESTS
```

Linux:

```bash
SIMULATOR_GUI_TESTS=1 xvfb-run -a python -m unittest discover -s tests -p test_tk_smoke.py -v
```

For HAR widget changes, also run the actual learned-HAR and two-house probe workflows:

```bash
SIMULATOR_GUI_TESTS=1 python -m unittest tests.test_learned_har_ui tests.test_har_inspection_ui -v
```

On Linux prefix the command with `xvfb-run -a` after the environment assignment.

CI runs the headless suite on Windows and Linux with Python 3.10 and 3.12,
measures coverage once on Linux with Python 3.12 after merges to `main` and
uploads its XML report, and runs the Tk smoke tests under Xvfb on Linux. Pull
requests are tested once per push without coverage; a newer push cancels the
outdated run, and pushes to `main` run fully.
Physical sensor wiring, actual AWS permissions, and live LLM responses require
separate checks in the deployment environment.
