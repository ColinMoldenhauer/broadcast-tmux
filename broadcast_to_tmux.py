#!/usr/bin/env python3
"""
Broadcast a parameterized command across a tmux session - one pane per
combination of parameter values.

Usage
-----
    # command as first positional argument:
    python broadcast_to_tmux.py \\
        "lprm_cli resample {sensor} --dielectric-model {model}" \\
        --tmux-session mysession \\
        --sensor AMSR2 SMOS GMI \\
        --model wang_schmugge park_2019

    # or equivalently with the -c/--command flag:
    python broadcast_to_tmux.py -c "..." --sensor ... --model ...

Any flag not recognized by the broadcaster itself is treated as a parameter
set: its values (space-separated, until the next `--flag`) form one axis of
the cartesian product. The example above expands to 3×2 = 6 panes.

Placeholders in `--command` use Python `str.format` syntax (`{name}`).
Hyphens in parameter names are converted to underscores in the template
(so `--aux-data-source` is referenced as `{aux_data_source}`).

Toggle flags
------------
`--toggle NAME [NAME ...]` adds on/off axes for optional command-line flags.
Reference each toggle as `{name}` in the command: it expands to the flag when
on and to an empty string when off. Every toggle doubles the number of combos.

    python broadcast_to_tmux.py "lprm_cli resample {sensor} {plot} {v}" \\
        --sensor AMSR2 SMOS --toggle plot v
    # -> 2 x 2 x 2 = 8 panes, e.g. `lprm_cli resample SMOS --plot -v`

A bare name expands to `-x` (single letter) or `--name` (underscores become
hyphens: `dry_run` -> `--dry-run`). Use `name=text` for any other format,
e.g. `--toggle plot="--plot --dpi 300" fast=--mode=fast`. Panes are titled
`plot=on` / `plot=off`; toggles behave like ordinary params for `--zip` and
`--window-by`, where they carry the values `on` and `off`.

Pane/window grouping
--------------------
By default every combo becomes a pane in a single window. Pass
`--window-by PARAM [PARAM ...]` to group combos: panes sharing the same
values for those params land in the same window.

Sequential / in-place execution
--------------------------------
Pass `--here` to skip tmux entirely and run each combo's command one after
another in the current pane. Combos are expanded exactly as above, but the
commands run sequentially (not in parallel) and tmux-only options
(`--window-by`, `--layout`, `--attach`, `--skip-busy`, session reuse) are
ignored.

Waiting for completion
-----------------------
Pass `--wait` to block until every pane's command has finished before the
script exits, e.g. `broadcast_to_tmux.py "..." --wait && echo all done`.
Each launched pane's command is followed by a `tmux wait-for -S` signal;
the main process blocks on all of them (only panes actually sent a command
this run - skip-busy skips and untouched panes don't count). A no-op with
`--here`, which already runs everything sequentially before returning.

Re-invocation
-------------
Each pane is tagged with its full combo via the tmux user option
`@broadcast-combo`. Running the script again against an existing session
compares combo sets and offers to rerun matched panes, add panes for new
combos, prune stale ones, attach, kill-and-recreate, or cancel. Pass
`--mode {rerun,prune,attach,kill}` to answer that prompt non-interactively
(so the invocation can be chained, e.g. with `--wait`); `--kill-existing`
remains as a shorthand for `--mode kill`. There is no `--mode` for cancel -
just don't run the script.
"""
import argparse
import itertools
import os
import shlex
import socket
import string
import subprocess
import sys
import uuid
from dataclasses import dataclass
from typing import Iterable


# TODO: running once with --group-by res, then with --group-by ov seems to not be working smoothly


TEMPLATE_OPT = "@broadcast-template"
COMBO_OPT = "@broadcast-combo"
WINDOW_BY_OPT = "@broadcast-window-by"


def parse_param_sets(unknown: list[str]) -> dict[str, list[str]]:
    """Turn leftover argv (`['--foo', 'a', 'b', '--bar', 'x']`) into
    `{'foo': ['a', 'b'], 'bar': ['x']}`.

    Hyphens in flag names become underscores so the result is usable as a
    `str.format` keyword map.
    """
    params: dict[str, list[str]] = {}
    current: str | None = None
    for arg in unknown:
        if arg.startswith("--"):
            current = arg[2:].replace("-", "_")
            if current in params:
                raise SystemExit(f"Duplicate parameter flag: --{arg[2:]}")
            params[current] = []
        else:
            if current is None:
                raise SystemExit(
                    f"Value {arg!r} has no preceding --flag. "
                    "Parameter sets must be given as '--name val1 val2 ...'."
                )
            params[current].append(arg)
    for name, values in params.items():
        if not values:
            raise SystemExit(
                f"--{name.replace('_', '-')} was given no values "
                "(parameter sets need at least one value)."
            )
    return params


TOGGLE_VALUES = ["off", "on"]


def find_glued_only_params(command: str, names: Iterable[str]) -> set[str]:
    """Params among `names` whose every `{name}` occurrence in `command` is
    glued to adjacent non-whitespace text (e.g. 'fixed/{name}' or
    'h{name}') rather than standing alone as a flag value or positional
    argument (e.g. '-o {name}' or '--flag {name}').

    Such a param likely only shapes an output path or pane label and never
    reaches the inner command as an actual argument - the swept value looks
    used (it appears in the command) but silently has no effect on what
    runs, which is easy to miss since nothing errors.
    """
    names = set(names)
    segments = list(string.Formatter().parse(command))
    standalone: set[str] = set()
    for i, (literal, field, _spec, _conv) in enumerate(segments):
        if not field:
            continue
        name = field.split(".")[0].split("[")[0]
        if name not in names:
            continue
        before_ok = literal == "" or literal[-1].isspace()
        next_literal = segments[i + 1][0] if i + 1 < len(segments) else ""
        after_ok = next_literal == "" or next_literal[0].isspace()
        if before_ok and after_ok:
            standalone.add(name)
    return names - standalone


def parse_toggles(specs: list[str]) -> dict[str, str]:
    """Turn `--toggle` specs into `{name: flag_text}`.

    `plot` -> `--plot`, `v` -> `-v`, `dry-run` -> `--dry-run`; `name=text`
    uses `text` verbatim as the flag text.
    """
    toggles: dict[str, str] = {}
    for spec in specs:
        if "=" in spec:
            raw_name, text = spec.split("=", 1)
            if not text:
                raise SystemExit(f"--toggle {spec!r} has an empty flag text.")
        else:
            raw_name, text = spec, None
        name = raw_name.replace("-", "_")
        if not name.isidentifier():
            raise SystemExit(
                f"Invalid --toggle name {raw_name!r}. Use a plain name "
                "(e.g. 'plot' or 'v'), or 'name=--flag text' for custom flags."
            )
        if name in toggles:
            raise SystemExit(f"Duplicate --toggle: {raw_name!r}")
        if text is None:
            text = f"-{name}" if len(name) == 1 else "--" + name.replace("_", "-")
        toggles[name] = text
    return toggles


def render_combo(combo: dict[str, str], toggles: dict[str, str]) -> dict[str, str]:
    """Return the `str.format` mapping for a combo: toggles expand to their
    flag text (on) or an empty string (off). Everything else is unchanged."""
    out = dict(combo)
    for name, text in toggles.items():
        out[name] = text if combo[name] == "on" else ""
    return out


def combo_tag(combo: dict[str, str], keys: Iterable[str]) -> str:
    return "_".join(str(combo[k]) for k in keys)


def pane_title(combo: dict[str, str], keys: Iterable[str]) -> str:
    keys = list(keys)
    if not keys:
        return "only"
    return " | ".join(f"{k}={combo[k]}" for k in keys)


def combo_key(combo: dict[str, str]) -> str:
    """Stable, window-by-independent identity string for a combo.

    Keys are sorted so two runs that only differ in --window-by still produce
    the same key for the same combo.
    """
    return ";".join(f"{k}={combo[k]}" for k in sorted(combo))


def attach_or_switch(session_name: str) -> None:
    """Hand the terminal over to tmux, replacing this Python process."""
    sys.stdout.flush()
    if os.environ.get("TMUX"):
        os.execvp("tmux", ["tmux", "switch-client", "-t", session_name])
    else:
        os.execvp("tmux", ["tmux", "attach", "-t", session_name])


def read_session_option(session, name: str) -> str | None:
    """Read a user option (e.g. '@broadcast-template') from a session."""
    try:
        result = session.cmd("show-options", "-v", name)
    except Exception:
        return None
    stdout = getattr(result, "stdout", None)
    if not stdout:
        return None
    return stdout[0] or None


_IDLE_SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh", "csh", "ash"}


def list_existing_panes(session) -> dict[str, tuple[str, str, str]]:
    """Return `{combo_key: (pane_id, window_name, pane_current_command)}` for
    every pane in `session` carrying the @broadcast-combo user option. Panes
    without it (not created by this tool) are skipped."""
    result = session.cmd(
        "list-panes", "-s", "-F",
        "#{pane_id}\t#{window_name}\t#{pane_current_command}\t#{" + COMBO_OPT + "}",
    )
    out: dict[str, tuple[str, str, str]] = {}
    for line in getattr(result, "stdout", None) or []:
        parts = line.split("\t")
        if len(parts) < 4 or not parts[3]:
            continue
        pane_id, window_name, cur_cmd, key = parts[0], parts[1], parts[2], parts[3]
        out[key] = (pane_id, window_name, cur_cmd)
    return out


def is_pane_busy(current_command: str) -> bool:
    """True if the pane's foreground command is not a known shell (i.e.,
    something is running). Heuristic — unknown shells will register as busy."""
    return current_command not in _IDLE_SHELLS


def prompt_existing_action(
    session_name: str,
    n_matched: int,
    n_new: int,
    n_stale: int,
    window_by_warning: str | None,
    n_busy_matched: int = 0,
) -> str:
    """Ask the user what to do with an existing session.

    Returns one of 'r', 'p', 'a', 'k', 'c'. Default is 'r' only when at least
    one combo matches an existing pane; otherwise 'k' (the session's contents
    don't line up with the current invocation, so fresh-start is the sane
    default).

    `n_busy_matched` is the number of matched panes currently running a
    foreground command; when --skip-busy is set, those will be skipped on rerun.
    Pass 0 if skip-busy is not in effect.
    """
    n_rerun = max(0, n_matched - n_busy_matched)
    rerun_possible = bool(n_rerun or n_new)
    entries: list[tuple[str, str]] = []  # (label, explanation)
    if rerun_possible:
        parts = []
        if n_matched:
            label = f"rerun {n_rerun}"
            if n_busy_matched:
                label += f" (skip {n_busy_matched} busy)"
            parts.append(label)
        if n_new:
            parts.append(f"add {n_new} new")
        entries.append((
            f"[r]  {' + '.join(parts)}",
            "re-send command to matched panes and open panes for new combos",
        ))
        if n_stale:
            entries.append((
                f"[p]  prune {n_stale} stale + [r]",
                "also kill panes for combos no longer in this run",
            ))
    entries.append(("[a]  attach", "open existing session, no changes"))
    entries.append(("[k]  kill & recreate", "tear down existing and rebuild from scratch"))
    entries.append(("[c]  cancel", ""))

    label_w = max(len(label) for label, _ in entries)
    default = "r" if n_rerun > 0 or n_new > 0 else "k"

    matched_str = str(n_matched)
    if n_busy_matched:
        matched_str += f" ({n_busy_matched} busy)"
    lines = [
        f"Session {session_name!r} already exists: "
        f"{matched_str} matched, {n_new} new, {n_stale} stale."
    ]
    if window_by_warning:
        lines.append(f"  WARNING: {window_by_warning}")
    lines.append("")
    for label, explanation in entries:
        pad = " " * (label_w - len(label))
        if explanation:
            lines.append(f"  {label}{pad}   - {explanation}")
        else:
            lines.append(f"  {label}")
    lines.append("")
    lines.append(f"  Choice [{default}]: ")
    resp = input("\n".join(lines)).strip().lower() or default
    return resp[:1]


@dataclass
class PanePlan:
    combo: dict[str, str]
    combo_key: str
    win_name: str
    pane_tag: str
    title: str
    cmd: str
    wait_signal: str | None = None


def wait_for_signals(entries: list[tuple[str, str]]) -> None:
    """Block until every `(title, signal)` pair has fired via `tmux wait-for
    -S signal` (appended to each pane's command by `--wait`).

    Waits sequentially, one signal at a time - but since each signal is
    independent of the others, this still waits for all of them regardless
    of which pane actually finishes first.
    """
    total = len(entries)
    if not total:
        return
    print(f"\nWaiting for {total} pane command(s) to finish...")
    for i, (title, signal) in enumerate(entries, 1):
        subprocess.run(["tmux", "wait-for", signal])
        print(f"  [{i}/{total}] done: {title}")
    print("All commands finished.")


def run_here(plans: list[PanePlan], args, params: dict[str, list[str]]) -> None:
    """Run each plan's command sequentially in the current pane.

    Commands run one after another via the shell (not in parallel). A
    `--pre-command`, if given, is prepended with `&&` so it shares the same
    shell as the main command (e.g. so `source .venv/bin/activate` takes
    effect). Returns after all combos finish; exits non-zero if any failed.
    """
    total = len(plans)
    print(f"\nRunning {total} command(s) sequentially here ({socket.gethostname()})")
    print(f"  Template          : {args.command}")
    print("    with parameters")
    for name, vals in params.items():
        print(f"      {name:14s}: {vals}")
    if args.dry_run:
        print("  DRY-RUN           : commands are echoed, not run.")
    print()

    failures: list[tuple[str, int]] = []
    for i, plan in enumerate(plans, 1):
        header = plan.title or plan.pane_tag
        print(f"\n{'=' * 70}")
        print(f"[{i}/{total}] {header}")
        print(f"{'=' * 70}", flush=True)
        cmd = plan.cmd
        if args.pre_command:
            cmd = f"{args.pre_command} && {cmd}"
        rc = subprocess.run(cmd, shell=True).returncode
        if rc != 0:
            failures.append((header, rc))
            print(f"  ↳ exited with code {rc}", flush=True)

    print(f"\nDone: {total - len(failures)} ok, {len(failures)} failed.")
    for header, rc in failures:
        print(f"  FAIL ({rc}): {header}")
    if failures:
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
        allow_abbrev=False,
    )
    core = parser.add_argument_group("command & session")
    core.add_argument(
        "-c", "--command", default=None,
        help="Command template with {param} placeholders. "
             "May also be passed as the first positional argument.",
    )
    core.add_argument(
        "-s", "--tmux-session", default="broadcast",
        help="tmux session name (default: %(default)s).",
    )

    params_group = parser.add_argument_group("parameter combination")
    params_group.add_argument(
        "--zip", dest="zip_groups", action="append", nargs="+",
        default=[], metavar="PARAM",
        help="Co-vary the given params instead of taking their cartesian "
             "product. They must have the same number of values. Repeat "
             "the flag to declare multiple independent zip groups. "
             "Example: --par a b --subdir x y --zip par subdir → 2 combos, "
             "not 4.",
    )

    params_group.add_argument(
        "--toggle", dest="toggles", action="extend", nargs="+", default=[],
        metavar="NAME[=TEXT]",
        help="On/off axes for optional flags. '{name}' in the command expands "
             "to the flag when on and to '' when off. A bare name becomes "
             "'-x' (single letter) or '--name' ('dry_run' -> '--dry-run'); "
             "use name=text for other formats, e.g. plot=\"--plot --dpi 300\". "
             "Example: --toggle plot v → 2x2 combos.",
    )

    windowing = parser.add_argument_group("windowing & display")
    windowing.add_argument(
        "--window-by", nargs="+", default=[], metavar="PARAM",
        help="Group combos into separate windows by these param names.",
    )
    windowing.add_argument(
        "--window-name-template", default=None,
        help="Optional str.format template for window names "
             "(defaults to joining --window-by values with '__').",
    )
    windowing.add_argument(
        "--layout", default="tiled",
        help="tmux layout for each window (default: %(default)s).",
    )
    windowing.add_argument(
        "--title", action=argparse.BooleanOptionalAction, default=True,
        help="Show per-pane titles in the top window border (default: on). "
             "Pass --no-title to disable.",
    )

    execution = parser.add_argument_group("execution")
    execution.add_argument(
        "--dry-run", action="store_true",
        help="Prefix each command with 'echo' so panes print instead of run.",
    )
    execution.add_argument(
        "--pre-command", default=None,
        help="Command to send to every pane before the main command "
             "(e.g. 'source .venv/bin/activate').",
    )
    execution.add_argument(
        "--here", action="store_true",
        help="Run the commands sequentially in the current pane instead of "
             "launching a tmux session (one combo after another). Ignores "
             "tmux-only options like --window-by, --layout and --attach.",
    )
    execution.add_argument(
        "--wait", action="store_true",
        help="Block until every pane's command has finished before exiting "
             "(so 'broadcast-tmux \"cmd\" --wait && next-cmd' works). "
             "No-op with --here, which already runs sequentially.",
    )

    existing_session = parser.add_argument_group("existing-session handling")
    existing_session.add_argument(
        "-a", "--attach", action="store_true",
        help="After launching, attach (or switch to, if already inside tmux) "
             "the created session. Replaces this process with tmux.",
    )
    existing_session.add_argument(
        "--skip-busy", action="store_true",
        help="On rerun, skip matched panes that have a command currently "
             "running (detected via pgrep on the pane's shell PID).",
    )
    existing_session.add_argument(
        "--kill-existing", action="store_true",
        help="Kill an existing session with the same name without prompting. "
             "Equivalent to --mode kill.",
    )
    existing_session.add_argument(
        "--mode", choices=["rerun", "prune", "attach", "kill"], default=None,
        help="Non-interactive choice for what to do when the session "
             "already exists, matching the [r]/[p]/[a]/[k] prompt: 'rerun' "
             "resends to matched panes and adds new ones, 'prune' also "
             "kills stale panes first, 'attach' opens the session unchanged, "
             "'kill' tears down and recreates. Skips the prompt entirely; "
             "'cancel' has no --mode equivalent (just don't run the script).",
    )

    # Positional command: if the first argv entry isn't a flag, treat it as
    # the command template. Handled manually (not via argparse `nargs='?'`)
    # because parse_known_args would happily consume an unknown --flag's value
    # as the positional, corrupting param parsing.
    raw_argv = sys.argv[1:]
    positional_cmd: str | None = None
    if raw_argv and not raw_argv[0].startswith("-"):
        positional_cmd = raw_argv[0]
        raw_argv = raw_argv[1:]

    args, unknown = parser.parse_known_args(raw_argv)

    if positional_cmd is not None and args.command is not None:
        raise SystemExit(
            "Command given twice: as positional argument and via -c/--command. "
            "Pick one."
        )
    if positional_cmd is None and args.command is None:
        raise SystemExit(
            "No command given. Pass it as the first positional argument "
            "or via -c/--command."
        )
    args.command = args.command or positional_cmd

    if args.kill_existing and args.mode and args.mode != "kill":
        raise SystemExit(
            f"--kill-existing conflicts with --mode {args.mode!r} "
            "(--kill-existing is equivalent to --mode kill). Pick one."
        )

    params = parse_param_sets(unknown)

    toggles = parse_toggles(args.toggles)
    for name in toggles:
        if name in params:
            raise SystemExit(
                f"--{name.replace('_', '-')} is used both as --toggle and as "
                "a parameter axis. Pick one."
            )
        params[name] = list(TOGGLE_VALUES)
    try:
        used_fields = {
            field.split(".")[0].split("[")[0]
            for _, field, _, _ in string.Formatter().parse(args.command)
            if field
        }
    except ValueError as e:
        raise SystemExit(f"--command template is invalid: {e}")
    for name in toggles:
        if name not in used_fields:
            raise SystemExit(
                f"--toggle {name!r} is not referenced in the command. "
                f"Add '{{{name}}}' where the flag should go."
            )

    glued_only = find_glued_only_params(args.command, set(params) - set(toggles))
    for name in sorted(glued_only):
        flag = name.replace("_", "-")
        print(
            f"WARNING: '{{{name}}}' only appears glued into a longer path/string "
            f"(e.g. '.../{{{name}}}' or 'h{{{name}}}'), never as a standalone flag "
            f"value. If --{flag} is meant to change what the inner command does "
            f"(not just name its output), make sure it's also passed as an actual "
            f"argument, e.g. '--some-flag {{{name}}}'.",
            file=sys.stderr,
        )

    for key in args.window_by:
        key_norm = key.replace("-", "_")
        if key_norm not in params:
            raise SystemExit(
                f"--window-by references unknown param {key!r}. "
                f"Known params: {sorted(params)}"
            )
    window_keys = [k.replace("-", "_") for k in args.window_by]

    # Validate zip groups and build cartesian factors: each zip group becomes
    # a single factor whose values are dicts of co-varying params; ungrouped
    # params each stay a one-key factor.
    zipped_keys: set[str] = set()
    factors: list[list[dict[str, str]]] = []
    for group in args.zip_groups:
        norm = [k.replace("-", "_") for k in group]
        if len(norm) < 2:
            raise SystemExit(f"--zip needs at least two params, got {group!r}.")
        for k in norm:
            if k not in params:
                raise SystemExit(
                    f"--zip references unknown param {k!r}. "
                    f"Known params: {sorted(params)}"
                )
            if k in zipped_keys:
                raise SystemExit(
                    f"Param {k!r} appears in multiple --zip groups."
                )
        lengths = {k: len(params[k]) for k in norm}
        if len(set(lengths.values())) > 1:
            raise SystemExit(
                f"--zip params must have equal value counts, got {lengths}."
            )
        zipped_keys.update(norm)
        factors.append([dict(zip(norm, row)) for row in zip(*(params[k] for k in norm))])

    for name, vals in params.items():
        if name not in zipped_keys:
            factors.append([{name: v} for v in vals])

    combos: list[dict[str, str]] = []
    for tup in itertools.product(*factors) if factors else [()]:
        merged: dict[str, str] = {}
        for d in tup:
            merged.update(d)
        combos.append(merged)
    if not combos:
        combos = [{}]
    names = list(params.keys())

    # Validate the template against one combo so we fail early with a clear
    # message instead of mid-launch halfway through tmux setup.
    try:
        args.command.format(**render_combo(combos[0], toggles))
    except KeyError as e:
        raise SystemExit(
            f"Unknown placeholder {e} in command. "
            f"Add at least one value via '--{e} VALUE' or remove from command. "
            f"Known params: {sorted(params)}"
        )
    except (IndexError, ValueError) as e:
        raise SystemExit(f"--command template is invalid: {e}")

    # Zipped params co-vary, so secondary members of each zip group carry
    # no info beyond the first — drop them from titles/tags to avoid clutter.
    zip_secondary: set[str] = set()
    for group in args.zip_groups:
        norm = [k.replace("-", "_") for k in group]
        zip_secondary.update(norm[1:])

    # Build one plan per combo.
    pane_keys = [n for n in names if n not in window_keys and n not in zip_secondary]
    # Panes without pane_keys (--window-by covers every param) still get a
    # readable title from the full combo.
    title_keys = pane_keys or [n for n in names if n not in zip_secondary] or names
    run_id = uuid.uuid4().hex[:8]
    plans: list[PanePlan] = []
    for idx, combo in enumerate(combos):
        cmd = args.command.format(**render_combo(combo, toggles))
        if args.dry_run:
            cmd = "echo " + shlex.quote(cmd)
        wait_signal = None
        if args.wait and not args.here:
            wait_signal = f"bcast_{run_id}_{idx}"
            cmd = f"{cmd}; tmux wait-for -S {wait_signal}"
        if window_keys:
            if args.window_name_template:
                win_name = args.window_name_template.format(**combo)
            else:
                win_name = "__".join(str(combo[k]) for k in window_keys)
        else:
            win_name = "panes"
        plans.append(PanePlan(
            combo=combo,
            combo_key=combo_key(combo),
            win_name=win_name,
            pane_tag=combo_tag(combo, pane_keys) if pane_keys else "only",
            title=pane_title(combo, title_keys),
            cmd=cmd,
            wait_signal=wait_signal,
        ))

    plans_by_key = {p.combo_key: p for p in plans}
    win_counts: dict[str, int] = {}
    for p in plans:
        win_counts[p.win_name] = win_counts.get(p.win_name, 0) + 1

    # Sequential, in-place execution: bypass tmux entirely.
    if args.here:
        run_here(plans, args, params)
        return

    # Summary
    print(f"\nBroadcast summary ({socket.gethostname()})")
    print(f"  Template          : {args.command}")
    print("    with parameters")
    for name, vals in params.items():
        print(f"      {name:14s}: {vals}")
    print("  ─")
    print(f"  Session           : {args.tmux_session}")
    print(f"  Windows × panes   : {len(win_counts)} × (up to {max(win_counts.values()) if win_counts else 0})")
    print(f"  Total panes       : {len(plans)}")
    if args.dry_run:
        print("  DRY-RUN           : panes will echo commands, not run them.")
    print()

    def apply_title_options(window) -> None:
        if args.title:
            window.cmd("set-option", "-w", "pane-border-status", "top")
            window.cmd("set-option", "-w", "pane-border-format", " #{pane_title} ")

    def place_plan(session, plan: PanePlan) -> None:
        """Create (or reuse) the target window, add a pane, tag it with
        the combo key, set its title, and send the command."""
        target = None
        for w in session.windows:
            if w.window_name == plan.win_name:
                target = w
                break
        if target is None:
            target = session.new_window(window_name=plan.win_name, attach=False)
            apply_title_options(target)
            pane = target.active_pane
        else:
            target.select_layout(args.layout)
            pane = target.split(attach=False)
        if args.title:
            pane.cmd("select-pane", "-T", plan.title)
        pane.cmd("set-option", "-p", COMBO_OPT, plan.combo_key)
        if args.pre_command:
            pane.send_keys(args.pre_command)
        pane.send_keys(plan.cmd)
        target.select_layout(args.layout)

    # tmux launch (imported lazily so --here works without libtmux/tmux).
    import libtmux

    server = libtmux.Server()
    existing = None
    if server.has_session(args.tmux_session):
        existing = server.sessions.get(session_name=args.tmux_session)
        if existing is None:
            print(
                f"tmux reports session {args.tmux_session!r} exists but "
                "libtmux can't fetch it. Aborting.",
                file=sys.stderr,
            )
            sys.exit(1)

    if existing is not None:
        existing_panes = list_existing_panes(existing)
        current_keys = set(plans_by_key)
        existing_keys = set(existing_panes)
        matched = current_keys & existing_keys
        new_keys = current_keys - existing_keys
        stale_keys = existing_keys - current_keys

        # Precompute which matched panes are currently busy so the prompt can
        # show it and the rerun loop can skip them with no second lookup.
        busy_matched: set[str] = {
            key for key in matched if is_pane_busy(existing_panes[key][2])
        }

        stored_window_by = read_session_option(existing, WINDOW_BY_OPT) or ""
        current_window_by = ";".join(window_keys)

        # Matched panes whose current window != new target window - these
        # will get moved into the correct target when [r] or [p] runs.
        moves: list[tuple[str, str, str]] = []  # (pane_id, src_win, target_win)
        for key in matched:
            pane_id, src_win, _cmd = existing_panes[key]
            target_win = plans_by_key[key].win_name
            if src_win != target_win:
                moves.append((pane_id, src_win, target_win))

        window_by_warning = None
        if stored_window_by != current_window_by:
            window_by_warning = (
                f"--window-by differs (was {stored_window_by or '(none)'!r}, "
                f"now {current_window_by or '(none)'!r}). "
                f"[r]/[p] will reshuffle {len(moves)} matched pane(s) "
                "into the new layout."
            )

        mode_to_choice = {"rerun": "r", "prune": "p", "attach": "a", "kill": "k"}
        if args.mode:
            choice = mode_to_choice[args.mode]
        elif args.kill_existing:
            choice = "k"
        else:
            choice = prompt_existing_action(
                args.tmux_session,
                len(matched), len(new_keys), len(stale_keys),
                window_by_warning,
                n_busy_matched=len(busy_matched) if args.skip_busy else 0,
            )

        if choice == "k":
            existing.kill()
            existing = None  # fall through to fresh-create branch
        elif choice in ("r", "p"):
            pruned: list[str] = []
            if choice == "p":
                for key in stale_keys:
                    pane_id, _wn, _cmd = existing_panes[key]
                    server.cmd("kill-pane", "-t", pane_id)
                    pruned.append(pane_id)

            # Reshuffle: relocate matched panes whose target window changed.
            # break-pane handles the "target window doesn't exist yet" case
            # in one step (moves pane into a freshly-named window). Remaining
            # movers join into the (now-existing) target.
            moved_pane_ids: set[str] = set()
            if moves:
                existing_win_names = {w.window_name for w in existing.windows}
                created_targets: set[str] = set()
                for pane_id, _src, target in moves:
                    if target in existing_win_names or target in created_targets:
                        continue
                    server.cmd("break-pane", "-s", pane_id, "-n", target)
                    created_targets.add(target)
                    moved_pane_ids.add(pane_id)
                if created_targets:
                    for w in existing.windows:
                        if w.window_name in created_targets:
                            apply_title_options(w)
                for pane_id, _src, target in moves:
                    if pane_id in moved_pane_ids:
                        continue
                    server.cmd(
                        "join-pane", "-s", pane_id,
                        "-t", f"{args.tmux_session}:{target}",
                    )
                    moved_pane_ids.add(pane_id)

            busy_skipped: list[str] = []
            sent_signals: list[tuple[str, str]] = []
            for key in matched:
                pane_id, _wn, _cmd = existing_panes[key]
                plan = plans_by_key[key]
                # Titles depend on title_keys which shifts when --window-by
                # changes, so refresh titles on matched panes every run.
                if args.title:
                    server.cmd("select-pane", "-t", pane_id, "-T", plan.title)
                if args.skip_busy and key in busy_matched:
                    busy_skipped.append(pane_id)
                    continue
                server.cmd("send-keys", "-t", pane_id, plan.cmd, "Enter")
                if plan.wait_signal:
                    sent_signals.append((plan.title, plan.wait_signal))
            for key in new_keys:
                place_plan(existing, plans_by_key[key])
                plan = plans_by_key[key]
                if plan.wait_signal:
                    sent_signals.append((plan.title, plan.wait_signal))
            for w in existing.windows:
                w.select_layout(args.layout)
            existing.cmd("set-option", TEMPLATE_OPT, args.command)
            existing.cmd("set-option", WINDOW_BY_OPT, current_window_by)

            print(
                f"\nSession {args.tmux_session!r} updated: "
                f"rerun {len(matched) - len(busy_skipped)}, "
                f"added {len(new_keys)}, "
                f"pruned {len(pruned)}, moved {len(moved_pane_ids)}, "
                f"skipped-busy {len(busy_skipped)}."
            )
            if args.wait:
                wait_for_signals(sent_signals)
            if args.attach:
                attach_or_switch(args.tmux_session)
            else:
                print(f"\nAttach: tmux attach -t {args.tmux_session}")
            return
        elif choice == "a":
            attach_or_switch(args.tmux_session)
            return
        else:
            print("Aborted.", file=sys.stderr)
            sys.exit(1)

    # Fresh creation. A disposable bootstrap window lets every plan go through
    # place_plan() (which creates-or-reuses by name), keeping one code path.
    BOOTSTRAP = "_broadcast_bootstrap_"
    session = server.new_session(
        session_name=args.tmux_session,
        window_name=BOOTSTRAP,
        attach=False,
    )
    session.cmd("set-option", TEMPLATE_OPT, args.command)
    session.cmd("set-option", WINDOW_BY_OPT, ";".join(window_keys))
    bootstrap_window = session.active_window

    for plan in plans:
        place_plan(session, plan)

    bootstrap_window.kill()

    for w in session.windows:
        w.select_layout(args.layout)
    session.windows[0].select()

    print(f"tmux session {args.tmux_session!r} launched "
          f"({len(win_counts)} window(s), {len(plans)} pane(s)).")
    print("\nWindows → panes:")
    by_win: dict[str, list[PanePlan]] = {}
    for p in plans:
        by_win.setdefault(p.win_name, []).append(p)
    for win_name, entries in by_win.items():
        print(f"  {win_name}")
        for entry in entries:
            print(f"      {entry.pane_tag}")

    if args.wait:
        wait_for_signals([(p.title, p.wait_signal) for p in plans if p.wait_signal])

    if args.attach:
        attach_or_switch(args.tmux_session)
    else:
        print(f"\nAttach: tmux attach -t {args.tmux_session}")


if __name__ == "__main__":
    main()
