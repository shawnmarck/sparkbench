# Archived recipes

Retired inference profiles. Kept for reference and reproducibility — **not**
loadable by `spark inference`.

`scripts/spark-inference.py` globs `recipes/*.yaml` and `recipes/drafts/*.yaml`
only, so nothing in this directory is discovered, listed, or startable. The
public site does not read this directory either.

## What belongs here

A recipe is archived when it is no longer a good recipe: `lifecycle: failed`,
deprecated in favour of a better config, or its weights left the shelf. Move the
file here instead of deleting it so the exact launch command and bench notes
survive.

```bash
git mv recipes/<id>.yaml recipes/archive/<id>.yaml
```

Deleting instead of archiving is fine for a recipe that was scaffolded by
mistake and never ran; anything that has a `perfbench-metrics` entry or a
`model-verification` note should be archived.

## Current contents

- `qwen36-nvfp4.yaml` — the original Qwen3.6 35B NVFP4 eugr profile. Marked
  `lifecycle: failed` (`PBM loop2 failed: failed_up`) and superseded by
  `qwen36-35b-a3b-mtp-eugr` / `opencode-qwen36-250k`. Listed in
  `data/golden-recipes.yaml` under `deprecated_profiles`.
- The 33 profiles retired in commit `016e2ec` ("Keep the recipes that are on the
  box") — models that left the shelf, plus the summer finetunes and the previous
  generation that were already off the October ladder. Their live replacements
  are in `recipes/`.
