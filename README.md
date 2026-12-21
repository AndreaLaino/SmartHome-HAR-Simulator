# SmartHome HAR Simulator

Smart-home simulator for human activity recognition (HAR), virtual sensors,
appliance consumption profiles, real sensor integration, and Smart Meter
cycle analysis.

Repository: https://github.com/AndreaLaino/SmartHome-HAR-Simulator

The project provides a Tkinter interface for creating and simulating domestic
scenarios. It also includes a clustering pipeline for appliance consumption
cycles and an optional LLM module that turns the generated profiles into
user-readable descriptions.

## Requirements

- Python 3.10 or later
- Tkinter available in the Python installation
- The dependencies listed in `pyproject.toml`
- A desktop environment to run the graphical interface

The AWS modules require valid AWS credentials only when cloud import or
telemetry features are used. Local simulation and the automated tests do not
require AWS credentials.

## Installation

From the project directory:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

On Linux, install the system Tkinter package if needed, for example
`python3-tk` on Debian-based distributions.

## Run The Simulator

```bash
python main.py
```

The application opens the scenario editor. Existing scenarios can be loaded
from the `File` menu, while the `Scenario` menu can be used to create points,
walls, doors, sensors, and devices from scratch.

The menu bar is ordered **File → Settings → Simulation → Scenario → Training**.
The application interface and generated explanations use English; user-entered
names keep their original text. New activity labels, whether typed, recorded,
written in a routine or proposed by Gemini, are written in lowercase with
underscores (`Returning home` becomes `returning_home`); saved recordings and
models are not rewritten.
**Training** groups learned activity recognition and Gemini-assisted daily routine
generation, including model training, two-house probes, weekly routine
consistency and optional tree images.

On macOS, **Save As** uses the application's file browser. Choose a folder,
enter the file name, and press **Save**; `.csv` is
added when no extension is given. Scenario files are replaced only after a complete
write, so an unsuccessful save preserves an existing file and reports the error.

The main simulation workflows are available from the `Simulation` menu:

- `Manual` for direct interaction with the scenario;
- `Automatic` for replaying activity and sensor data;
- `LLM Smart Meter` for extracting and reusing appliance consumption cycles.

## Learned Activity Recognition Across Houses

Activity recognition now uses the trained model exclusively. The old appliance-name,
meal-time and entry/exit rules have been removed from `activity.py`; it manages
model predictions, activity intervals and polling.

Recordings are saved in house folders under `har_data/sessions/`. Models from
**Generate daily routine** and their optional tree images use house folders
under `har_data/models/`. A short house name and its stable identifier identify
each folder. Existing flat archives are also readable by session or model ID.
Each new trained model has a `*_sensor_requirements.csv` beside its JSON file.
The CSV lists its activities and the sensor names from its source training
layouts. **Routine objects** and **Routine sensors** report the objects in the
saved training routine and their linked or covering sensors. A cycle start
lists the machine and its Smart Meter. A seated activity can list the chair
and its Weight sensor. These associations provide context for the conditions.
`on` and `off` are required readings for the condition in that row.
For a Smart Meter, they mean positive watts and zero watts, respectively.
`independent` means that condition accepts either reading. Repeated activities
list alternative conditions. A blank cell indicates an undeclared sensor
condition or a sensor absent from that source layout. The table describes
sensor requirements, and activity recognition still uses the trained classifiers
and any configured time windows.

Open **Training > Learned activity recognition…** to assign shared object
categories, record observations with human activity labels, and compare Random
Forest with Gradient Boosting on a source house. Both train one binary classifier
per activity, using identical features and source session splits. The saved
comparison can recognize activities in other
houses through category-based measurements; there is no manual device-to-activity
transfer rule. A category alone never starts an activity, and learned recognition
requires an activated trained model.

HAR reads electrical power only from Smart Meter observations, including the
built-in meters of smart lights. An unmetered appliance still runs and consumes
power internally, but its internal consumption is not a HAR input or a field in
new HAR recordings. HAR also derives electrical ON/OFF only from that measured
power: more than 0 W is ON and 0 W is OFF. Without a valid reading, both power
and state are unobserved, not a measured OFF; an explicitly missing sample cannot
reuse a cached wattage. Internal electrical state is excluded from new HAR
recordings and ignored in older ones. Retrain earlier models for experiments
that relied on internal power or ON/OFF; saved meter recordings can be reused.

New recordings also freeze the categories of objects covered by each PIR's
field of view. Coverage uses the same range, direction, walls and closed doors
as the simulator, checking each object's logical centre. HAR gains separate
presence channels for covered object categories, including appliances, seating
and beds, even in a single room. IDs and absolute coordinates are not model
inputs, and coverage does not automatically assign an activity. Overlapping
fields retain every visible category instead of guessing which object is used.
Record new independent source sessions and retrain to use these channels;
earlier recordings lack the coverage snapshots and are treated as unknown.
The training report shows how many labelled training observations have PIR
object context. Older saved models retain their original feature schema.
Explicitly missing presence/load samples also clear cached occupancy in HAR;
a valid zero remains an observed reading. Manual Weight interactions use the
configured minimum/maximum scale, matching generated readings and their logs.

For quick recording, click the **graduation hat** in the left toolbar. A panel
below the map offers activity buttons, **No activity (idle)**, **Add activity**,
and **Record / Stop & save**. Select the true activities (multiple selections
are allowed), choose **Source (training)** or **Target (test)**, then Record.
It enters Manual mode and starts or resumes the clock automatically. Activity
changes label subsequent observations; clearing all choices leaves them unlabelled.
Stop & save ends recording while the simulation clock remains under its own
Start/Stop control. Reset before recording another independent session. Hiding
the panel leaves recording running. Custom names are shared through
`har_data/activities.json`; adding a name does not train the model.
The panel imports names from existing recordings and models once, then reads
only this small shared list when opened. Saving a labelled recording or model
updates the list automatically. The first opening after upgrading may therefore
take longer; later openings do not scan the training history. Files copied
manually into `har_data/` after this import do not add names automatically;
use **Add activity** for any additional names.
**Train & models…** opens the existing training tab.

For an experimental text-to-routine workflow, open **Training > Generate daily
routine…**. Check **Active house** at the top. **Propose with Gemini** checks for
at least one device or fixture with a device category before sending a request.
Describe the day in English or Italian. The generator writes new routine text in
English and preserves existing activity names. Gemini proposes a small
editable JSON plan; a local virtual generator produces a synthetic HAR session
for the loaded house. Saved or manually edited JSON routines work without
credentials. Open **Preview** to validate the routine and review object
assignments and assumptions; generation also validates before saving any data.
The Gemini request includes anonymous room associations, meter availability,
and which PIR can detect someone at each object. Gemini can set `presence_at`
to the type of fixture the person uses while operating an appliance. For example,
the TV supplies the power signal while the sofa is the viewing position.
Gemini can put the PIR covering that position in `presence_sensor`. Preview
shows the declared location and local PIR name when one was selected.
Seed 42, one sample per simulated minute, source sessions and automatic training
are managed internally. Generated sessions use lossless frame deltas to avoid
repeating unchanged scene data and are expanded when loaded for training.
**Allow new activities (English)** is checked by default: Gemini may propose
new English activity names for actions described by the user. Clear it to use
only saved activity names; a response that invents other labels remains editable
and must be corrected or explicitly allowed before generating data. Preview lists
new names, which enter the shared activity list only when generated examples are
saved. Recognition requires a newly trained model with observable positive and
negative examples. The saved routine preserves this option. New labels do not
add simulated body movements or sensor capabilities. Gemini periods that are
unsupported, unlabelled or invalid are omitted, with an explanation in the
assumptions; their gaps remain unlabelled rather than negative training examples.
A period that conflicts with appliance contents or with a running cycle is not
omitted: the plan is reported and stays editable, in the editor as for Gemini.
Valid explicit no-activity periods are preserved. If no supported labelled
activity remains, model generation cannot proceed. Appliance power alone cannot
establish that someone performed an activity.
Automatic routine training, Manual, and Compare houses derive appliance use
from the same sensor readings, grouped by semantic category. A linked Smart
Meter supplies the watts and the house map supplies PIR coverage. The default
appliance-use feature treats presence detected only elsewhere as evidence of
unattended operation. With no active PIR, the default feature uses measured
power. Missing wattage leaves use unobserved. Older snapshots that lack
object-level coverage leave this association unobserved when a PIR is active.

For each labelled electrical `use` period, Gemini chooses the appliance and
sets `require_device_on` to tell the model whether measured operation is required.
With `true`, the model checks meter readings for the declared semantic device
category. With `false`, the classifier learns from observations with no mandatory
power condition. For required power, `require_presence` specifies whether to
also require presence. When true, the person's location is the fixture
specified by `presence_at` in the same room as the appliance, or the appliance
position when no separate fixture is specified. The model uses a linked Weight
reading at the fixture when available in the layout, or a PIR covering the
person's position. With neither sensor at that position, measured power is
sufficient while no other PIR detects presence. With `false`, the activity's
classifier uses the linked meter independently of PIR readings. A missing
required reading leaves the activity uncertain. Regenerate the model after
editing these settings in the routine JSON.

New routine models also use the **observed simulated clock**. Ordinary routine
times are flexible habits; only an explicit restriction such as "sleep only
from 22:00 to 06:00" creates mandatory allowed hours. Gemini marks these periods
with `time_policy: "strict"`; omitted policies remain `"flexible"` for saved
routines. Overnight restrictions use two periods split at midnight. **Preview**
shows which periods impose limits. Conflicting explicit limits require correction.
Set **Start hour** in Manual before starting a fresh simulation. Recognition uses
that displayed time, including midnight rollover, separately from elapsed time.
**Start Date** (`YYYY-MM-DD`, today by default) sets the simulated date and so the
weekday used by routine consistency; Reset and later Manual sessions in the same
run keep the entered date.
A `handle` period places the person at an object without switching it on; a
Switch linked to that object reads open for the whole period and closed at all
other times, including unlabelled gaps, like appliance power (an unlinked Switch
has no generated reading, because map doors are fixed). Use it to load or unload a washing machine or dishwasher, or for a short
pass through the Front Door: `leaving_home` is a handle at the Front Door followed
by `outside`, `entering_home` is `outside` followed by a handle at it. Handling an
appliance while its cycle runs is rejected. For appliance contents set
`handle_action` to `load` or `unload`: during each generated day every appliance
remembers whether it is empty, loaded or washed (unknown at the start of the day).
A load needs an empty or unknown appliance, a cycle cannot start on an emptied one,
and an unload needs a cycle that has already ended; with several compatible
appliances, the one just loaded starts and the one whose cycle has ended is
unloaded. When independent days or training runs vary the timetable and object
choices, a variant whose random choices conflict with the contents is retried,
like one that overlaps a running cycle; an original plan that is impossible is
reported before any day is generated. Handling a background appliance such as a
fridge does not restart its load profile. This memory only keeps the routine
consistent and is never a model input. Days recorded before `Device_Entrance`
existed are still reused when more days are requested, and their saved files are
not rewritten.
The generator adds time-matched inactive examples. For metered appliances it
includes presence near the switched-off appliance and, where a PIR can detect
presence elsewhere, a powered appliance with the occupant elsewhere.
Controlled flexible-action experiments are spread over the full day across
the nine source runs, with matching inactive controls and observable unattended
controls at those same hours. The original day retains the person's habitual
times, so evidence from unfamiliar hours can coexist with normal habits. An
explicit "only" limit excludes that activity outside its allowed windows.
Missing clocks or missing observations remain uncertain. Clock-aware models
use feature schema 3, schema 4 with metered appliance-use inputs, schema 5
with explicit activity presence requirements, or schema 6 with observations
at a separate fixture. Schema 7 models metered cycle starts using the measured
power state and time since its change for each planned appliance type. The
classifier learns the duration of the labelled start from the source examples.
The rest of the machine's cycle is represented by its running power profile.
Older models retain their saved feature layout.
During fitting, three quarters of eligible synthetic training windows receive
alternative clock times, with their past sensor history and labels preserved.
Strict actions and their matched controls retain their times. When the routine
assigns different intentions to the same action pattern, such as two uses of
the same TV, those windows retain their habit context. Only the source training
split is augmented; saved recordings and held-out evaluations use their recorded
clocks. This adds no rows, and the model records the augmentation seed and count.
Regenerate the examples and model to use this context; earlier elapsed-only
recordings do not acquire a guessed time of day. Routine-aware metrics and scores
depend on the person's recorded habits and are identified as such in reports;
synthetic results are not measurements of recognition on real people.
**Generate model & try on map** automatically creates nine varied source runs
and their virtual sensor readings, asks for a model name, trains RF + Gradient
Boosting, then activates the comparison and starts Manual mode. The routine
window hides while a loading bar over the simulator tracks completed generation,
training, saving and optional tree-export work. The full recognition settings
window is not opened. The model-name dialog still offers tree export; errors or
cancelled naming restore the routine window and preserve saved examples.
No prior recordings or manual preparation of sensor examples are required. Each run
preserves the proposed day and appends controlled experiments: each action alone,
cycle starts with another cycle already running in varied orders, and explicit
departures while appliances continue. These examples reduce dependence on a fixed
routine order, such as recognizing a dishwasher only when a washing machine is
already running. Experiments include cold starts and short or long absence
controls; observation history restarts at each experiment boundary. Unspecified gaps in the
original day stay unlabelled. Supplementary experiments extend the recorded run
beyond one day and increase training time. All frames in one source run stay in
the same training, validation or test split. The generator records experiment
plans, seeds and any impossible overlapping controls it skipped. Batches use a
new simulation identity so previous recordings and models remain available.
Source batch version 4 distributes flexible experiments over the day, varies
strict activities only inside their original
allowed windows and includes the generated observation digest in the run identity.
This allows fixed-time passive-object routines to produce distinct source runs;
changed profile observations create a new run instead of conflicting with an old
saved simulation. Earlier version-2 and version-3 experiment boundaries remain readable.
**Generate independent days (no training)** saves a dataset of separate days
instead: by default 35 sessions sampled every 15 seconds, each one day of the
routine with its own seed and the same start/end variation as source runs (up
to 15 minutes), while durations vary by at most 20% and 5 minutes (source runs:
15 minutes). No supplementary experiments are appended and
no model is trained. Day seeds combine the routine seed with the house identity,
so two houses generated with the same seed do not repeat the same timetable.
Each session records its day index, day seed and original plan, so recordings
can be split by day for experiments. Days have no calendar date.
Regenerate the source examples and train a new model to apply the broader clock
coverage; retraining only the older examples keeps their original timetable bias.
Training uses this generated batch and preserves older recordings.
Generation uses metadata summaries to look up existing recordings, loading a
complete recording only when reusing that exact simulation. Before training,
the generator fully loads and validates the selected source recordings and the
other-house targets used for evaluation. The remaining archive entries contribute
their metadata for identity checks. RF, Gradient Boosting and the evaluation
report reuse the encoded features within that operation. The cache is discarded
afterwards.
To train from existing recordings or record source/target sessions, use
**Training > Learned activity recognition…** and the recording controls below
the map. The avatar remains under manual control.

The panel starts with 12 activity labels: cooking, eating, relaxing, sleeping,
working, cleaning, doing_laundry, washing_dishes, toileting, showering,
leaving_home, and returning_home. **No activity (idle)** is a separate option.
These are recording labels; recognition still requires labelled examples and
a trained model. Custom labels and names in saved recordings/models are also listed.

The recognition window has three tabs: **Categories**, **Record sessions**, and
**Train & evaluate**. Its saved-session and model lists use cached metadata
summaries without expanding frame-delta recordings. Changed files refresh their
summaries; training and evaluation still load and validate complete recordings
in a background worker. Training uses at least three independent source simulations; target
sessions are reserved for evaluation. **Add synthetic demo sessions** offers a
scripted trial whose results do not measure accuracy on real people. Model vote
confidence is uncalibrated and differs from measured test accuracy.

**Train & compare RF + Gradient Boosting** saves both models under one selection.
Before training, choose the comparison's name in a dialog. It suggests
`SourceHouse_[houseID]_YYYY-MM-DD_`, using the first eight characters of the
selected source house ID. A generic `House` label uses the open scenario's file
name when it belongs to that source. The cursor starts at the end; append a description or
replace the complete text. Cancel leaves training unstarted. Empty or already
used names are rejected; earlier saved models keep their names.
Activate that comparison to see Random Forest on the left and Gradient Boosting
on the right in Manual mode. Earlier saved forest models still work individually.
Training runs in the background; fitting two algorithms takes more time than one.
The JSON report in `har_data/reports/` contains precision, recall, F1 and coverage
for both models, with source hold-out and target results kept separate. Model
files preserve source session fingerprints, seed, parameters and sklearn version.
Before fitting, **Source input check** reports measured sensor histories that
have conflicting activity labels in the source training split. Warnings appear
in the routine generator's loading window and Preview, or in the training report
area of Learned activity recognition. They are nonblocking and are saved as
`input_diagnostics` in the model and evaluation report; Compare houses exposes
them under **Model**. Validation and target data do not influence this check.
The diagnostic compares the full sensor/history inputs and checks the clock
separately. It distinguishes overlaps that routine times separate from conflicts
also observed at the same time. Explicitly scripted synthetic readings use small
noise bands; other recordings require exact model inputs. A valid zero remains
different from a missing observation. Counts describe overlapping training
windows, not an error rate or proof of unobservability. Review the labels and
independent measurements when warnings appear; high model confidence does not
restore information the available sensors cannot provide. Recognition thresholds
and decisions continue to come from the trained model. Existing models without
diagnostics remain loadable; a new training run creates the saved diagnostic.
Paired live predictions, simulated time, model IDs, and any current recording
labels are appended to `saves/<session>/har_comparison.jsonl`. Without a labelled
recording the expected activity is `null`; predictions are never treated as truth.
The existing Activity Log continues to show Random Forest activity intervals.
Its times include the simulated date (`2026-01-05 11:30`), and resetting the
simulation, opening another house or exiting saves it as
`saves/<session>/activities/activity_log.csv`, so logs from different saves can
be merged into a person profile.

**House setup**, below the compact clock controls on the right, chooses the
model active in the open house and the person who lives there (**None** for
neither). **New…** creates a person profile and **Routine…** opens its weekly
routine. Both choices are saved with the scenario, like a model activated from
Learned activity recognition; scenes saved before this change open without a
person. The panel also shows the person's overall routine consistency.

**Training > Weekly routine consistency…** measures how regularly one person
repeats their routine. Consistency belongs to a **person profile**, not to a
house: a profile holds the person's weekly routine and one activity history,
`har_data/profiles/<profileID>/activities.csv` (`activity,start,end,house_id,
house_label,source`), with the days they lived in any house. The window works
on the person of the open house; choosing or creating a profile there also
assigns it to the house. Each Monday is compared only with the other Mondays,
each Tuesday with the other Tuesdays, and so on; different weekdays are never
compared with each other. Assign a daily routine saved by the routine generator
to each weekday (**Copy to weekdays** repeats Monday until Friday), or load and
save the assignment as a weekly routine JSON; the profile keeps it.
**Generate days in this house** adds the chosen number of **Days** from the
**First date** (the day after the profile's last day, or the simulated date) with
the routine's true activities, assigned to the open house. Each date has its own
variation, so days generated later, for example seven at a time in different
saves, continue the routine instead of repeating it. **Time shift** moves each
period's start and end by up to the given minutes and **Skip chance** is the
probability that a period does not happen that day; with synthetic days the
score therefore reflects these settings, not a real person. A weekday needs at
least two days, so 14 days give a first result for every weekday with a
routine. **Import activity logs…** reads one or more files of labelled
activities instead and assigns them to the open house: a CSV with
`activity,start,end` columns and dates such as `2026-01-05 11:00` (including
the activity log saved with each simulation), or a CASAS annotated file
(`date time sensor value Activity begin|end`). Activity logs saved before dates
were added contain only times and cannot be imported. Only the activity
annotations are used; raw sensor readings are ignored. Intervals crossing
midnight are split, and only dates with labelled activity count. When new days
include dates already in the profile, a dialog asks whether to overwrite those
days, keep the existing ones, or add to them (identical rows are stored once,
but the same day may then contain overlapping activities); Cancel adds nothing.
`python scripts/convert_casas_to_activity_log.py real_data_activities/aruba.txt`
converts a CASAS file to that CSV (`aruba_activities.csv` next to the input;
`-o` chooses another file and `--force` replaces an existing one). Keep
downloaded datasets in `real_data_activities/`, which Git ignores. Imported
names use the simulator's activity names: Meal_Preparation → cooking, Relax →
relaxing, Sleeping → sleeping, Eating → eating, Work → working, Bed_to_Toilet →
toileting, Wash_Dishes → washing_dishes, Enter_Home → returning_home,
Leave_Home → leaving_home and Housekeeping → cleaning. Other names only become
lowercase with underscores; the script's `--keep-names` writes the original
CASAS names. This translates names of the same activity and never infers an
activity from a device.

An activity's usual window on a weekday covers the minutes where, in more than
half of the other days of the same weekday, the activity happens within
**Tolerance** minutes; a day never counts towards its own usual routine. Applying
the tolerance before counting lets short activities at slightly different times,
such as a six-minute breakfast between 07:20 and 07:45, form a habit. Day
minutes inside the usual window and usual minutes near the day's activity
match. Scores are weighted by time, so long activities count more than
one-minute events; the per-activity table shows each activity separately. The
window shows the overall score, the score per weekday (at least two days are
needed) and, per weekday and activity, in how many days it occurs, its usual
start and the median start shift. This is routine regularity, not model accuracy;
no model, sensor reading or LLM is used. **Show** limits the results to one house
of the profile; **Recompute** applies a new tolerance. The all-houses report is
saved as `har_data/profiles/<profileID>/consistency.json`; reports saved per
house by earlier versions are kept but no longer used.

**Routine now**, below House setup, compares a Manual simulation with the usual
routine of the house's person on the simulated weekday. Each minute it lists the
activities usual at that time with the share of those weekdays on which they
happen within the tolerance (shares need not add up to 100%), the most likely
activity now and the next one that becomes usual later that day with its usual
start time (the minute when it happens on at least half of those weekdays).
Each recognized activity is marked usual (within the tolerance on at least half
of those days), occasional or unusual at that time. **Session consistency**
starts at 100 when a Manual session starts and is compared minute by minute like
a day in the report, weighted by time: a recognized activity matches when it is
usual then, and a usual activity matches when it is recognized within the
tolerance, so a usual activity counts only once the tolerance has passed and a
slightly late start is not penalized. Minutes with an uncertain prediction are
not compared, and minutes when nothing happens and nothing is usual do not count.
The panel compares the Random Forest predictions with the routine; it never
changes recognition. The model may already use routine time, so it tends to
agree with the usual routine; with generated days, the routine is the one the
days were generated from. Reports saved by earlier versions show the next
activity at the start of its usual window shifted by the tolerance; **Recompute**
saves the exact usual start times.

**Training > Compare houses…** opens a separate window with two saved CSV scenarios
or recorded scene snapshots and one saved model. It can be used without opening
the recognition/training window; closing either window leaves the other usable.
Opening or refreshing the lists uses cached metadata without expanding all
recordings or loading all model trees. **Load comparison** reads and validates
the selected model and recorded scenes in a background worker, so changes to
their files are picked up without reusing stale observations or trees.
Power readings are grey and read-only: click **On** to switch the linked appliance,
and **Sample / advance both houses** updates watts from its predefined consumption
profile with reproducible simulated noise. Off gives 0 W when the meter is observed;
click **Observed** to separately simulate a missing meter. Temperature readings
are also grey and read-only. Their **On** switch controls the linked electrical
appliance, shared with any meter on that appliance. Degrees Celsius evolve
gradually with nearby appliance heat, including residual heat after switching
off. Unlinked temperature sensors have no appliance switch. **Observed** hides
the reading without stopping its thermal evolution. Resetting the probe restarts
temperatures at their initial ambient values. These synthetic readings use the
simulator's local heat model, without real CSV replay or hardware access.
Heating and cooling advance only with elapsed simulated time; repeated refreshes
at the same instant add no heat. Normal and larger time steps use the same
thermal response, including fractional steps.
The routine generator uses the same thermal dynamics in new source data;
regenerate the source examples and model to learn from these temperatures.
Other sensor values
remain editable with a double-click; Enter or a click elsewhere confirms,
Escape cancels, and an empty cell means a missing reading. Changing the model
preserves compatible switches, sensor readings and expected labels for unchanged
houses; time, profiles, history and scores restart for the new model.
**Start time (HH:MM)** to set the simulated clock for both houses. After changing
it, **Reset probe** or reload the comparison to begin a new history. The displayed
clock, exported observations and model inputs share that time. Explicit time
restrictions appear as **Outside allowed time** in the activity decisions.
Use **Sample / advance both houses** to compare each activity's RF/Gradient
Boosting score, decision and uncertainty. Both houses use the frozen model inputs
and independent simulated-time histories. Optional true labels produce per-house,
per-activity precision, recall, F1 and coverage for this probe. **Save probe…**
saves observations, labels, model fingerprint, input values, profile definitions,
appliance switches, thermal baselines, sensor availability, simulation seed and scores.
All edited probes are **synthetic**, even when based on a physical recording;
they are not independent held-out estimates of transfer performance. Human labels
alone do not establish real sensor acquisition.

In the model naming dialog, optionally check **Export all tree images**. This also
works when training from the daily routine generator. A folder alongside the model
JSON contains an index and `trees/<algorithm>/<activity>/tree_001.png` through
`tree_128.png` for each activity and algorithm. Each tree also has a complete
scalable SVG in its activity's `svg/` subfolder. The current pair produces 256 PNGs
per activity; export runs in the background and can take time. Export failure
preserves the saved model and evaluation report.

New models use independent binary activity classifiers (one per label and algorithm).
Each tree can compare all input features when selecting its splits, so a strong
sensor signal is not excluded by a random subset of the sparse category channels.
Each activity has its own confidence and abstention decision: an uncertain label
does not suppress other confident activities. The status panel lists confident
activities with their confidence and marks uncertain activities separately.
Training time and model size can increase as more activities are learned.
Evaluation reports include per-activity coverage (the fraction of observations
with a confident decision) and overall coverage (the fraction of all activity
decisions that were confident). Exact-set accuracy compares each observation's
confident decisions; an observation in which every activity is uncertain counts
as incorrect.

Separate activities can be reported simultaneously without creating a combined
activity label. Recognition of unseen simultaneous activities still depends on
distinguishable, representative observations; it is not guaranteed by classifier
independence. The synthetic regression checks this behavior with two distinct
sensor channels and renamed sensors/devices in another house, not real people.
Existing version-1 joint models remain loadable with their original prediction
and whole-set abstention behavior. Train and activate a new model from your saved
source sessions to use independent detection; old models are not rewritten.

Saved models appear in the simulator as `House_A_2026-10-28_001`: the source
house name, local creation date and a sequence number for that name/date.
The active-model status uses the same readable name. Existing models recover
the source name from source recordings when available. UUIDs, JSON filenames,
and scenario links remain unchanged; new models also retain their display name
and source-house name in their metadata.

Try the [source oven/TV scenario](examples/learned_har/source_oven_tv.csv) and
[target microwave/console scenario](examples/learned_har/target_microwave_console.csv).
Shared categories, sessions,
models and reports live under `har_data/`; scenario CSVs preserve house identity,
custom categories and the selected model ID. Copy both when moving the project.

`python scripts/export_har_dataset.py --house "<house name>"` exports the days
a house saved with **Generate independent days (no training)** as semantic
sensor-event tables in `saves/har_datasets/<house>_<date>_<time>/`. By default
it takes only the most recent generation of each house, the same days the
window dataset below uses, and numbers them in a `generation_day` column;
`--all-sessions` exports every recorded session instead (Manual recordings,
older generations, source batches) and `--session` the chosen ones; a sensor
described differently in different exported sessions (the house was edited
between them) is reported, since `sensors.csv` keeps its first description.
Both scripts stop when a day of the chosen generation is not a valid session
(for example without frames or day number) or is repeated, rather than leaving
it out (`-o` chooses the folder, `--force`
replaces an earlier export there that holds only the export's own files, never
another folder; `--partition` narrows the selection, `--archive` reads another
session folder). `events.csv` has one row each time a sensor's
reading changes: original sensor ID, sensor category, measurement and unit,
room type, the device or fixture it observes with its type and category, rated
power, and the value. A power reading becomes an event only when the device
turns on or off (5% of its rated power) or changes by at least 10% of its rated
power, so a running appliance's small fluctuations do not repeat the same event.
An empty value is a missing reading, not zero. The
ground truth stays out of that file: `activities.csv` lists the activity
intervals and `events_with_activity.csv` repeats the events with a
`true_activity` column for reading and reports. `sensors.csv` describes each
sensor once, and `metadata.json` records sessions, generator seeds and column
meanings. Sessions have no calendar date, so times are a day number plus
HH:MM:SS. Each supplementary experiment of the routine generator restarts the
scene and is numbered as a separate `episode`, after the recorded routine
(episode 0); its `episode_kind` says how the generator made it and is not a
recognizer input, since an idle experiment reveals that there is no activity.

`python scripts/build_window_dataset.py --house "<house A>" --house "<house B>"`
turns days saved with **Generate independent days (no training)** into
fixed-window tables for machine learning, in
`saves/har_datasets/windows_<date>_<time>/` (`--window-seconds` changes the
default 60 s windows; `-o`, `--force` and `--archive` work as above). Other
recordings are ignored. In `windows_semantic.csv` each row is one window and
the feature columns are fixed in advance by the category dictionary, so they
are identical for every house. Each column is
`<group>__<Sensor category>__<key>`, and every sensor appears in two views: by
the category of the object it is linked to (a meter's device, the fixture under
a weight sensor), so a toilet and a shower in one bathroom stay apart, and by
room type, so a kitchen dishwasher and a bathroom washing machine stay apart
although both are `Device_Cleaning`. Unlinked sensors such as PIRs and
temperature appear only by room. Meter groups report availability, share of
samples observed, share of the window with a device on, number of switch-ons,
and mean and maximum power divided by the device's rated power; other groups
report availability, observed share, share of the window with the sensor
active and activations (temperature: scaled mean and change). In the object
view, a device with both a meter and a linked contact (its door) also has
`door_open_after_cycle_*` columns: the share of the window in which its door is
open and it has run since that door was last closed. Loading and unloading give
the same contact and presence readings; this signal, derived only from the meter
and the contact over the day, tells them apart (0 while loading, 1 while
unloading after a cycle). Each device uses only its own door, so a finished
washing machine does not mark the dishwasher being loaded. The memory is unknown
at the start of the day and after a missing door reading, since a closing may
have been missed; a missing meter reading makes "not run yet" unknown. So the
first loading of a generated day, before any observed closing, is unknown
(`observed` 0), while an unloading after a cycle is known and 1. It is
named under `Sensor_Power`, so the experiments without meters drop it too. The
raw-ID table has the same signal per meter. Likewise, an object with a linked
contact (the Front Door) has `door_open_after_presence_*` columns under
`Sensor_Presence`: its door is open after someone was detected in the house by
a presence or weight sensor while the door was closed, since its last closing.
Leaving reads 1 (the person was inside), entering reads 0 (the house stayed
empty). The memory freezes while the door is open, so a sensor that sees the
person at the threshold does not count; missing door or presence readings make
it unknown, and the experiments without presence sensors drop it. The raw-ID
table has it per contact. The in-app learned HAR model uses neither signal yet. Days recorded before a later built-in category such as
`Device_Entrance` existed get it in memory only, so older and newer days share
the same columns. A routine renamed or with edited assumptions keeps its reused
days in the same generation. A
whole-house column gives the share of the window in which no presence
sensor detects anyone (away, or in a room without presence sensors). Shares
count every sample of the window; a sample without a reading is not on or
active. An `available` column of 0 means the house has no such sensor;
`observed` 0 means it is installed but has no readings. Sensor IDs, house names
and labels are not features. Context columns follow them: time of day and a
synthetic weekday (day 1 = Monday, since days have no date), each as sine and
cosine. When a house was generated more than once with different settings,
only its most recent generation is used and the older ones are listed in
`metadata.json`; days added later with the same settings, by asking for more
days, join the same generation, while days generated after editing the house
(objects, sensors, rooms or starting temperatures) start a new one. Walls and
doors are not recorded with the days, so they count only through the PIR
coverage they produce.
`windows_raw_ids.csv` describes the same windows by original sensor ID with raw
values, for comparing ID-based and semantic inputs; sensors of other houses are
left empty. The `activity` column is the majority label of the window's
samples, empty when unknown. Each window keeps its session, day and seeds, so
train/test splits can keep whole days together. `metadata.json` records the
column meanings, each house's sensor grouping, the window counts and the
sessions used, and `features.md` describes every column and which sensors of
each house feed each group.

`python scripts/run_har_experiments.py --dataset saves/har_datasets/<folder>
--house-a "<house A>" --house-b "<house B>"` runs the HAR experiments on such a
dataset and writes them to `saves/har_experiments/<dataset>_<date>_<time>/`
(`--force` replaces only earlier results there).
Only windows with a known activity are used. Days are split per house by k-fold
cross-validation by day: a seeded shuffle (`--seed`) divides each house's days
into folds of nearly equal size, as many as give the test share closest to
`--test-share` (5 folds of 20% by default; `report.md` and `results.json` state
the effective share, the mean share of days tested by the repetitions run), and
each repetition (`--repeats`, default 5) tests one
fold, so as many repetitions as folds test every day once whatever the number
of days, and a day's windows never span training and test. A and B must be
different houses: each needs exactly one house ID, the same in both tables, and
the script stops if they share it (one house saved under two names) or a
recorded day.
Logistic Regression, Random Forest and Gradient Boosting (`--model` to choose)
are trained on A's or B's training days and tested on the test days of the same
house (E1 within-home) and, without retraining, of the other house (E2
cross-home). The same runs use raw sensor-ID columns (E3) and semantic columns
without smart meters (`Sensor_Power`) or without presence sensors
(`Sensor_Presence`) (E4). Every input also runs in
a `_time` variant with the time-of-day and weekday context columns added, to
show how much the time alone contributes. `summary.csv` has
accuracy, balanced accuracy and macro-F1 (mean and standard deviation over
repetitions), `per_activity.csv` precision, recall and F1 averaged over the
repetitions whose test days contain the activity (`repeats_with_activity`),
`confusion_matrices.csv`
the matrices summed over repetitions, `report.md` readable tables, and
`results.json` the splits, seeds and every evaluation. These are results on
simulated days, not measurements on real people.

## Editor And Simulation Controls

Personal preferences are available from the `Settings` menu. They control the
manual simulation's initial time, whether `saved.csv` or a selected scenario
CSV is loaded at application startup, whether Manual mode is activated
automatically, and whether PIR fields of view are shown. These choices are stored in
the local, Git-ignored `settings.json` file. Visible PIR fields are clipped by
walls and closed doors to match the simulator's detection behavior, and their
transparency can be adjusted from the same menu: 0% is opaque and 100% is
fully invisible. The overlays use actual alpha transparency, including on
macOS, and resize with canvas zoom. The window state and canvas
zoom position are also restored between application launches. Room outlines and
recognized room types can be shown or hidden with **Settings > Show room types**.
Room labels also show live power in watts, calculated by summing current Smart
Meter readings. A meter contributes to the room containing its associated device;
unlinked meters use their own map position. Each meter counts once, including on
shared room boundaries. Devices without a Smart Meter are excluded, and rooms
without meters are marked **No smart meters**. **Scenario > Recognize rooms**
shows the same live totals in the room list.

Room types are inferred from the appliances and passive fixtures inside each
room. A bed makes a bedroom even with a desk and one or two computers, a
toilet or shower makes a bathroom even with a washing machine, a sofa or TV
suggests a living room, and kitchen appliances keep an open-plan kitchen a
kitchen. A room with only presence sensors or switches is a hall. Choose
another type in **Scenario > Recognize rooms** when the inference is wrong;
that choice is kept.

**Settings > Sensors** controls other sensors, while **Settings > PIR sensors**
controls PIR markers separately. Each offers **With names**, **Markers only**,
and **Hidden**, remembered between launches. PIR markers and names are independent
of their fields of view, controlled by the separate **Show PIR fields of view**
choice. These are display options: sensor measurements, recordings, room power,
and activity recognition continue while markers are hidden.

Drawing a new door along an existing wall replaces only the overlapping span
with the door, retaining the wall pieces on either side. The opening affects
both the map and PIR visibility. Undo/Redo restores the whole insertion in one
step, including the previous wall and its reference points.

To add a device, choose **Scenario > Add devices** and click its map position.
In the dialog, choose **Object kind**: **Electrical device** or
**Non-electrical object**. The latter contains Bed, Sofa, Chair, Shower, Sink,
Toilet and Front Door, with no wattage fields or electrical consumption cycles.
Front Door (category `Device_Entrance`) marks the door between the house and the
outside; place it beside the map's entrance door and link a Switch to it.
Choose a **Category** to filter **Type**: for example,
**Device_Cooking** offers Oven, Microwave, and Toaster. **All devices** shows
the electrical list; **All objects** shows the non-electrical list. Objects
with multiple shared categories appear in each relevant
group; selecting a group preserves all of the device's categories.

Check **Add associated sensor** to create an ordinary external sensor beside the
object automatically. Electrical devices default to Smart Meter; non-electrical
objects default to Weight. The sensor has its own marker and can be moved or
deleted independently. Placement avoids nearby sensors and stays in the object's
room when a room is available. Smart lights retain their built-in meter.
For a linked Weight sensor, clicking near the object in Manual mode activates
its simulated load; moving away releases it, even if the sensor marker was moved.
This is a binary load observation, not a weight in kilograms or an activity label.
**Add sensors** also allows an optional object link for Weight and Switch sensors.
An unlinked Switch within 50 px of a map door follows that door. A Switch linked
to an object is that object's own contact (a washing machine or dishwasher door,
the Front Door): it ignores map doors, and in Manual mode clicking its marker
opens or closes it (a click on a map door, a device or a light switch toggles
only that target). A weight mat
or PIR in front of an appliance observes how
long the person stays there; there is no duration rule, the model learns it from
the windows.
Undo/Redo treats creation of an object and its optional sensor as one edit.
Older scenarios containing these passive types in Devices are converted on
load; new saves use a separate Fixtures section without power columns. HAR keeps
their existing capability categories and records no electrical measurement for them.

Microwave, Toaster, TV, and PlayStation have illustrative nominal-load profiles
in `consumption_profiles.py`. The toaster switches off after its three-minute
cycle; Microwave, TV, and PlayStation remain on until switched off manually.
These defaults are simulated examples, not measured appliance traces.

Laptop (65 W rated) has an illustrative 15–45 W working profile with about 2 W
idle, and stays on until switched off, like Computer. It shares Computer's
categories (`Device_Computer`, `Device_Entertainment`) and counts as workstation
evidence in room recognition, so a house that swaps a desktop for a laptop keeps
the same model inputs and room types. An existing `har_data/catalogue.json`
gains Laptop when it loads, if its categories exist; existing mappings are never
changed.

To add a light, select **Device_Lighting** or **All devices**, select **Normal Light** or
**Smart Light**, and enter its wattage (10 W by default). Both draw their configured
power while on and 0 W while off, and stay on until switched off. Normal lights
need a separate **Smart Meter** sensor to contribute to room power. Smart lights
include a built-in Smart Meter automatically, with readings available in room
totals, device graphs, and logs. This meter follows the light when moved, copied,
or saved and reloaded; it needs no separate placement. An additional external
meter on a smart light does not count its power twice. Existing **Lighting**
devices remain supported as normal lights. These values are instantaneous power
(W), not accumulated energy (kWh).

Choose **Manual** or **Automatic** in the light's **Light control** field,
independently of whether it is a normal or smart light. In simulation, manual
lights start with a clickable **Switch: ON/OFF** square beside them; click the
switch to activate or deactivate the light. In **Select** mode, drag the switch
to position it independently. Moving a light leaves its switches in place.
Double-click a light to open its live information window, including its state,
power, position, room, metering, associated sensors, and switches. Use **Add switch**
and **Remove selected switch** there to manage multiple switches for the same
light. You can also right-click a light to add a switch, or select a switch and
use Delete/⌘Delete to remove it. Undo restores switch moves, additions, and deletions.
Switch positions and an explicitly empty switch list survive save/load. Older
scenarios retain their default switch. Copying a light creates independent copies
of its switches; a copied switch remains associated with its original light.
Automatic lights follow room presence: they turn on when the character enters
their room and off when the character leaves. Before a character is placed,
active PIR sensors in the room can also activate them. In an open area without
recognized rooms, nearby presence within the PIR range and clear of walls or
closed doors is used instead. Right-click an existing light to change its control
mode. Saved scenarios preserve this choice; older lights default to Manual.

Confirmation dialogs for closing the application, clearing the current home,
deleting each map-object type, and saving scenarios include a persistent
"Don't ask again" checkbox. They can be enabled again individually—or all at
once—from **Settings > Confirmations**.

The canvas uses mode-specific mouse controls. Middle-button drag always pans the
home. In Select mode, left-click selects a point, sensor, device, wall, or door;
dragging moves it, while dragging a wall or door endpoint resizes that segment.
Walls and doors retain their reference points when moved or resized; other
segments attached to a shared point follow it. Deleting a wall or door also
removes its endpoints when no remaining segment uses them. Unrelated standalone
points are kept, and Undo restores the original points and connections.
Right-click opens its action menu, while right-dragging draws a marquee that
selects multiple objects; left-dragging one of them moves the entire selection.
Copy, Cut, Paste, and Duplicate are available
from that menu and through the standard Ctrl+C/X/V/D shortcuts, or ⌘C/X/V/D on
macOS. The tool palette includes **Undo** (back arrow), **Redo** (forward arrow),
and **Delete** (trash) buttons. Ctrl+Z, or **⌘Z on Mac**, restores a move or resize, removes the most
recently added wall, or restores a deleted point, sensor, device, wall, or door.
Restoring a point also restores its connected walls and doors; restoring a device
restores its sensor links. **Redo**, **⌘⇧Z on Mac**, or Ctrl+Shift+Z / Ctrl+Y
reapplies the most recently undone edit. Multiple Undo/Redo steps are supported;
a new edit clears the Redo history. Paste and Duplicate can also be undone and
redone. Use **⌘Delete (⌘Canc)** on a MacBook to delete the
selected object; plain Delete/Backspace also works on Mac. These shortcuts apply
when the map has keyboard focus, so text fields retain their normal editing keys.
In Manual mode,
left-click moves the character and performs simulation interactions after Start
is pressed. Selected objects offer type-specific details and actions; press Delete
to remove one. Sensor
and device actions can also open associated graphs and CSV/log data. Scenario Add
commands are temporary placement tools, and starting Manual mode cancels any
unfinished placement cleanly. The icon tool palette beside the canvas provides the
selection, Manual, and construction tools; hover over an icon for its description.
The wall and door tools work directly on the canvas: click two endpoints to create
a segment. Each endpoint reuses a nearby point or silently creates an anonymous
point when needed. Standalone points are also created without a naming dialog.
Moving an attached point moves every connected wall and door endpoint with it.
Construction tools remain active after creating a point, sensor, device, wall, or
door so that several objects can be placed in succession. For walls and doors,
right-click or Escape cancels only the unfinished segment and starts a fresh one.
Choose Select, Manual, or another construction tool to leave placement mode.
The persistent **Grid mode (snap all objects)** setting aligns points, sensors,
devices, walls, and doors to the 25-unit grid during placement, movement, resize,
and paste operations. **Show grid** controls only the visible grid lines, so the
grid can be hidden without disabling snapping (or shown while snapping is off).

## Tests And Checks

Run the automated test suite with:

```bash
python -m pip install -e ".[test]"
python -m unittest discover -s tests -v
```

The suite includes headless unit and integration tests for scenario round trips,
timer and simulation lifecycle, activity recognition, geometry and editing,
temperature replay, appliance consumption and prediction, Smart Meter profiles,
hardware adapters, cloud imports, interaction logging, and replay/export flows.
Fixtures use temporary files and mocked external services; no AWS credentials,
physical sensors, local `sensor_map.json`, or private datasets are needed.

Run the suite with branch coverage:

```bash
python -m coverage run -m unittest discover -s tests -v
python -m coverage report
```

See [TESTING.md](TESTING.md) for focused runs, real Tk smoke tests, coverage
reports, and the automated Windows/Linux CI checks.

Python syntax can be checked with:

```bash
python -m compileall -q .
```

## Smart Meter Pipeline

The pipeline is available under `LLM/smartmeter/`. It supports:

- `Best k`, which selects a value of `K` from the validation metrics;
- `Human-friendly`, which applies additional practical constraints to the
  cluster distribution;
- `Custom k`, when the desired number of profiles is known in advance.

The runtime can use complete simulated profiles or, for a Smart Meter bound
to a real device, match an incoming partial cycle and estimate its completion.
The generated catalog is stored in
`LLM/smartmeter/llm_smartmeter_profiles.json`.

The pipeline outputs include cluster summaries, representative cycles,
evaluation tables, plots, and the files used by the simulator. Large raw
datasets and intermediate runtime files are intentionally treated as local
artifacts and should not be committed to a normal Git repository.

## Input Data And Local Configuration

Acquisition data is read from CSV files in `devices/`. Typical inputs include
temperature files such as `dht_t1.csv` and `dht_t2.csv`, and Smart Meter files
whose names identify the appliance. The exact files used for an experiment
must be kept with that experiment or regenerated from the original dataset.

The optional `sensor_map.json` file binds simulated sensors to real DHT or
Smart Meter sources. It contains local addresses and hardware configuration,
so it is ignored by default and must be created separately on another machine.

Simulation sessions, logs, and generated exports are written to `saves/` and
`logs/`; these directories are local runtime data.

## Project Structure

- `main.py`: graphical application entry point;
- `app/`: application context, controllers, hardware adapters, I/O, and UI;
- `sensor.py`: sensor state updates, temperature model, and Smart Meter logic;
- `sim.py`: simulation loop;
- `activity.py`: activity detection;
- `graph.py`: graph generation;
- `read.py`: scenario CSV parsing;
- `LLM/smartmeter/`: cycle extraction, clustering, and profile generation;
- `tests/`: automated regression tests.

## Reproducibility

For each experiment, record the commit, input CSV files, parameter file,
selected clustering mode, value of `K`, and generated output directory. Do not
store credentials, private sensor addresses, or large raw datasets in the
public repository. Git LFS or an external data store should be used when those
artifacts must be shared.

## License and Citation

This project is released under the [MIT License](LICENSE). If you use it in
academic work, please cite it using the metadata in [CITATION.cff](CITATION.cff);
GitHub's **Cite this repository** button provides APA and BibTeX formats.
