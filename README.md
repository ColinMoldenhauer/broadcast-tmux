# broadcast-tmux

Run a command over every combination of a set of parameters, one tmux pane per combination. Useful for parameter sweeps (sensors, models, dates, resolutions, ...) that you'd otherwise write as a bash `for` loop.

![example](assets/broadcast.png)

## Install

```bash
pip install -e .
```

Needs `libtmux` and a running `tmux` (except for `--here`, see below).

## Usage

Any flag not recognized by the broadcaster itself defines a parameter axis: its values (space-separated, until the next `--flag`) go into one dimension of the cartesian product. Reference them in the command as `{name}` (`str.format` syntax; hyphens become underscores, so `--aux-data-source` is `{aux_data_source}`).

```bash
broadcast-tmux "lprm_cli resample {sensor} --dielectric-model {model}" \
    --tmux-session mysession \
    --sensor AMSR2 SMOS GMI \
    --model wang_schmugge park_2019
```

3 sensors x 2 models = 6 panes.

### Toggle flags

`--toggle NAME [NAME ...]` adds on/off axes for optional flags. `{name}` expands to the flag when on, empty when off. A bare name becomes `-x` (single letter) or `--name` (`dry_run` -> `--dry-run`); use `name=text` for anything else.

```bash
broadcast-tmux "lprm_cli resample {sensor} {plot} {v}" --sensor AMSR2 SMOS --toggle plot v
# 2 x 2 x 2 = 8 panes, e.g. `lprm_cli resample SMOS --plot -v`
```

### Co-varying params

`--zip a b` makes params `a` and `b` co-vary (same index) instead of forming their own cartesian factor. They need equal value counts.

### Windows

By default every combo is a pane in one window. `--window-by PARAM [PARAM ...]` groups combos sharing those param values into the same window.

### Running without tmux

`--here` skips tmux and runs every combo sequentially in the current pane. `--window-by`, `--layout`, `--attach` and session reuse are ignored.

### Waiting for completion

`--wait` blocks until every launched pane's command has finished, so `broadcast-tmux "..." --wait && next-cmd` works.

### Re-running against an existing session

Each pane is tagged with its combo. Running the same session name again diffs the combo sets and asks: rerun matched panes, add new ones, prune stale ones, attach, or kill and recreate. `--mode {rerun,prune,attach,kill}` answers that non-interactively; `--kill-existing` is shorthand for `--mode kill`.

See `broadcast-tmux --help` for the full flag reference.

## Claude Code skill

[`skills/broadcast-tmux/SKILL.md`](skills/broadcast-tmux/SKILL.md) teaches Claude Code to recognize loop-shaped requests and suggest `broadcast-tmux` calls for them. Symlink it into `~/.claude/skills/broadcast-tmux/SKILL.md` to use it.

## Shell integration

ble.sh placeholder highlighting (colors `{name}` and its matching `--name` flag) is a separate layer: [blesh-syntax-broadcast](https://github.com/ColinMoldenhauer/blesh-syntax-broadcast), shared with `juxt`. No tab-completion yet.
