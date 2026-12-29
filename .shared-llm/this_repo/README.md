# Regenerate the openci-cf guides

Edit the shared root page in `layers/llm/this_repo/common/general.md` or the skill in
`layers/skills/this_repo/openci-cf-pipeline/`. The generated files and the relative
Codex link are tracked. Reading them needs no kit or global setup.

Use Bash with Python 3.10+ and PyYAML. Set `KIT` to your llm-config-setup checkout
and run this from the openci-cf repository root. Skip the header's `just update`.

```bash
(
  set -eu
  export PYTHONDONTWRITEBYTECODE=1
  for recipe in agents-md/root claude-md/root skills/openci-cf-pipeline; do
    "$KIT/tools/harness.py" compose --shared-llm "$PWD/.shared-llm" \
      --target "$PWD" "$PWD/.shared-llm/this_repo/compose/$recipe.yaml"
  done
  cmp AGENTS.md CLAUDE.md
  test .agents/skills/openci-cf-pipeline/SKILL.md -ef .claude/skills/openci-cf-pipeline/SKILL.md
)
```
