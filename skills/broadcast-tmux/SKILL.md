---
name: broadcast-tmux
description: Use when about to run the same command for several parameter settings (sensors, models, dates, resolutions, ...), serially or in parallel, e.g. when you would write a bash `for` loop or a manual sequence of runs. Suggest the user's `broadcast-tmux` tool, which runs one pane per parameter combination in a tmux session.
---

# broadcast-tmux

`broadcast-tmux` (on PATH, `~/.local/bin/broadcast-tmux`; source `~/shares/home/code/broadcast-tmux/broadcast_to_tmux.py`) expands a command template over parameter values and runs each combination in its own tmux pane. `broadcast-tmux --help` has the full reference.

## When to suggest it instead of a bash for loop

- Sweeps over one or more parameters, especially long-running ones (processing chains, training runs, resampling).
- The user wants parallel runs, or wants to watch/inspect each run's output live in its own pane.
- The user may need to rerun, add or prune single combinations later (the tool tags panes with their combo and offers rerun/prune on re-invocation).

A plain loop is fine for trivial, fast, one-off commands. Mind the load: for memory-heavy parallel sweeps (multi-day resampling, full test suites), do not fan out many panes on the dev machine. Suggest running them on climers02 or another machine, and keep the pane count sensible.

## Usage

```bash
broadcast-tmux "lprm_cli resample {sensor} --dielectric-model {model}" \
    --tmux-session mysweep \
    --sensor AMSR2 SMOS GMI \
    --model wang_schmugge park_2019
```

- The command is the first positional argument (or `-c`), with `str.format` placeholders `{name}`.
- Any unrecognized `--flag v1 v2 ...` is a parameter axis; panes = cartesian product (above: 3 x 2 = 6).
- Hyphens in parameter flags become underscores in the template: `--aux-data-source` is `{aux_data_source}`.
- Optional flags (`--plot`, `-v`, ...) are on/off axes via `--toggle plot v` with `{plot} {v}` in the command; do not emulate them with an axis of `""` values.
- Quote the command so the local shell does not expand it. Literal braces in the command (bash `{1..10}`, awk) must be doubled: `{{1..10}}`.

Key options:

| Option | Effect |
|---|---|
| `-s/--tmux-session NAME` | session name (default `broadcast`) |
| `--zip P1 P2 ...` | co-vary params instead of cartesian product (same number of values; repeatable) |
| `--toggle N ...` | on/off axes for optional flags: `{plot}` expands to `--plot` (on) or nothing (off); a one-letter name gives `-v`, `name=text` sets a custom flag text (e.g. `plot="--plot --dpi 300"`) |
| `--window-by P ...` | one tmux window per value combination of these params, instead of a single window |
| `--window-name-template T` | `str.format` template for window names |
| `--layout L` | tmux layout per window (default `tiled`) |
| `--pre-command C` | sent to every pane first, e.g. `conda activate lprm` or `source .venv/bin/activate` |
| `--dry-run` | prefix commands with `echo`: check the expansion first |
| `--here` | no tmux: run the combos sequentially in the current pane (serial replacement for a for loop) |
| `--wait` | block until all panes finish, so `broadcast-tmux "..." --wait && next-step` works |
| `-a/--attach` | attach to / switch to the session after launching |
| `--mode {rerun,prune,attach,kill}` | non-interactive answer when the session already exists (rerun matched panes and add new ones / also kill stale panes / just attach / recreate) |
| `--skip-busy` | on rerun, skip panes whose command is still running |
| `--kill-existing` | shorthand for `--mode kill` |

## What to do

1. Recognize loop-shaped requests ("run X for each sensor/model/date") and propose the `broadcast-tmux` call with the parameters mapped to axes, a meaningful `-s` session name and `--window-by` when there are many combos.
2. Suggest `--dry-run` first for big sweeps, and `--pre-command` when an environment must be activated (panes start fresh shells).
3. For serial runs use `--here`; for pipelines that follow the sweep use `--wait && ...`.
4. If the outputs are plots to be compared, combine with the `juxt` skill: make the output filenames encode the same parameters as the broadcast axes, then suggest the matching `juxt` call.
5. In scripts or non-interactive contexts always pass `--mode` (otherwise an existing session triggers an interactive prompt).
6. For every swept parameter, check it is actually plugged into the inner command as a flag/argument, not just used to build an output path. `{inv_type}` in `--inv_type ratio tau_omega mpdi` sitting only inside `OUTROOT=.../{inv_type}` sweeps the output directory name across three values while the inner command runs with the exact same (default) method every time - no error, just silently wrong data. The tool itself warns on this (a param whose every occurrence is glued into a longer path/string, e.g. `.../{name}` or `h{name}`, rather than standing alone as a flag value) but still double check before trusting a sweep that compares *something* against itself three times.
