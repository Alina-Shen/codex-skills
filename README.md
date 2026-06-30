# Codex Skills

Custom Codex skills developed on the Berkeley cluster.

## Skills

- `goodmorning`: read persistent daily logs and resume work.
- `goodnight`: update persistent daily logs.
- `partition`: inspect and update Slurm partition/account/QOS settings.
- `proj_notes`: update persistent project notes.
- `resubmit`: inspect and resubmit Q-Chem/Slurm benchmark jobs.
- `skill-learned`: sync custom Codex skills into this GitHub repo, update README descriptions, commit, and push changes.

System-provided skills from `.codex/skills/.system` are intentionally excluded.

## Install

Copy or symlink the skill directories into a Codex skills directory, for example:

```bash
cp -a skills/* ~/.codex/skills/
```

The Slurm/Q-Chem helper skills are tailored to paths and policies on this machine and may need edits before use elsewhere.
