#!/usr/bin/env python3
"""Prepare failed Q-Chem Slurm jobs for safe resubmission."""

import argparse
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from collections import defaultdict
from pathlib import Path

DEFAULT_SCRATCH = Path("/clusterfs/mhg-data/yaoshen/scf_read")


def read_text(path):
    try:
        return path.read_text(errors="ignore")
    except FileNotFoundError:
        return ""


def parse_failed_section(failed_file, reason):
    lines = read_text(failed_file).splitlines()
    header = f"[{reason}]"
    in_section = False
    scripts = []
    base = failed_file.resolve().parents[1] if failed_file.name == "failed.txt" else Path.cwd()
    for line in lines:
        if line.strip() == header:
            in_section = True
            continue
        if in_section and line.startswith("[") and line.endswith("]"):
            break
        if not in_section:
            continue
        m = re.match(r"\s+([^/\s]+)/(.+?)\s+-\s+", line)
        if not m:
            continue
        system = m.group(2)
        scripts.append(base / f"{system}.sh")
    return scripts


def shell_assign(text, name):
    m = re.search(rf"(?m)^\s*export\s+{re.escape(name)}=(.+?)\s*$", text)
    if not m:
        return None
    return m.group(1).strip().strip('"').strip("'")


def parse_sbatch(text, key):
    m = re.search(rf"(?m)^#SBATCH\s+--{re.escape(key)}=(\S+)", text)
    return m.group(1) if m else "<missing>"


def parse_qchem_command(text):
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "qchem" not in line:
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if parts and Path(parts[0]).name == "qchem":
            return parts
    return None


def qchem_paths(script, text):
    cmd = parse_qchem_command(text)
    if not cmd:
        return None, None, None
    positional = [p for p in cmd[1:] if not p.startswith("-")]
    if len(positional) < 3:
        return None, None, None
    input_path = (script.parent / positional[-3]).resolve()
    output_path = (script.parent / positional[-2]).resolve()
    scratch_arg = positional[-1]
    qcscratch = shell_assign(text, "QCSCRATCH")
    scratch_root = Path(qcscratch) if qcscratch else DEFAULT_SCRATCH
    scratch_path = Path(scratch_arg)
    if not scratch_path.is_absolute():
        scratch_path = scratch_root / scratch_path
    return input_path, output_path, scratch_path.resolve()


def parse_job_name(script, text):
    m = re.search(r"(?m)^#SBATCH\s+-J\s+(\S+)", text)
    if m:
        return m.group(1)
    m = re.search(r"(?m)^#SBATCH\s+--job-name=(\S+)", text)
    if m:
        return m.group(1)
    return script.stem


def output_succeeded(output_path):
    text = read_text(output_path)
    if not text:
        return False
    lower = text.lower()
    if "q-chem fatal error" in lower or "fatal error occurred" in lower:
        return False
    markers = [
        "thank you very much for using q-chem",
        "total job time:",
        "mission accomplished",
    ]
    return any(marker in lower for marker in markers)


def query_active_jobs():
    user = os.environ.get("USER") or os.environ.get("LOGNAME")
    cmd = ["squeue", "-h", "-t", "PD,R", "-o", "%i|%j|%T"]
    if user:
        cmd[1:1] = ["-u", user]
    try:
        result = subprocess.run(
            cmd,
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None, "squeue timed out"
    except OSError as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, (result.stderr.strip() or result.stdout.strip())
    active = defaultdict(list)
    for line in result.stdout.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 3:
            continue
        job_id, name, state = parts
        active[name].append((job_id, state))
    return active, None


def expand_shell_path(value, script, text):
    qcscratch = shell_assign(text, "QCSCRATCH")
    replacements = {
        "$QCSCRATCH": qcscratch or str(DEFAULT_SCRATCH),
        "${QCSCRATCH}": qcscratch or str(DEFAULT_SCRATCH),
    }
    for old, new in replacements.items():
        value = value.replace(old, new)
    path = Path(value.rstrip("/"))
    if not path.is_absolute():
        path = script.parent / path
    return path.resolve()


def is_copy_to_scratch(line, script, text, scratch):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    try:
        parts = shlex.split(stripped)
    except ValueError:
        return False
    if not parts:
        return False
    cmd = Path(parts[0]).name
    if cmd == "cp":
        operands = [p for p in parts[1:] if not p.startswith("-")]
        if len(operands) < 2:
            return False
        dest = expand_shell_path(operands[-1], script, text)
        return dest == scratch
    if cmd == "rsync":
        operands = [p for p in parts[1:] if not p.startswith("-")]
        if len(operands) < 2:
            return False
        dest = expand_shell_path(operands[-1].rstrip("/"), script, text)
        return dest == scratch
    return False


def remove_existing_copy_lines(script, text, scratch):
    if not scratch.is_dir():
        return text, 0
    output = []
    removed = 0
    for line in text.splitlines(True):
        if is_copy_to_scratch(line, script, text, scratch):
            removed += 1
            continue
        output.append(line)
    return "".join(output), removed


def clean_qarchive(scratch):
    removed = 0
    if not scratch.is_dir():
        return 0
    for path in scratch.rglob("qarchive.h5"):
        path.unlink()
        removed += 1
    return removed


def nested_orbital_dirs(scratch):
    if not scratch.is_dir():
        return []
    nested = []
    for child in scratch.iterdir():
        if child.is_dir():
            nested.append(child)
    return sorted(nested)


def remove_nested_orbital_dirs(scratch):
    removed = 0
    for path in nested_orbital_dirs(scratch):
        remove_tree(path)
        removed += 1
    return removed


def remove_tree(path):
    for child in path.iterdir():
        if child.is_dir():
            remove_tree(child)
        else:
            child.unlink()
    path.rmdir()


def partition_memory_mb(partition):
    try:
        result = subprocess.run(
            ["sinfo", "-N", "-h", "-p", partition, "-o", "%m"],
            universal_newlines=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        return None, "sinfo timed out"
    except OSError as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, (result.stderr.strip() or result.stdout.strip())
    values = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            values.append(int(line))
    if not values:
        return None, "no numeric memory values returned by sinfo"
    return max(values), None


def preview_file(path, max_lines):
    lines = read_text(path).splitlines()
    if not lines:
        return f"<empty or missing: {path}>"
    shown = lines[:max_lines]
    suffix = "" if len(lines) <= max_lines else f"\n... ({len(lines) - max_lines} more lines)"
    return "\n".join(shown) + suffix


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("inspect", help="inspect, optionally clean, and optionally submit target jobs")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--failed-file", type=Path, help="failed.txt report containing [Reason] sections")
    source.add_argument("--scripts", nargs="+", type=Path, help="explicit .sh files")
    p.add_argument("--reason", help="reason section to parse from --failed-file")
    p.add_argument(
        "--clean-qarchive",
        action="store_true",
        help="remove qarchive.h5 files under existing target scratch folders; --submit always does this for submitted candidates",
    )
    p.add_argument("--remove-existing-copy-lines", action="store_true", help="remove cp/rsync orbital-folder copy lines from scripts when the target scratch folder already exists")
    p.add_argument("--remove-nested-orbitals", action="store_true", help="remove nested directories inside existing target scratch/orbital folders")
    p.add_argument("--submit", action="store_true", help="submit target scripts with sbatch")
    p.add_argument("--show-in-lines", type=int, default=80, help="lines of representative .in file to print")
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.error("a subcommand is required")

    if args.failed_file:
        if not args.reason:
            parser.error("--reason is required with --failed-file")
        scripts = parse_failed_section(args.failed_file, args.reason)
    else:
        scripts = [s.resolve() for s in args.scripts]

    scripts = sorted(dict.fromkeys(scripts))
    if not scripts:
        print("No target scripts found.", file=sys.stderr)
        return 2

    active_jobs, active_error = query_active_jobs()
    partitions: Counter[tuple[str, str, str, str]] = Counter()
    missing_scripts = []
    missing_inputs = []
    missing_qchem = []
    successful_outputs = []
    active_queue = []
    records = []
    scratch_paths = []
    input_paths = []
    removed = 0
    removed_nested = 0
    removed_copy_lines = 0
    scripts_with_copy_lines_removed = 0
    nested_dirs = []

    for script in scripts:
        text = read_text(script)
        if not text:
            missing_scripts.append(script)
            continue
        partitions[(parse_sbatch(text, "partition"), parse_sbatch(text, "account"), parse_sbatch(text, "qos"), parse_sbatch(text, "mem"))] += 1
        inp, out, scratch = qchem_paths(script, text)
        if inp is None or out is None or scratch is None:
            missing_qchem.append(script)
            continue
        job_name = parse_job_name(script, text)
        succeeded = output_succeeded(out)
        active_info = active_jobs.get(job_name, []) if active_jobs is not None else []
        record = {
            "script": script,
            "text": text,
            "input": inp,
            "output": out,
            "scratch": scratch,
            "job_name": job_name,
            "succeeded": succeeded,
            "active_info": active_info,
        }
        records.append(record)
        if succeeded:
            successful_outputs.append(record)
        if active_info:
            active_queue.append(record)
        input_paths.append(inp)
        scratch_paths.append(scratch)
        if not inp.exists():
            missing_inputs.append(inp)
        is_candidate = not succeeded and not active_info and active_error is None
        if args.clean_qarchive and is_candidate:
            removed += clean_qarchive(scratch)
        current_nested = nested_orbital_dirs(scratch)
        nested_dirs.extend(current_nested)
        if args.remove_nested_orbitals and current_nested and is_candidate:
            removed_nested += remove_nested_orbital_dirs(scratch)
        if args.remove_existing_copy_lines and is_candidate:
            new_text, nremoved = remove_existing_copy_lines(script, text, scratch)
            if nremoved:
                script.write_text(new_text)
                removed_copy_lines += nremoved
                scripts_with_copy_lines_removed += 1

    existing_scratch = [p for p in scratch_paths if p.is_dir()]
    qarchives = []
    for scratch in existing_scratch:
        qarchives.extend(scratch.rglob("qarchive.h5"))

    print(f"Target scripts: {len(scripts)}")
    print(f"Existing orbital folders: {len(existing_scratch)} / {len(scratch_paths)}")
    if scratch_paths:
        representative = next((p for p in scratch_paths if p.is_dir()), scratch_paths[0])
        print(f"Representative orbital folder: {representative}")
    print(f"Successful outputs skipped: {len(successful_outputs)}")
    if successful_outputs:
        print(f"Representative successful output: {successful_outputs[0]['output']}")
    if active_error:
        print(f"Active queue check: unable to query squeue: {active_error}")
    else:
        print(f"Active queued/running jobs skipped: {len(active_queue)}")
        if active_queue:
            job_id, state = active_queue[0]["active_info"][0]
            print(f"Representative active job: {active_queue[0]['job_name']} job_id={job_id} state={state}")
    candidates = [r for r in records if not r["succeeded"] and not r["active_info"] and active_error is None]
    print(f"Resubmission candidates: {len(candidates)}")
    print(f"Nested orbital folders: {len(nested_dirs)}")
    if nested_dirs:
        print(f"Representative nested orbital folder: {nested_dirs[0]}")
    if args.remove_nested_orbitals:
        print(f"Removed nested orbital folders: {removed_nested}")
    print(f"qarchive.h5 files currently present: {len(qarchives)}")
    if args.clean_qarchive:
        print(f"Removed qarchive.h5 files: {removed}")
    if args.remove_existing_copy_lines:
        print(f"Removed orbital copy lines: {removed_copy_lines} from {scripts_with_copy_lines_removed} scripts")

    print("\nPartition/account/qos/mem distribution:")
    for (part, account, qos, mem), count in partitions.most_common():
        print(f"  {count:5d}  partition={part} account={account} qos={qos} mem={mem}")

    print("\nPartition memory check:")
    by_partition = defaultdict(list)
    for (part, account, qos, mem), count in partitions.items():
        try:
            mem_int = int(mem)
        except ValueError:
            print(f"  partition={part}: cannot parse requested mem={mem}")
            continue
        by_partition[part].extend([mem_int] * count)
    for part, mems in sorted(by_partition.items()):
        max_request = max(mems)
        max_node_mem, error = partition_memory_mb(part)
        if error:
            print(f"  partition={part}: max requested mem={max_request} MB; unable to query node memory: {error}")
            continue
        allowed = max_node_mem > max_request
        status = "OK" if allowed else "NOT OK"
        print(f"  partition={part}: max requested mem={max_request} MB; max node mem={max_node_mem} MB; {status}")

    if input_paths:
        rep_in = next((p for p in input_paths if p.exists()), input_paths[0])
        print(f"\nRepresentative input file: {rep_in}")
        print("-" * 72)
        print(preview_file(rep_in, args.show_in_lines))
        print("-" * 72)

    if missing_scripts:
        print("\nMissing scripts:")
        for path in missing_scripts[:20]:
            print(f"  {path}")
    if missing_qchem:
        print("\nScripts without parseable qchem command:")
        for path in missing_qchem[:20]:
            print(f"  {path}")
    if missing_inputs:
        print("\nMissing input files:")
        for path in missing_inputs[:20]:
            print(f"  {path}")

    blockers = missing_scripts or missing_qchem or missing_inputs
    if args.submit:
        if active_error:
            print("\nRefusing to submit because active queue status could not be checked.", file=sys.stderr)
            return 4
        if blockers:
            print("\nRefusing to submit because blockers were found.", file=sys.stderr)
            return 3
        print("\nSubmitting jobs:")
        for record in candidates:
            script = record["script"]
            removed_now = clean_qarchive(record["scratch"])
            if removed_now:
                removed += removed_now
                print(f"  removed {removed_now} qarchive.h5 file(s) under {record['scratch']}")
            result = subprocess.run(["sbatch", str(script)], universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            line = result.stdout.strip() or result.stderr.strip()
            print(f"  {script}: {line}")
            if result.returncode != 0:
                return result.returncode
        print(f"Removed qarchive.h5 files before/during submission: {removed}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
