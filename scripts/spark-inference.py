#!/opt/spark/venv/bin/python3
"""Phase 5 inference control plane — recipe-driven profile switch."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

import yaml

ROOT = Path("/opt/spark")

import importlib.util

_CTX_SPEC = importlib.util.spec_from_file_location(
    "spark_inference_context", ROOT / "scripts" / "spark-inference-context.py"
)
ctxmod = importlib.util.module_from_spec(_CTX_SPEC)
assert _CTX_SPEC.loader is not None
_CTX_SPEC.loader.exec_module(ctxmod)

_BENCH_V2_SPEC = importlib.util.spec_from_file_location(
    "spark_inference_bench_v2", ROOT / "scripts" / "spark-inference-bench-v2.py"
)
benchv2 = importlib.util.module_from_spec(_BENCH_V2_SPEC)
assert _BENCH_V2_SPEC.loader is not None
_BENCH_V2_SPEC.loader.exec_module(benchv2)

_ROI_SPEC = importlib.util.spec_from_file_location(
    "spark_roi", ROOT / "scripts" / "spark-roi.py"
)
roimod = importlib.util.module_from_spec(_ROI_SPEC)
assert _ROI_SPEC is not None and _ROI_SPEC.loader is not None
_ROI_SPEC.loader.exec_module(roimod)

RECIPES_DIR = ROOT / "recipes"
RECIPES_DRAFTS_DIR = RECIPES_DIR / "drafts"
MODELS_ROOT = Path("/models")
SERVICES_DIR = ROOT / "services"
PROFILES_INDEX = ROOT / "data" / "inference-profiles.yaml"
STATE_FILE = ROOT / "run" / "inference-active.json"
LOAD_TIMES_FILE = ROOT / "run" / "inference-load-times.json"
SWITCH_PID_FILE = ROOT / "run" / "inference-switch.pid"
SWITCH_META_FILE = ROOT / "run" / "inference-switch.meta.json"
SWITCH_LOG_FILE = ROOT / "logs" / "inference-switch-latest.log"
SWITCH_LOG_PROFILE_RE = re.compile(r"^==>\s+switch\s+to\s+(\S+)")
EUGR_LOG_CONTAINERS = ("vllm_node", "spark-vllm-qwen36")
SWITCH_LOG_CAPTURE_ENV = "SPARK_INFERENCE_SWITCH_LOG"
BENCH_PID_FILE = ROOT / "run" / "inference-bench.pid"
BENCH_RESULT_FILE = ROOT / "run" / "inference-bench-result.json"
LOG_DIR = ROOT / "logs"
BENCHMARKS_FILE = ROOT / "data" / "inference-benchmarks.yaml"
BENCHMARK_HISTORY_LEGACY = ROOT / "data" / "inference-benchmark-history.yaml"
BENCHMARK_HISTORY_FILE = ROOT / "run" / "inference-benchmark-history.yaml"
BENCHMARK_HISTORY_OWNER = (
    os.environ.get("SPARK_USER")
    or os.environ.get("SUDO_USER")
    or __import__("getpass").getuser()
)
BENCH_HISTORY_RUN_RE = re.compile(
    r"^/api/inference/benchmarks/([^/]+)/runs/([^/]+)$"
)
BENCH_HISTORY_LIST_RE = re.compile(
    r"^/api/inference/benchmarks/([^/]+)/history$"
)
_history_migrated = False
VERIFY_FILE = ROOT / "data" / "model-verification.yaml"
GOLDEN_FILE = ROOT / "data" / "golden-recipes.yaml"
CATALOG_FILE = ROOT / "data" / "model-catalog.yaml"
INVENTORY_FILE = ROOT / "portal" / "models.json"
SPARK_EUGR = ROOT / "scripts" / "spark-eugr"
SPARK_EUGR_CHECK = ROOT / "scripts" / "spark-eugr-check.py"
SPARK_LLAMA = ROOT / "scripts" / "spark-llama"
SPARK_DS4 = ROOT / "scripts" / "spark-ds4"
SPARK_SPARKINFER = ROOT / "scripts" / "spark-sparkinfer"
SPARK_SGLANG = ROOT / "scripts" / "spark-sglang"
SPARK_FLASHNEXT = ROOT / "scripts" / "spark-flash-next"
SPARK_TENSORFOLD = ROOT / "scripts" / "spark-tensorfold"
DS4_PIN_FILE = ROOT / "data" / "ds4-dwarfstar.yaml"
DFLASH2_MOD_DIR = ROOT / "mods" / "eugr-dflash2"
VERIFY_SCRIPT = ROOT / "scripts" / "spark-model-verify"
INVENTORY_BUILD = ROOT / "scripts" / "spark-inventory-build"
PROFILE_ID_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9._-]*$")
BENCH_METHODS = frozenset({"bench", "bench-agent", "bench-agent-v2"})
PBM_FILE = ROOT / "data" / "perfbench-metrics.yaml"
PUBLISHED_EVALS_FILE = ROOT / "data" / "published-evals.yaml"
USE_CASES_FILE = ROOT / "data" / "use-cases.yaml"
PBM_DISPLAY_FILL = "4k"
LIFECYCLE_DRAFT = "draft"
LIFECYCLE_TESTING = "testing"
LIFECYCLE_PRODUCTION = "production"  # legacy; prefer works
LIFECYCLE_WORKS = "works"
LIFECYCLE_FAILED = "failed"
LIFECYCLE_VALID = frozenset(
    {
        LIFECYCLE_DRAFT,
        LIFECYCLE_TESTING,
        LIFECYCLE_PRODUCTION,
        LIFECYCLE_WORKS,
        LIFECYCLE_FAILED,
    }
)
LIFECYCLE_LIVE = frozenset({LIFECYCLE_PRODUCTION, LIFECYCLE_WORKS})


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open() as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise SystemExit(f"invalid yaml root in {path}")
    return data


def enabled_profiles() -> list[str]:
    data = load_yaml(PROFILES_INDEX)
    profiles = data.get("profiles") or []
    return [p for p in profiles if isinstance(p, str) and p]


def save_profiles_index(profiles: list[str]) -> None:
    PROFILES_INDEX.parent.mkdir(parents=True, exist_ok=True)
    PROFILES_INDEX.write_text(
        yaml.safe_dump({"profiles": profiles}, sort_keys=False, default_flow_style=False)
    )


def trigger_inventory_rebuild() -> None:
    if not INVENTORY_BUILD.is_file():
        return
    subprocess.Popen(
        [str(INVENTORY_BUILD)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def sync_spark_status_for_works(recipe: dict[str, Any], note: str | None = None) -> None:
    """Mark inventory model as works after a successful bench / recipe promotion."""
    inv_path = recipe.get("inventory_path") or recipe.get("catalog_id")
    if not inv_path or not VERIFY_SCRIPT.is_file():
        return
    engine = str(recipe.get("engine") or "").strip()
    if engine == "eugr-dflash":
        engine = "eugr"
    args = [sys.executable, str(VERIFY_SCRIPT), "set", str(inv_path), "works"]
    if engine:
        args.append(engine)
    if note:
        args.append(note)
    subprocess.run(args, capture_output=True, check=False)


def sync_spark_status_for_testing(recipe: dict[str, Any]) -> None:
    """Align model Spark row with recipe testing (skip if already wip/works/failed)."""
    inv_path = recipe.get("inventory_path") or recipe.get("catalog_id")
    if not inv_path or not VERIFY_SCRIPT.is_file():
        return
    try:
        proc = subprocess.run(
            [sys.executable, str(VERIFY_SCRIPT), "get", str(inv_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        current = json.loads(proc.stdout).get("spark_status", "unverified")
    except (subprocess.CalledProcessError, json.JSONDecodeError, OSError):
        current = "unverified"
    if current in ("wip", "works", "failed"):
        return
    engine = str(recipe.get("engine") or "").strip()
    args = [sys.executable, str(VERIFY_SCRIPT), "set", str(inv_path), "wip"]
    if engine:
        args.append(engine)
    subprocess.run(args, capture_output=True, check=False)


def production_recipe_path(profile_id: str) -> Path:
    return RECIPES_DIR / f"{profile_id}.yaml"


def draft_recipe_path(profile_id: str) -> Path:
    return RECIPES_DRAFTS_DIR / f"{profile_id}.yaml"


def resolve_recipe_path(profile_id: str) -> Path | None:
    prod = production_recipe_path(profile_id)
    if prod.is_file():
        return prod
    draft = draft_recipe_path(profile_id)
    if draft.is_file():
        return draft
    return None


def infer_lifecycle(recipe: dict[str, Any], path: Path) -> str:
    lifecycle = recipe.get("lifecycle")
    if lifecycle in LIFECYCLE_VALID:
        return lifecycle
    if path.parent == RECIPES_DRAFTS_DIR:
        return LIFECYCLE_DRAFT
    return LIFECYCLE_WORKS


def load_recipe(profile_id: str) -> dict[str, Any]:
    path = resolve_recipe_path(profile_id)
    if path is None:
        raise SystemExit(f"unknown profile: {profile_id}")
    recipe = load_yaml(path)
    if recipe.get("id") and recipe["id"] != profile_id:
        print(f"warning: recipe id {recipe['id']!r} != filename {profile_id!r}", file=sys.stderr)
    recipe.setdefault("id", profile_id)
    recipe["lifecycle"] = infer_lifecycle(recipe, path)
    recipe["_path"] = str(path)
    return recipe


def recipe_path(profile_id: str) -> Path:
    path = resolve_recipe_path(profile_id)
    if path is None:
        raise SystemExit(f"unknown profile: {profile_id}")
    return path


def list_recipe_ids() -> list[str]:
    ids: set[str] = set()
    if RECIPES_DIR.is_dir():
        for path in RECIPES_DIR.glob("*.yaml"):
            if path.is_file():
                ids.add(path.stem)
    if RECIPES_DRAFTS_DIR.is_dir():
        for path in RECIPES_DRAFTS_DIR.glob("*.yaml"):
            if path.is_file():
                ids.add(path.stem)
    return sorted(ids)


def switchable_profile_ids() -> list[str]:
    out: list[str] = []
    production = set(enabled_profiles())
    for profile_id in list_recipe_ids():
        try:
            recipe = load_recipe(profile_id)
        except SystemExit:
            continue
        lifecycle = recipe.get("lifecycle")
        if lifecycle in LIFECYCLE_LIVE and profile_id in production:
            out.append(profile_id)
        elif lifecycle == LIFECYCLE_TESTING:
            out.append(profile_id)
    return out


def save_recipe_file(path: Path, recipe: dict[str, Any]) -> None:
    payload = {k: v for k, v in recipe.items() if not str(k).startswith("_")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(payload, sort_keys=False, default_flow_style=False))


def discover_gguf(model_root: Path) -> Path | None:
    run_dir = ROOT / "run"
    if str(run_dir) not in sys.path:
        sys.path.insert(0, str(run_dir))
    from gguf_pick import pick_main_gguf_for_inventory

    return pick_main_gguf_for_inventory(model_root)


def discover_nvfp4_dir(model_root: Path) -> Path | None:
    nvfp4 = model_root / "nvfp4"
    if nvfp4.is_dir() and any(nvfp4.iterdir()):
        return nvfp4
    return None


def discover_hf_dir(model_root: Path) -> Path | None:
    hf = model_root / "hf"
    if not hf.is_dir() or not any(hf.iterdir()):
        return None
    if (hf / "config.json").is_file() or any(hf.glob("*.safetensors")):
        return hf
    return None


VLLM_WEIGHT_SUBDIRS = ("nvfp4", "fp8", "hf", "prismaquant")


def discover_vllm_weights_dir(model_root: Path) -> tuple[Path, str] | None:
    for name in VLLM_WEIGHT_SUBDIRS:
        sub = model_root / name
        if sub.is_dir() and (sub / "config.json").is_file():
            return sub, name
    for sub in sorted(model_root.iterdir()):
        if sub.is_dir() and (sub / "config.json").is_file():
            return sub, sub.name
    return None


def is_language_model_only(model_dir: Path) -> bool:
    cfg_path = model_dir / "config.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    return cfg.get("language_model_only") is True


def eugr_qwen_agent_lines(model_dir: Path) -> str:
    if not is_qwen36_family(model_dir):
        return ""
    return (
        "    --enable-auto-tool-choice \\\n"
        "    --tool-call-parser qwen3_xml \\\n"
    )


def eugr_qwen_serve_lines(model_dir: Path) -> str:
    """Tool + reasoning parsers for Qwen3.x eugr speculative serves."""
    if not is_qwen36_family(model_dir):
        return ""
    return (
        "    --enable-auto-tool-choice \\\n"
        "    --tool-call-parser qwen3_xml \\\n"
        "    --reasoning-parser qwen3 \\\n"
    )


def eugr_attn_line(model_dir: Path) -> str:
    # Qwen3.5/3.8 hybrid GDN wants FlashInfer even when a vision tower is present.
    if is_qwen36_family(model_dir) or not is_multimodal_model(model_dir):
        return "    --attention-backend flashinfer \\\n"
    return ""

def eugr_language_model_only_line(model_dir: Path) -> str:
    if is_language_model_only(model_dir):
        return "    --language-model-only \\\n"
    return ""


def is_multimodal_model(model_dir: Path) -> bool:
    cfg_path = model_dir / "config.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    archs = cfg.get("architectures") or []
    if any("ConditionalGeneration" in str(a) for a in archs):
        return True
    if cfg.get("vision_config") or cfg.get("audio_config"):
        return True
    return False


def is_qwen36_family(model_dir: Path) -> bool:
    cfg_path = model_dir / "config.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    archs = [str(a).lower() for a in (cfg.get("architectures") or [])]
    model_type = str(cfg.get("model_type", "")).lower()
    return any("qwen3" in a for a in archs) or "qwen3" in model_type


def eugr_nvfp4_env_yaml() -> str:
    return """
env:
  VLLM_MARLIN_USE_ATOMIC_ADD: "1"
"""


def eugr_load_format(model_dir: Path, weight_format: str) -> str:
    if weight_format == "nvfp4":
        return "fastsafetensors"
    return "auto" if is_multimodal_model(model_dir) else "fastsafetensors"


def is_moe_model(model_dir: Path) -> bool:
    cfg_path = model_dir / "config.json"
    if not cfg_path.is_file():
        return False
    try:
        cfg = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    model_type = str(cfg.get("model_type", "")).lower()
    if "moe" in model_type:
        return True
    archs = cfg.get("architectures") or []
    return any("Moe" in str(a) for a in archs)


VLLM_DFLASH_WEIGHT_ORDER = ("fp8", "hf", "prismaquant", "nvfp4")


def discover_dflash_target_weights(slug: str) -> tuple[str, Path, str] | None:
    """Best eugr target for a DFlash sidecar: inventory_path, model_dir, weight_format."""
    candidates: list[tuple[tuple[int, int], str, Path, str]] = []
    for lab_dir in sorted(MODELS_ROOT.iterdir()):
        if not lab_dir.is_dir() or lab_dir.name in ("z-lab", ".cache"):
            continue
        inv = f"{lab_dir.name}/{slug}"
        root = MODELS_ROOT / inv
        for fmt_idx, sub in enumerate(VLLM_DFLASH_WEIGHT_ORDER):
            model_dir = root / sub
            if not model_dir.is_dir() or not (model_dir / "config.json").is_file():
                continue
            lab_pref = 0 if lab_dir.name == "qwen" else 1
            candidates.append(((lab_pref, fmt_idx), inv, model_dir, sub))
            break
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    _key, inv, model_dir, weight_format = candidates[0]
    return inv, model_dir, weight_format


def assess_dflash_pair(model_dir: Path, weight_format: str) -> tuple[bool, str | None]:
    if is_moe_model(model_dir):
        return False, (
            "DFlash + Qwen3.6 MoE hits KV cache page-size mismatch in current vLLM "
            "(hybrid GDN/attention + drafter); needs vLLM PR #40898 or SGLang. "
            "Use dense 27B DFlash or MoE baseline without DFlash."
        )
    return True, None


def infer_max_model_len(model_dir: Path, weight_format: str) -> int:
    default = 65536 if weight_format == "nvfp4" else 16384
    cfg_path = model_dir / "config.json"
    if not cfg_path.is_file():
        return default
    try:
        cfg = json.loads(cfg_path.read_text())
    except (json.JSONDecodeError, OSError):
        return default
    for key in ("max_position_embeddings", "max_seq_len", "seq_length"):
        val = cfg.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    text_cfg = cfg.get("text_config")
    if isinstance(text_cfg, dict):
        val = text_cfg.get("max_position_embeddings")
        if isinstance(val, (int, float)) and val > 0:
            return int(val)
    rope = cfg.get("rope_scaling") or {}
    factor = rope.get("factor")
    base = cfg.get("max_position_embeddings")
    if isinstance(factor, (int, float)) and isinstance(base, (int, float)):
        return int(base * factor)
    return default




def load_ds4_pin() -> dict[str, Any]:
    if not DS4_PIN_FILE.is_file():
        return {}
    data = load_yaml(DS4_PIN_FILE)
    return data if isinstance(data, dict) else {}


def discover_ds4_gguf(model_root: Path, pin: dict[str, Any] | None = None) -> Path | None:
    pin = pin or load_ds4_pin()
    model = pin.get("model") or {}
    gguf_name = model.get("gguf_file")
    if gguf_name:
        for sub in ("gguf", ""):
            candidate = model_root / sub / gguf_name if sub else model_root / gguf_name
            if candidate.is_file() and candidate.stat().st_size >= 500 * 1024**2:
                return candidate
    gguf_dir = model_root / "gguf"
    if not gguf_dir.is_dir():
        return None
    best: Path | None = None
    best_size = 0
    for p in gguf_dir.glob("*.gguf"):
        try:
            size = p.stat().st_size
        except OSError:
            continue
        if size > best_size:
            best, best_size = p, size
    return best if best_size >= 500 * 1024**2 else None


def scaffold_ds4_recipe(
    inventory_path: str,
    *,
    name: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    inventory_path = inventory_path.strip().strip("/")
    if "/" not in inventory_path:
        raise RuntimeError("inventory_path must be lab/slug")
    pin = load_ds4_pin()
    pinned_inv = (pin.get("model") or {}).get("inventory_path")
    if pinned_inv and pinned_inv != inventory_path:
        raise RuntimeError(
            f"ds4 scaffold pinned to {pinned_inv!r}, not {inventory_path!r}"
        )
    model_root = MODELS_ROOT / inventory_path
    if not model_root.is_dir():
        raise RuntimeError(f"model not on disk: /models/{inventory_path}")
    gguf = discover_ds4_gguf(model_root, pin)
    if gguf is None:
        raise RuntimeError(f"no ds4 GGUF under /models/{inventory_path}/gguf")

    engine = "ds4"
    profile_id = make_profile_id(inventory_path, engine)
    slug = inventory_path.split("/", 1)[1]
    model_meta = pin.get("model") or {}
    served_name = model_meta.get("served_name") or re.sub(
        r"[^a-z0-9._-]+", "-", slug.lower()
    ).strip("-")[:48]
    runtime = pin.get("runtime") or {}
    default_ctx = int(runtime.get("default_ctx") or 32768)
    max_safe_ctx = int(runtime.get("max_safe_ctx") or 131072)
    display = name or f"{slug} (ds4 / DwarfStar)"

    ds4_args: list[str] = ["-c", str(default_ctx)]
    dspark_name = model_meta.get("dspark_file")
    if dspark_name:
        dspark_path = gguf.parent / str(dspark_name)
        if not dspark_path.is_file():
            # allow pin dest sibling
            dest = model_meta.get("dest")
            if dest:
                alt = Path(str(dest)) / str(dspark_name)
                if alt.is_file():
                    dspark_path = alt
        if dspark_path.is_file():
            ds4_args.extend(["--dspark", str(dspark_path)])

    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": display,
        "inventory_path": inventory_path,
        "engine": engine,
        "tier": tier or "heavy",
        "lifecycle": LIFECYCLE_DRAFT,
        "served_name": served_name,
        "port": int(runtime.get("port") or 8000),
        "tags": ["lab", "ds4", "dwarfstar"]
        + (["dspark"] if "--dspark" in ds4_args else []),
        "model": str(gguf),
        "ds4_args": ds4_args,
        "notes": (
            f"DwarfStar scaffold {datetime.now(timezone.utc).date().isoformat()} from "
            f"/models/{inventory_path}. Entrpi pin {pin.get('source', {}).get('ref') or 'ds4'}. "
            f"OOM-safe default ctx={default_ctx} (cap {max_safe_ctx}). "
            "Mark testing, switch, bench, then promote. "
            "Open WebUI: :8002/v1 or model deepseek-chat."
        ),
        "context": {
            "default": default_ctx,
            "native": 1048576,
            "kv_default": "auto",
            "presets": {
                "ship": {
                    "label": "Ship safe (OOM-safe)",
                    "ctx": default_ctx,
                    "kv": "auto",
                },
                "medium": {
                    "label": f"Medium {max_safe_ctx // 1024}k",
                    "ctx": max_safe_ctx,
                    "kv": "auto",
                },
            },
        },
    }
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def make_profile_id(inventory_path: str, engine: str) -> str:
    lab, slug = inventory_path.split("/", 1)
    suffix = {"llamacpp": "llama", "eugr": "eugr", "ds4": "ds4"}.get(engine, engine)
    raw = f"{lab}-{slug.replace('.', '-')}-{suffix}".lower()
    raw = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
    base = raw[:56].strip("-") or "profile"
    candidate = base
    n = 2
    while resolve_recipe_path(candidate):
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def write_eugr_service(profile_id: str, inventory_path: str, served_name: str) -> Path:
    found = discover_vllm_weights_dir(MODELS_ROOT / inventory_path)
    if found is None:
        raise RuntimeError(
            f"no vLLM weights (nvfp4/ or hf/) under /models/{inventory_path}"
        )
    model_dir, weight_format = found
    moe_line = "    --moe-backend marlin \\\n" if weight_format == "nvfp4" else ""
    attn_line = ""
    if not is_multimodal_model(model_dir):
        attn_line = "    --attention-backend flashinfer \\\n"
    load_fmt = eugr_load_format(model_dir, weight_format)
    lmo_line = eugr_language_model_only_line(model_dir)
    agent_line = eugr_qwen_agent_lines(model_dir)
    env_block = eugr_nvfp4_env_yaml() if weight_format == "nvfp4" else ""
    max_len = infer_max_model_len(model_dir, weight_format)
    path = SERVICES_DIR / f"eugr-{profile_id}.yaml"
    content = f"""# Generated by spark-inference recipe scaffold ({profile_id})
recipe_version: "1"
name: {profile_id}
description: eugr vLLM serve for {inventory_path}

model: {served_name}
container: vllm-node
{env_block}
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: 0.85
  max_model_len: {max_len}
  max_num_seqs: 4
  max_num_batched_tokens: 8192

command: |
  vllm serve {model_dir} \\
    --host {{host}} \\
    --port {{port}} \\
    --served-model-name {served_name} \\
    --tensor-parallel-size {{tensor_parallel}} \\
    --trust-remote-code \\
{agent_line}    --kv-cache-dtype auto \\
{attn_line}{lmo_line}{moe_line}    --gpu-memory-utilization {{gpu_memory_utilization}} \\
    --max-model-len {{max_model_len}} \\
    --max-num-seqs {{max_num_seqs}} \\
    --max-num-batched-tokens {{max_num_batched_tokens}} \\
    --enable-chunked-prefill \\
    --enable-prefix-caching \\
    --load-format {load_fmt}
"""
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def discover_dflash_sidecar(slug: str) -> Path | None:
    path = MODELS_ROOT / "z-lab" / slug / "dflash"
    if not path.is_dir():
        return None
    if (path / "config.json").is_file() or any(path.glob("*.safetensors")):
        return path
    return None


def find_dflash_target_inventory(slug: str) -> str | None:
    found = discover_dflash_target_weights(slug)
    if found is None:
        return None
    inv, _model_dir, _weight_format = found
    return inv


def find_existing_dflash_profile(target_inventory: str) -> str | None:
    for base in (RECIPES_DRAFTS_DIR, RECIPES_DIR):
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.yaml")):
            try:
                data = load_yaml(path)
            except SystemExit:
                continue
            spec = data.get("speculative") or {}
            if (
                data.get("inventory_path") == target_inventory
                and spec.get("method") == "dflash"
                and data.get("id")
            ):
                return str(data["id"])
    return None


def make_dflash_profile_id(inventory_path: str) -> str:
    existing = find_existing_dflash_profile(inventory_path)
    if existing:
        return existing
    lab, slug = inventory_path.split("/", 1)
    raw = f"{lab}-{slug.replace('.', '-')}-dflash-eugr".lower()
    raw = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
    base = raw[:56].strip("-") or "dflash-profile"
    candidate = base
    n = 2
    while resolve_recipe_path(candidate):
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def write_eugr_dflash_service(
    profile_id: str,
    target_inventory: str,
    served_name: str,
    dflash_path: Path,
) -> Path:
    found = discover_vllm_weights_dir(MODELS_ROOT / target_inventory)
    if found is None:
        raise RuntimeError(
            f"no vLLM weights under /models/{target_inventory}"
        )
    model_dir, weight_format = found
    max_len = infer_max_model_len(model_dir, weight_format)
    load_fmt = eugr_load_format(model_dir, weight_format)
    moe_line = "    --moe-backend marlin \\\n" if weight_format == "nvfp4" else ""
    qwen36 = is_qwen36_family(model_dir)
    parser_lines = ""
    if qwen36:
        parser_lines = (
            "    --enable-auto-tool-choice \\\n"
            "    --tool-call-parser qwen3_xml \\\n"
            "    --reasoning-parser qwen3 \\\n"
            "    --chat-template fixed_chat_template.jinja \\\n"
        )
    env_block = eugr_nvfp4_env_yaml() if weight_format == "nvfp4" else ""
    gpu_mem = 0.80 if weight_format == "nvfp4" else 0.85
    batched_tokens = 16384 if weight_format == "nvfp4" else 32768
    spec_json = (
        f'{{{{"method": "dflash", "model": "{dflash_path}", '
        f'"num_speculative_tokens": 15}}}}'
    )
    path = SERVICES_DIR / f"eugr-{profile_id}.yaml"
    content = f"""# Generated by spark-inference DFlash sidecar scaffold ({profile_id})
recipe_version: "1"
name: {profile_id}
description: eugr vLLM DFlash speculative serve for {target_inventory}

model: {served_name}
container: vllm-node
{env_block}
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: {gpu_mem}
  max_model_len: {max_len}
  max_num_seqs: 4
  max_num_batched_tokens: {batched_tokens}

command: |
  vllm serve {model_dir} \\
    --host {{host}} \\
    --port {{port}} \\
    --served-model-name {served_name} \\
    --tensor-parallel-size {{tensor_parallel}} \\
    --trust-remote-code \\
    --kv-cache-dtype auto \\
    --attention-backend flash_attn \\
{moe_line}{parser_lines}    --gpu-memory-utilization {{gpu_memory_utilization}} \\
    --max-model-len {{max_model_len}} \\
    --max-num-seqs {{max_num_seqs}} \\
    --max-num-batched-tokens {{max_num_batched_tokens}} \\
    --enable-chunked-prefill \\
    --load-format {load_fmt} \\
    --speculative-config '{spec_json}'
"""
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def scaffold_dflash_recipe(target_inventory_path: str) -> dict[str, Any]:
    target_inventory_path = target_inventory_path.strip().strip("/")
    if "/" not in target_inventory_path:
        raise RuntimeError("inventory_path must be lab/slug")

    slug = target_inventory_path.split("/", 1)[1]
    if target_inventory_path.startswith("z-lab/"):
        resolved = find_dflash_target_inventory(slug)
        if resolved is None:
            raise RuntimeError(
                f"no vLLM target weights for DFlash sidecar z-lab/{slug}"
            )
        target_inventory_path = resolved

    target_weights = discover_dflash_target_weights(slug)
    if target_weights is None:
        raise RuntimeError(
            f"no vLLM target weights at /models/{target_inventory_path}"
        )
    target_inventory_path, model_dir, weight_format = target_weights

    dflash_path = discover_dflash_sidecar(slug)
    if dflash_path is None:
        raise RuntimeError(
            f"no DFlash sidecar at /models/z-lab/{slug}/dflash"
        )

    supported, block_reason = assess_dflash_pair(model_dir, weight_format)
    profile_id = make_dflash_profile_id(target_inventory_path)
    base_served = re.sub(r"[^a-z0-9._-]+", "-", slug.lower()).strip("-")[:40]
    served_name = f"{base_served}-dflash"
    sidecar_inv = f"z-lab/{slug}"
    eugr_path = write_eugr_dflash_service(
        profile_id, target_inventory_path, served_name, dflash_path
    )

    existing_path = resolve_recipe_path(profile_id)
    lifecycle = LIFECYCLE_DRAFT
    if existing_path and existing_path.is_file():
        try:
            prev = load_yaml(existing_path)
            lifecycle = prev.get("lifecycle") or lifecycle
        except SystemExit:
            pass

    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": f"{slug} DFlash (eugr)",
        "inventory_path": target_inventory_path,
        "engine": "eugr",
        "tier": "heavy",
        "lifecycle": lifecycle,
        "served_name": served_name,
        "port": 8000,
        "tags": ["lab", "eugr", "dflash", "sidecar"],
        "speculative": {
            "method": "dflash",
            "sidecar_inventory": sidecar_inv,
            "sidecar_path": str(dflash_path),
            "num_speculative_tokens": 15,
            "target_weight_format": weight_format,
            **({"blocked": True, "blocked_reason": block_reason} if not supported else {}),
        },
        "eugr_recipe": str(eugr_path),
        "notes": (
            f"DFlash sidecar scaffold {datetime.now(timezone.utc).date().isoformat()}: "
            f"target /models/{target_inventory_path}, drafter {dflash_path}. "
            "No prefix caching. Bench vs baseline before promote."
        ),
    }
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def _dspark_dir_ok(path: Path) -> bool:
    if not path.is_dir() or not (path / "config.json").is_file():
        return False
    return any(path.glob("*.safetensors"))


def _dspark_arch_rank(path: Path) -> int:
    """Prefer the vLLM-safe Qwen3DSparkModel rename over DSparkDraftModel."""
    try:
        cfg = json.loads((path / "config.json").read_text())
    except (json.JSONDecodeError, OSError):
        return 99
    archs = [str(a) for a in (cfg.get("architectures") or [])]
    if "Qwen3DSparkModel" in archs:
        return 0
    if "DSparkDraftModel" in archs:
        return 1
    return 50


def discover_dspark_sidecar(slug: str) -> Path | None:
    """Find a Qwen DSpark drafter for target slug (e.g. qwen3.8-27b)."""
    slug_l = slug.lower()
    slug_compact = slug_l.replace(".", "")
    candidates: list[Path] = []

    def _consider(path: Path) -> None:
        if _dspark_dir_ok(path):
            candidates.append(path)

    for lab in ("doopeworld", "radixark"):
        for name in (f"{slug}-dspark-vllm", f"{slug}-dspark"):
            root = MODELS_ROOT / lab / name
            for sub in ("hf", "dflash", ""):
                _consider(root / sub if sub else root)

    if MODELS_ROOT.is_dir():
        for lab_dir in MODELS_ROOT.iterdir():
            if not lab_dir.is_dir():
                continue
            for model_dir in lab_dir.iterdir():
                if not model_dir.is_dir():
                    continue
                name = model_dir.name.lower()
                if "dspark" not in name:
                    continue
                if slug_l not in name and slug_compact not in name.replace(".", ""):
                    continue
                for sub in ("hf", "dflash", ""):
                    _consider(model_dir / sub if sub else model_dir)

    uniq: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(path)
    if not uniq:
        return None
    uniq.sort(key=_dspark_arch_rank)
    return uniq[0]


def find_existing_dspark_profile(target_inventory: str) -> str | None:
    for base in (RECIPES_DRAFTS_DIR, RECIPES_DIR):
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.yaml")):
            try:
                data = load_yaml(path)
            except SystemExit:
                continue
            spec = data.get("speculative") or {}
            if (
                data.get("inventory_path") == target_inventory
                and spec.get("method") == "dspark"
                and data.get("id")
            ):
                return str(data["id"])
    return None


def make_dspark_profile_id(inventory_path: str) -> str:
    existing = find_existing_dspark_profile(inventory_path)
    if existing:
        return existing
    return make_variant_profile_id(inventory_path, "dspark-eugr")


def write_eugr_dspark_service(
    profile_id: str,
    target_inventory: str,
    served_name: str,
    dspark_path: Path,
) -> Path:
    found = discover_vllm_weights_dir(MODELS_ROOT / target_inventory)
    if found is None:
        raise RuntimeError(f"no vLLM weights under /models/{target_inventory}")
    model_dir, weight_format = found
    max_len = infer_max_model_len(model_dir, weight_format)
    load_fmt = eugr_load_format(model_dir, weight_format)
    moe_line = (
        "    --moe-backend marlin \\\n"
        if weight_format == "nvfp4" and is_moe_model(model_dir)
        else ""
    )
    parser_lines = eugr_qwen_serve_lines(model_dir)
    attn_line = eugr_attn_line(model_dir)
    lmo_line = eugr_language_model_only_line(model_dir)
    env_block = eugr_nvfp4_env_yaml() if weight_format == "nvfp4" else ""
    gpu_mem = 0.80 if weight_format == "nvfp4" else 0.85
    spec_json = (
        f'{{{{"method": "dspark", "model": "{dspark_path}", '
        f'"num_speculative_tokens": 7, "draft_sample_method": "probabilistic"}}}}'
    )
    path = SERVICES_DIR / f"eugr-{profile_id}.yaml"
    content = f"""# Generated by spark-inference DSpark sidecar scaffold ({profile_id})
recipe_version: "1"
name: {profile_id}
description: eugr vLLM DSpark speculative serve for {target_inventory}

model: {served_name}
container: vllm-node
{env_block}
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: {gpu_mem}
  max_model_len: {max_len}
  max_num_seqs: 4
  max_num_batched_tokens: 8192

command: |
  vllm serve {model_dir} \\
    --host {{host}} \\
    --port {{port}} \\
    --served-model-name {served_name} \\
    --tensor-parallel-size {{tensor_parallel}} \\
    --trust-remote-code \\
    --kv-cache-dtype fp8 \\
{attn_line}{lmo_line}{parser_lines}{moe_line}    --gpu-memory-utilization {{gpu_memory_utilization}} \\
    --max-model-len {{max_model_len}} \\
    --max-num-seqs {{max_num_seqs}} \\
    --max-num-batched-tokens {{max_num_batched_tokens}} \\
    --enable-chunked-prefill \\
    --enable-prefix-caching \\
    --load-format {load_fmt} \\
    --speculative-config '{spec_json}'
"""
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def scaffold_dspark_recipe(target_inventory_path: str) -> dict[str, Any]:
    target_inventory_path = target_inventory_path.strip().strip("/")
    if "/" not in target_inventory_path:
        raise RuntimeError("inventory_path must be lab/slug")

    slug = target_inventory_path.split("/", 1)[1]
    dspark_path = discover_dspark_sidecar(slug)
    if dspark_path is None:
        raise RuntimeError(
            f"no DSpark drafter on disk for slug {slug} "
            f"(expected doopeworld/{slug}-dspark-vllm or radixark/{slug}-dspark)"
        )

    found = discover_vllm_weights_dir(MODELS_ROOT / target_inventory_path)
    if found is None:
        raise RuntimeError(
            f"no vLLM target weights at /models/{target_inventory_path}"
        )
    model_dir, weight_format = found
    native_len = infer_max_model_len(model_dir, weight_format)
    profile_id = make_dspark_profile_id(target_inventory_path)
    base_served = re.sub(r"[^a-z0-9._-]+", "-", slug.lower()).strip("-")[:40]
    served_name = f"{base_served}-dspark"
    sidecar_inv = str(dspark_path.relative_to(MODELS_ROOT)).rsplit("/", 1)[0]
    eugr_path = write_eugr_dspark_service(
        profile_id, target_inventory_path, served_name, dspark_path
    )

    existing_path = resolve_recipe_path(profile_id)
    lifecycle = LIFECYCLE_DRAFT
    if existing_path and existing_path.is_file():
        try:
            prev = load_yaml(existing_path)
            lifecycle = prev.get("lifecycle") or lifecycle
        except SystemExit:
            pass

    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": f"{slug} DSpark (eugr)",
        "inventory_path": target_inventory_path,
        "engine": "eugr",
        "tier": "heavy",
        "lifecycle": lifecycle,
        "served_name": served_name,
        "port": 8000,
        "tags": ["lab", "eugr", "dspark", "sidecar"],
        "speculative": {
            "method": "dspark",
            "sidecar_inventory": sidecar_inv,
            "sidecar_path": str(dspark_path),
            "num_speculative_tokens": 7,
            "draft_sample_method": "probabilistic",
            "target_weight_format": weight_format,
        },
        "eugr_recipe": str(eugr_path),
        "notes": (
            f"DSpark sidecar scaffold {datetime.now(timezone.utc).date().isoformat()}: "
            f"target /models/{target_inventory_path}, drafter {dspark_path}. "
            "k=7 probabilistic. Bench vs MTP before promote."
        ),
        "context": {
            "default": min(65536, native_len),
            "native": native_len,
            "kv_default": "fp8",
        },
    }
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def _dflash2_dir_ok(path: Path) -> bool:
    if not path.is_dir() or not (path / "config.json").is_file():
        return False
    if not any(path.glob("*.safetensors")):
        return False
    try:
        cfg = json.loads((path / "config.json").read_text())
    except (json.JSONDecodeError, OSError):
        return False
    archs = [str(a) for a in (cfg.get("architectures") or [])]
    return "DFlash2DraftModel" in archs


def discover_dflash2_sidecar(slug: str) -> Path | None:
    slug_l = slug.lower()
    candidates = [
        MODELS_ROOT / "incoai" / f"{slug}-dflash2" / "dflash",
        MODELS_ROOT / "z-lab" / f"{slug}-dflash2" / "dflash",
        MODELS_ROOT / "z-lab" / slug / "dflash",
        MODELS_ROOT / "incoai" / f"{slug}-dflash2" / "hf",
    ]
    for path in candidates:
        if _dflash2_dir_ok(path):
            return path
    if not MODELS_ROOT.is_dir():
        return None
    for lab_dir in MODELS_ROOT.iterdir():
        if not lab_dir.is_dir():
            continue
        for model_dir in lab_dir.iterdir():
            if not model_dir.is_dir():
                continue
            name = model_dir.name.lower()
            if "dflash2" not in name or slug_l not in name:
                continue
            for sub in ("dflash", "hf", ""):
                path = model_dir / sub if sub else model_dir
                if _dflash2_dir_ok(path):
                    return path
    return None


def find_existing_dflash2_profile(target_inventory: str) -> str | None:
    for base in (RECIPES_DRAFTS_DIR, RECIPES_DIR):
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.yaml")):
            try:
                data = load_yaml(path)
            except SystemExit:
                continue
            spec = data.get("speculative") or {}
            if (
                data.get("inventory_path") == target_inventory
                and spec.get("method") == "dflash"
                and spec.get("variant") == "dflash2"
                and data.get("id")
            ):
                return str(data["id"])
    return None


def write_eugr_dflash2_service(
    profile_id: str,
    target_inventory: str,
    served_name: str,
    dflash_path: Path,
) -> Path:
    found = discover_vllm_weights_dir(MODELS_ROOT / target_inventory)
    if found is None:
        raise RuntimeError(f"no vLLM weights under /models/{target_inventory}")
    model_dir, weight_format = found
    max_len = infer_max_model_len(model_dir, weight_format)
    load_fmt = eugr_load_format(model_dir, weight_format)
    moe_line = (
        "    --moe-backend marlin \\\n"
        if weight_format == "nvfp4" and is_moe_model(model_dir)
        else ""
    )
    parser_lines = eugr_qwen_serve_lines(model_dir)
    attn_line = eugr_attn_line(model_dir)
    lmo_line = eugr_language_model_only_line(model_dir)
    env_block = eugr_nvfp4_env_yaml() if weight_format == "nvfp4" else ""
    gpu_mem = 0.80 if weight_format == "nvfp4" else 0.85
    spec_json = (
        f'{{{{"method": "dflash", "model": "{dflash_path}", '
        f'"num_speculative_tokens": 7}}}}'
    )
    path = SERVICES_DIR / f"eugr-{profile_id}.yaml"
    content = f"""# Generated by spark-inference DFlash2 sidecar scaffold ({profile_id})
recipe_version: "1"
name: {profile_id}
description: eugr vLLM DFlash2 speculative serve for {target_inventory}

model: {served_name}
container: vllm-node
{env_block}
mods:
  - {DFLASH2_MOD_DIR}
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: {gpu_mem}
  max_model_len: {max_len}
  max_num_seqs: 4
  max_num_batched_tokens: 8192

command: |
  vllm serve {model_dir} \\
    --host {{host}} \\
    --port {{port}} \\
    --served-model-name {served_name} \\
    --tensor-parallel-size {{tensor_parallel}} \\
    --trust-remote-code \\
    --kv-cache-dtype fp8 \\
{attn_line}{lmo_line}{parser_lines}{moe_line}    --gpu-memory-utilization {{gpu_memory_utilization}} \\
    --max-model-len {{max_model_len}} \\
    --max-num-seqs {{max_num_seqs}} \\
    --max-num-batched-tokens {{max_num_batched_tokens}} \\
    --enable-chunked-prefill \\
    --enable-prefix-caching \\
    --load-format {load_fmt} \\
    --speculative-config '{spec_json}'
"""
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def scaffold_dflash2_recipe(target_inventory_path: str) -> dict[str, Any]:
    target_inventory_path = target_inventory_path.strip().strip("/")
    if "/" not in target_inventory_path:
        raise RuntimeError("inventory_path must be lab/slug")
    slug = target_inventory_path.split("/", 1)[1]
    dflash_path = discover_dflash2_sidecar(slug)
    if dflash_path is None:
        raise RuntimeError(
            f"no DFlash2 drafter on disk for slug {slug} "
            f"(expected incoai/{slug}-dflash2/dflash)"
        )
    found = discover_vllm_weights_dir(MODELS_ROOT / target_inventory_path)
    if found is None:
        raise RuntimeError(
            f"no vLLM target weights at /models/{target_inventory_path}"
        )
    model_dir, weight_format = found
    native_len = infer_max_model_len(model_dir, weight_format)
    existing = find_existing_dflash2_profile(target_inventory_path)
    profile_id = existing or make_variant_profile_id(target_inventory_path, "dflash2-eugr")
    base_served = re.sub(r"[^a-z0-9._-]+", "-", slug.lower()).strip("-")[:40]
    served_name = f"{base_served}-dflash2"
    sidecar_inv = str(dflash_path.relative_to(MODELS_ROOT)).rsplit("/", 1)[0]
    eugr_path = write_eugr_dflash2_service(
        profile_id, target_inventory_path, served_name, dflash_path
    )
    lifecycle = LIFECYCLE_DRAFT
    existing_path = resolve_recipe_path(profile_id)
    if existing_path and existing_path.is_file():
        try:
            prev = load_yaml(existing_path)
            lifecycle = prev.get("lifecycle") or lifecycle
        except SystemExit:
            pass
    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": f"{slug} DFlash2 (eugr)",
        "inventory_path": target_inventory_path,
        "engine": "eugr",
        "tier": "heavy",
        "lifecycle": lifecycle,
        "served_name": served_name,
        "port": 8000,
        "tags": ["lab", "eugr", "dflash2", "sidecar"],
        "speculative": {
            "method": "dflash",
            "variant": "dflash2",
            "sidecar_inventory": sidecar_inv,
            "sidecar_path": str(dflash_path),
            "num_speculative_tokens": 7,
            "target_weight_format": weight_format,
            "requires_mod": str(DFLASH2_MOD_DIR),
        },
        "eugr_recipe": str(eugr_path),
        "notes": (
            f"DFlash2 sidecar scaffold {datetime.now(timezone.utc).date().isoformat()}: "
            f"target /models/{target_inventory_path}, drafter {dflash_path}. "
            "vLLM PR 52816 overlay via mods/eugr-dflash2. k=7."
        ),
        "context": {
            "default": min(65536, native_len),
            "native": native_len,
            "kv_default": "fp8",
        },
    }
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def scaffold_recipe(
    inventory_path: str,
    engine: str,
    *,
    name: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    inventory_path = inventory_path.strip().strip("/")
    if "/" not in inventory_path:
        raise RuntimeError("inventory_path must be lab/slug")
    if engine not in {"llamacpp", "eugr"}:
        raise RuntimeError("engine must be llamacpp or eugr")

    model_root = MODELS_ROOT / inventory_path
    if not model_root.is_dir():
        raise RuntimeError(f"model not on disk: /models/{inventory_path}")

    profile_id = make_profile_id(inventory_path, engine)
    slug = inventory_path.split("/", 1)[1]
    served_name = re.sub(r"[^a-z0-9._-]+", "-", slug.lower()).strip("-")[:48]
    display = name or f"{slug} ({engine})"

    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": display,
        "inventory_path": inventory_path,
        "engine": engine,
        "tier": tier or ("heavy" if engine == "eugr" else "fast"),
        "lifecycle": LIFECYCLE_DRAFT,
        "served_name": served_name,
        "port": 8000 if engine == "eugr" else 8081,
        "tags": ["lab", engine],
        "notes": (
            f"Scaffolded {datetime.now(timezone.utc).date().isoformat()} from "
            f"/models/{inventory_path}. Mark testing, switch, bench, then promote."
        ),
    }

    if engine == "llamacpp":
        gguf = discover_gguf(model_root)
        if gguf is None:
            raise RuntimeError(f"no .gguf under /models/{inventory_path}")
        recipe["model"] = str(gguf)
        try:
            if gguf.stat().st_size >= 40 * 1024**3:
                recipe["tier"] = "heavy"
        except OSError:
            pass
        recipe["llamacpp_args"] = ["-ngl", "999", "-fa", "1", "--no-mmap", "-c", "32768"]
    else:
        eugr_path = write_eugr_service(profile_id, inventory_path, served_name)
        recipe["eugr_recipe"] = str(eugr_path)

    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def _is_mtp_gguf_name(path: Path) -> bool:
    return "mtp" in path.name.lower()


def discover_mtp_gguf_pair(model_root: Path) -> tuple[Path, Path] | None:
    """Main GGUF + MTP draft GGUF (subdir or sibling file)."""
    mtp_dir = model_root / "mtp-gguf"
    mtp_files: list[Path] = []
    if mtp_dir.is_dir():
        mtp_files = sorted(mtp_dir.glob("*.gguf"))
    if not mtp_files:
        mtp_files = sorted(
            p for p in model_root.rglob("*.gguf") if _is_mtp_gguf_name(p)
        )
    if not mtp_files:
        return None
    mtp_path = mtp_files[0]
    main = discover_gguf(model_root)
    if main is None or main.resolve() == mtp_path.resolve():
        main_candidates = sorted(
            p
            for p in model_root.rglob("*.gguf")
            if not _is_mtp_gguf_name(p)
        )
        if not main_candidates:
            return None
        main = main_candidates[0]
    return main, mtp_path


def _checkpoint_has_mtp_tensors(model_dir: Path) -> bool:
    """True when MTP lives inside the main shards (Qwen3.8 NVFP4) or a sidecar file."""
    idx = model_dir / "model.safetensors.index.json"
    if not idx.is_file():
        return False
    try:
        data = json.loads(idx.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    wm = data.get("weight_map") or {}
    return any("mtp" in str(key).lower() for key in wm)


def discover_mtp_safetensors(model_dir: Path) -> Path | None:
    path = model_dir / "mtp.safetensors"
    if path.is_file():
        return path
    if _checkpoint_has_mtp_tensors(model_dir):
        return model_dir
    return None


def make_variant_profile_id(inventory_path: str, suffix: str) -> str:
    lab, slug = inventory_path.split("/", 1)
    raw = f"{lab}-{slug.replace('.', '-')}-{suffix}".lower()
    raw = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-")
    base = raw[:56].strip("-") or "profile"
    candidate = base
    n = 2
    while resolve_recipe_path(candidate):
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def write_eugr_mtp_service(
    profile_id: str,
    inventory_path: str,
    served_name: str,
) -> Path:
    found = discover_vllm_weights_dir(MODELS_ROOT / inventory_path)
    if found is None:
        raise RuntimeError(
            f"no vLLM weights (nvfp4/ or hf/) under /models/{inventory_path}"
        )
    model_dir, weight_format = found
    if discover_mtp_safetensors(model_dir) is None:
        raise RuntimeError(f"no mtp.safetensors beside weights in {model_dir}")
    moe_line = (
        "    --moe-backend marlin \\\n"
        if weight_format == "nvfp4" and is_moe_model(model_dir)
        else ""
    )
    attn_line = eugr_attn_line(model_dir)
    load_fmt = eugr_load_format(model_dir, weight_format)
    lmo_line = eugr_language_model_only_line(model_dir)
    parser_lines = eugr_qwen_serve_lines(model_dir)
    env_block = eugr_nvfp4_env_yaml() if weight_format == "nvfp4" else ""
    max_len = infer_max_model_len(model_dir, weight_format)
    if is_moe_model(model_dir):
        spec_json = (
            '{{"method": "mtp", "num_speculative_tokens": 3, '
            '"moe_backend": "triton"}}'
        )
    else:
        spec_json = '{{"method": "mtp", "num_speculative_tokens": 3}}'
    path = SERVICES_DIR / f"eugr-{profile_id}.yaml"
    content = f"""# Generated by spark-inference MTP scaffold ({profile_id})
recipe_version: "1"
name: {profile_id}
description: eugr vLLM MTP speculative serve for {inventory_path}

model: {served_name}
container: vllm-node
{env_block}
defaults:
  port: 8000
  host: 0.0.0.0
  tensor_parallel: 1
  gpu_memory_utilization: 0.85
  max_model_len: {max_len}
  max_num_seqs: 4
  max_num_batched_tokens: 8192

command: |
  vllm serve {model_dir} \\
    --host {{host}} \\
    --port {{port}} \\
    --served-model-name {served_name} \\
    --tensor-parallel-size {{tensor_parallel}} \\
    --trust-remote-code \\
    --kv-cache-dtype fp8 \\
{attn_line}{lmo_line}{parser_lines}{moe_line}    --gpu-memory-utilization {{gpu_memory_utilization}} \\
    --max-model-len {{max_model_len}} \\
    --max-num-seqs {{max_num_seqs}} \\
    --max-num-batched-tokens {{max_num_batched_tokens}} \\
    --enable-chunked-prefill \\
    --enable-prefix-caching \\
    --load-format {load_fmt} \\
    --speculative-config '{spec_json}'
"""
    SERVICES_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def scaffold_mtp_eugr_recipe(
    inventory_path: str,
    *,
    name: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    inventory_path = inventory_path.strip().strip("/")
    profile_id = make_variant_profile_id(inventory_path, "mtp-eugr")
    slug = inventory_path.split("/", 1)[1]
    served_name = re.sub(r"[^a-z0-9._-]+", "-", f"{slug}-mtp".lower()).strip("-")[:48]
    eugr_path = write_eugr_mtp_service(profile_id, inventory_path, served_name)
    found = discover_vllm_weights_dir(MODELS_ROOT / inventory_path)
    native_len = (
        infer_max_model_len(found[0], found[1]) if found else 262144
    )
    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": name or f"{slug} MTP (eugr)",
        "inventory_path": inventory_path,
        "engine": "eugr",
        "tier": tier or "heavy",
        "lifecycle": LIFECYCLE_DRAFT,
        "served_name": served_name,
        "port": 8000,
        "tags": ["lab", "eugr", "mtp"],
        "mtp": {"method": "mtp", "num_speculative_tokens": 3},
        "eugr_recipe": str(eugr_path),
        "notes": (
            f"MTP scaffold {datetime.now(timezone.utc).date().isoformat()} from "
            f"/models/{inventory_path}. Bench vs non-MTP baseline before promote."
        ),
        "context": {
            "default": min(65536, native_len),
            "native": native_len,
            "kv_default": "fp8",
        },
    }
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def scaffold_mtp_llamacpp_recipe(
    inventory_path: str,
    *,
    name: str | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    inventory_path = inventory_path.strip().strip("/")
    model_root = MODELS_ROOT / inventory_path
    pair = discover_mtp_gguf_pair(model_root)
    if pair is None:
        raise RuntimeError(f"no MTP GGUF pair under /models/{inventory_path}")
    main_gguf, mtp_gguf = pair
    profile_id = make_variant_profile_id(inventory_path, "mtp-llama")
    slug = inventory_path.split("/", 1)[1]
    served_name = re.sub(r"[^a-z0-9._-]+", "-", f"{slug}-mtp".lower()).strip("-")[:48]
    args = ["-ngl", "999", "-fa", "1", "--no-mmap", "-c", "32768"]
    recipe: dict[str, Any] = {
        "id": profile_id,
        "name": name or f"{slug} MTP (llama.cpp)",
        "inventory_path": inventory_path,
        "engine": "llamacpp",
        "tier": tier or "fast",
        "lifecycle": LIFECYCLE_DRAFT,
        "served_name": served_name,
        "port": 8081,
        "model": str(main_gguf),
        "tags": ["lab", "llamacpp", "mtp"],
        "mtp": {"method": "mtp", "draft_model": str(mtp_gguf)},
        "llamacpp_args": args,
        "notes": (
            f"MTP GGUF scaffold {datetime.now(timezone.utc).date().isoformat()}: "
            f"main {main_gguf.name}, draft {mtp_gguf.name}. "
            "Wire draft model in spark-llama when runner supports it; bench first."
        ),
    }
    try:
        if main_gguf.stat().st_size >= 40 * 1024**3:
            recipe["tier"] = "heavy"
    except OSError:
        pass
    path = draft_recipe_path(profile_id)
    save_recipe_file(path, recipe)
    trigger_inventory_rebuild()
    return recipe


def resolve_scaffold_kind(
    inventory_path: str,
    plan: dict[str, Any] | None = None,
) -> str:
    """Return scaffold route: ds4, dflash, mtp_eugr, mtp_llama, llamacpp, eugr."""
    plan = plan or {}
    engine = str(plan.get("engine") or "").lower()
    fmt = str(plan.get("format") or "").lower()
    subpath = str(plan.get("subpath") or "").lower()
    repo = str(plan.get("repo") or "").lower()
    kind = str(plan.get("scaffold_kind") or "").lower()
    if kind in {"ds4", "dflash", "dspark", "dflash2", "mtp_eugr", "mtp_llama", "llamacpp", "eugr"}:
        return kind
    if engine == "ds4":
        return "ds4"
    if fmt == "dflash" or "dflash" in repo or subpath == "dflash":
        return "dflash"

    inv = inventory_path.strip().strip("/")
    slug = inv.split("/", 1)[1] if "/" in inv else inv
    if inv.startswith("z-lab/") and discover_dflash_sidecar(slug):
        return "dflash"

    files = [str(f).lower() for f in (plan.get("files") or [])]
    if (
        "mtp" in subpath
        or "mtp" in repo
        or any("mtp" in f for f in files)
        or "-mtp-" in repo
    ):
        if fmt == "gguf" or engine in {"llamacpp", "gguf"} or subpath in {
            "gguf",
            "mtp-gguf",
        }:
            return "mtp_llama"

    model_root = MODELS_ROOT / inv
    if model_root.is_dir():
        found = discover_vllm_weights_dir(model_root)
        if found:
            model_dir, _ = found
            if discover_mtp_safetensors(model_dir) and is_qwen36_family(model_dir):
                return "mtp_eugr"
        if discover_mtp_gguf_pair(model_root):
            return "mtp_llama"
        if discover_gguf(model_root) and (
            fmt == "gguf" or (model_root / "gguf").is_dir()
        ):
            return "llamacpp"

    return "llamacpp" if fmt == "gguf" or engine == "llamacpp" else "eugr"


def scaffold_auto(
    inventory_path: str,
    plan: dict[str, Any] | None = None,
    *,
    name: str | None = None,
    tier: str | None = None,
    engine: str | None = None,
) -> dict[str, Any]:
    """Route scaffold from on-disk layout + download plan (Phase 5d)."""
    kind = resolve_scaffold_kind(inventory_path, plan)
    if kind == "ds4":
        return scaffold_ds4_recipe(inventory_path, name=name, tier=tier)
    if kind == "dflash":
        return scaffold_dflash_recipe(inventory_path)
    if kind == "dspark":
        return scaffold_dspark_recipe(inventory_path)
    if kind == "dflash2":
        return scaffold_dflash2_recipe(inventory_path)
    if kind == "mtp_eugr":
        return scaffold_mtp_eugr_recipe(inventory_path, name=name, tier=tier)
    if kind == "mtp_llama":
        return scaffold_mtp_llamacpp_recipe(inventory_path, name=name, tier=tier)
    picked = (engine or "").strip().lower()
    if picked in {"llamacpp", "eugr"}:
        return scaffold_recipe(inventory_path, picked, name=name, tier=tier)
    if kind == "llamacpp":
        return scaffold_recipe(inventory_path, "llamacpp", name=name, tier=tier)
    return scaffold_recipe(inventory_path, "eugr", name=name, tier=tier)


def require_roi_profile(recipe: dict[str, Any]) -> None:
    """A recipe cannot leave draft until it joins or creates an ROI profile."""
    roi = str(recipe.get("roi_profile") or "").strip()
    recipe_id = str(recipe.get("id") or "").strip()
    if not roi:
        hint = ""
        if recipe_id:
            lines = roimod.suggestion_lines(recipe_id, str(recipe.get("inventory_path") or ""))
            # First line repeats the requirement. Keep the join / create commands.
            hint = " " + " ".join(lines[1:])
        raise RuntimeError(f"roi_profile required before this recipe can leave draft.{hint}")
    if not roimod.profile_exists(roi):
        raise RuntimeError(f"unknown roi_profile: {roi}")
    if recipe_id:
        tags = roimod.load_tags()
        if tags.get(recipe_id) != roi:
            tags[recipe_id] = roi
            roimod.save_tags(tags)



def set_recipe_favorite(profile_id: str, favorite: bool) -> dict[str, Any]:
    """Pin a recipe to the top of the inference list."""
    path = resolve_recipe_path(profile_id)
    if path is None:
        raise RuntimeError(f"unknown profile: {profile_id}")
    recipe = load_yaml(path)
    if favorite:
        recipe["favorite"] = True
    else:
        recipe.pop("favorite", None)
    recipe["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_recipe_file(path, recipe)
    recipe["id"] = profile_id
    return recipe


def set_recipe_lifecycle(profile_id: str, lifecycle: str) -> dict[str, Any]:
    if lifecycle not in LIFECYCLE_VALID:
        raise RuntimeError(f"invalid lifecycle: {lifecycle}")
    path = resolve_recipe_path(profile_id)
    if path is None:
        raise RuntimeError(f"unknown profile: {profile_id}")
    # recipes/ holds live + failed; drafts/ holds draft/testing until promote.
    if path.parent == RECIPES_DIR and lifecycle == LIFECYCLE_DRAFT:
        raise RuntimeError("production recipes live in recipes/ — use discard to remove")
    recipe = load_yaml(path)
    recipe["id"] = profile_id
    if lifecycle in {LIFECYCLE_TESTING, LIFECYCLE_WORKS, LIFECYCLE_PRODUCTION}:
        require_roi_profile(recipe)
    recipe["lifecycle"] = lifecycle
    recipe["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_recipe_file(path, recipe)
    recipe["id"] = profile_id
    if lifecycle == LIFECYCLE_TESTING:
        sync_spark_status_for_testing(recipe)
    trigger_inventory_rebuild()
    return recipe


def promote_recipe(profile_id: str) -> dict[str, Any]:
    draft_path = draft_recipe_path(profile_id)
    prod_path = production_recipe_path(profile_id)
    if draft_path.is_file():
        # Normal flow: bench in drafts/, then promote into recipes/.
        recipe = load_yaml(draft_path)
        recipe["id"] = profile_id
        lifecycle = infer_lifecycle(recipe, draft_path)
        if lifecycle == LIFECYCLE_DRAFT:
            raise RuntimeError("mark recipe as testing before promote (bench first)")
        require_roi_profile(recipe)
        recipe["lifecycle"] = LIFECYCLE_WORKS
        recipe["promoted_at"] = datetime.now(timezone.utc).isoformat()
        save_recipe_file(prod_path, recipe)
        draft_path.unlink()
    elif prod_path.is_file():
        # Already in recipes/ (e.g. a live recipe was marked testing or failed).
        # Marking testing must not be a one-way door — promote in place.
        recipe = load_yaml(prod_path)
        recipe["id"] = profile_id
        lifecycle = infer_lifecycle(recipe, prod_path)
        if lifecycle in LIFECYCLE_LIVE:
            raise RuntimeError(f"already live: {profile_id}")
        require_roi_profile(recipe)
        recipe["lifecycle"] = LIFECYCLE_WORKS
        recipe["promoted_at"] = datetime.now(timezone.utc).isoformat()
        save_recipe_file(prod_path, recipe)
    else:
        raise RuntimeError(f"no recipe: {profile_id}")

    profiles = enabled_profiles()
    if profile_id not in profiles:
        profiles.append(profile_id)
        save_profiles_index(profiles)

    sync_spark_status_for_works(recipe)
    trigger_inventory_rebuild()
    recipe["id"] = profile_id
    return recipe


def discard_recipe(profile_id: str) -> None:
    if profile_id in enabled_profiles():
        raise RuntimeError("cannot discard production profile — remove from inference-profiles.yaml first")
    draft_path = draft_recipe_path(profile_id)
    if draft_path.is_file():
        draft_path.unlink()
        trigger_inventory_rebuild()
        return
    prod_path = production_recipe_path(profile_id)
    if prod_path.is_file():
        raise RuntimeError("production recipes must be demoted manually")
    raise RuntimeError(f"no recipe: {profile_id}")


_QUANT_SUFFIXES = frozenset(
    {
        "nvfp4",
        "fp8",
        "fp4",
        "fp16",
        "bf16",
        "gguf",
        "exl3",
        "awq",
        "gptq",
        "int4",
        "int8",
        "autoround",
        "prismaquant",
        "dflash",
    }
)
_QUANT_LABELS = {
    "nvfp4": "NVFP4",
    "fp8": "FP8",
    "fp4": "FP4",
    "fp16": "FP16",
    "bf16": "BF16",
    "gguf": "GGUF",
    "exl3": "EXL3",
    "awq": "AWQ",
    "gptq": "GPTQ",
    "int4": "INT4",
    "int8": "INT8",
    "autoround": "AutoRound",
    "prismaquant": "PrismaQuant",
    "dflash": "DFlash",
    "hf": "HF",
    "mtp-gguf": "MTP GGUF",
}
_QUANT_TAG_ORDER = (
    "nvfp4",
    "fp4",
    "fp8",
    "fp16",
    "bf16",
    "exl3",
    "awq",
    "gptq",
    "int4",
    "int8",
    "prismaquant",
)
_GGUF_QUANT_RE = re.compile(r"(IQ\d[A-Z0-9]*|Q\d(?:_[A-Z0-9]+)+)", re.I)
_SIZE_TOKEN_RE = re.compile(r"^a?\d+(?:\.\d+)?b$", re.I)


def _catalog_by_id() -> dict[str, dict[str, Any]]:
    if not CATALOG_FILE.is_file():
        return {}
    data = load_yaml(CATALOG_FILE)
    out: dict[str, dict[str, Any]] = {}
    for row in data.get("models") or []:
        if isinstance(row, dict) and row.get("id"):
            out[str(row["id"])] = row
    return out


def _inventory_params() -> dict[str, dict[str, Any]]:
    """Param counts the inventory builder parsed from config.json."""
    if not INVENTORY_FILE.is_file():
        return {}
    try:
        data = json.loads(INVENTORY_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in data.get("models") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        out[str(row["id"])] = {
            "param_b": row.get("param_b"),
            "param_active_b": row.get("param_active_b"),
            "architecture": row.get("architecture"),
            "release_date": row.get("release_date"),
            "release_date_source": row.get("release_date_source"),
        }
    return out


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


_EVALS_CACHE: tuple[float, dict[str, Any]] | None = None
_USE_CASES_CACHE: tuple[float, dict[str, list[str]]] | None = None


def load_published_evals() -> dict[str, Any]:
    """Vendor SWE / Terminal-Bench figures for base models, with alias map."""
    global _EVALS_CACHE
    stamp = _mtime(PUBLISHED_EVALS_FILE)
    if _EVALS_CACHE is not None and _EVALS_CACHE[0] == stamp:
        return _EVALS_CACHE[1]
    models: dict[str, Any] = {}
    if PUBLISHED_EVALS_FILE.is_file():
        data = load_yaml(PUBLISHED_EVALS_FILE)
        raw = data.get("models") or {}
        if isinstance(raw, dict):
            models = raw
    alias_to_base: dict[str, str] = {}
    for base_id, entry in models.items():
        if not isinstance(entry, dict):
            continue
        alias_to_base[str(base_id)] = str(base_id)
        for alias in entry.get("aliases") or []:
            alias = str(alias).strip()
            if alias:
                alias_to_base[alias] = str(base_id)
    out = {"models": models, "alias_to_base": alias_to_base}
    _EVALS_CACHE = (stamp, out)
    return out


def _eval_record(block: Any) -> dict[str, Any] | None:
    if not isinstance(block, dict):
        return None
    score = block.get("score")
    if score is None:
        return None
    return {
        "score": score,
        "source_name": str(block.get("source_name") or ""),
        "source_url": str(block.get("source_url") or ""),
        "as_of": str(block.get("as_of") or ""),
        "suite": str(block.get("suite") or ""),
    }


def recipe_evals(inventory_path: str) -> dict[str, Any]:
    """Published base-model evals this recipe inherits, mirroring sparkbench.dev."""
    evals = load_published_evals()
    base = (evals.get("alias_to_base") or {}).get(str(inventory_path or ""))
    entry = (evals.get("models") or {}).get(base) if base else None
    out: dict[str, Any] = {
        "swe": None,
        "tb": None,
        "aa_url": "",
        "base": base,
        "inherited": bool(base) and str(base) != str(inventory_path or ""),
    }
    if not isinstance(entry, dict):
        return out
    out["swe"] = _eval_record(entry.get("swe_verified"))
    out["tb"] = _eval_record(entry.get("terminal_bench"))
    out["aa_url"] = str(entry.get("aa_url") or "").strip()
    return out


def load_use_cases() -> dict[str, list[str]]:
    """inventory_path → curated use-case tags (Code / Agents / Reasoning / …)."""
    global _USE_CASES_CACHE
    stamp = _mtime(USE_CASES_FILE)
    if _USE_CASES_CACHE is not None and _USE_CASES_CACHE[0] == stamp:
        return _USE_CASES_CACHE[1]
    out: dict[str, list[str]] = {}
    if USE_CASES_FILE.is_file():
        data = load_yaml(USE_CASES_FILE)
        raw = data.get("models") or {}
        if isinstance(raw, dict):
            for key, val in raw.items():
                if isinstance(val, list):
                    out[str(key)] = [str(v) for v in val]
    _USE_CASES_CACHE = (stamp, out)
    return out


def recipe_pbm_fills(profile_id: str) -> dict[str, float | None]:
    """Decode tok/s at each PBM context fill for the leaderboard curve."""
    entry = load_pbm_profiles().get(profile_id)
    out: dict[str, float | None] = {"4k": None, "50k": None, "100k": None}
    if not isinstance(entry, dict):
        return out
    for key in out:
        val = entry.get(f"tok_s_{key}")
        if val is None:
            continue
        try:
            out[key] = float(val)
        except (TypeError, ValueError):
            continue
    return out


def _num_or_none(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num:
        return None
    return num


def _pretty_token(tok: str) -> str:
    if _SIZE_TOKEN_RE.match(tok):
        return tok.upper()
    if tok.lower() == "it":
        return "IT"
    if tok.isdigit():
        return tok
    return tok[:1].upper() + tok[1:]


def _pretty_variant(src: str) -> str:
    parts = [p for p in src.split("-") if p]
    chunks: list[str] = []
    sizes: list[str] = []
    for part in parts:
        if _SIZE_TOKEN_RE.match(part):
            sizes.append(part.upper())
            continue
        if sizes:
            chunks.append("-".join(sizes))
            sizes = []
        chunks.append(_pretty_token(part))
    if sizes:
        chunks.append("-".join(sizes))
    return " ".join(chunks).strip()


def _strip_quant_suffix(slug: str) -> tuple[str, list[str]]:
    parts = slug.lower().split("-")
    found: list[str] = []
    while parts and parts[-1] in _QUANT_SUFFIXES:
        found.append(parts.pop())
    found.reverse()
    return "-".join(parts), found


def _quant_label(token: str) -> str:
    key = token.strip().lower()
    if not key:
        return ""
    if key in _QUANT_LABELS:
        return _QUANT_LABELS[key]
    if _GGUF_QUANT_RE.fullmatch(key):
        return key.upper()
    return token.upper()


def _quant_from_gguf_path(recipe: dict[str, Any]) -> str:
    paths = [recipe.get("model")]
    llama = recipe.get("llamacpp")
    if isinstance(llama, dict):
        paths.append(llama.get("model"))
    for raw in paths:
        if not raw:
            continue
        match = _GGUF_QUANT_RE.search(Path(str(raw)).name)
        if match:
            return match.group(1).upper()
    return ""


def recipe_quant(recipe: dict[str, Any], entry: dict[str, Any], slug: str) -> str:
    from_file = _quant_from_gguf_path(recipe)
    if from_file:
        return from_file
    spec = recipe.get("speculative")
    if isinstance(spec, dict):
        weight = str(spec.get("target_weight_format") or "").strip().lower()
        if weight:
            return _quant_label(weight)
    tags = {str(t).lower() for t in (recipe.get("tags") or [])}
    for token in _QUANT_TAG_ORDER:
        if token in tags:
            if token == "int4" and "autoround" in tags:
                return "INT4 AutoRound"
            return _quant_label(token)
    _body, suffixes = _strip_quant_suffix(slug)
    if not suffixes:
        suffixes = [part for part in slug.lower().split("-") if part in _QUANT_SUFFIXES]
    if suffixes:
        if suffixes == ["int4", "autoround"]:
            return "INT4 AutoRound"
        return _quant_label(suffixes[-1])
    variants = entry.get("variants") if isinstance(entry.get("variants"), list) else []
    engine = str(recipe.get("engine") or "")
    prefer = {
        "llamacpp": {"gguf", "mtp-gguf"},
        "ds4": {"gguf"},
        "sparkinfer": {"exl3"},
        "eugr": {"nvfp4", "fp8", "fp4", "awq", "hf"},
    }.get(engine, set())
    formats = [
        str(v.get("format") or "").strip().lower()
        for v in variants
        if isinstance(v, dict) and v.get("format")
    ]
    for fmt in formats:
        if fmt in prefer:
            return _quant_label(fmt)
    if formats:
        return _quant_label(formats[0])
    return "—"


def recipe_input_modes(recipe: dict[str, Any]) -> list[str]:
    modes = ["text"]
    mm = cookbook_multimodal(recipe) or {}
    if mm.get("vision") is True:
        modes.append("vision")
    tags = {str(t).lower() for t in (recipe.get("tags") or [])}
    if mm.get("video_per_request") or "video" in tags:
        modes.append("video")
    return modes


def _variant_from_slug(slug: str) -> str:
    body, _quants = _strip_quant_suffix(slug.strip().lower())
    if "flash-next" in body or "flashnext" in body:
        return "Flash Next"
    if "coder-next" in body:
        return "Coder Next"
    laguna = re.search(r"laguna-(xs|s)\b", body)
    if laguna:
        return "XS" if laguna.group(1) == "xs" else "S"
    parts = [p for p in body.split("-") if p]
    sizes = [p.upper() for p in parts if _SIZE_TOKEN_RE.match(p)]
    extras: list[str] = []
    for part in parts:
        if part == "it":
            extras.append("IT")
        elif part in {"coder", "instruct", "reasoning", "agentic", "flash"}:
            extras.append("Flash" if part == "flash" else _pretty_token(part))
    if extras == ["Flash"] and not sizes:
        return "Flash"
    if sizes and extras == ["Flash"]:
        return "Flash"
    if sizes:
        base = "-".join(sizes)
        return f"{base} {' '.join(extras)}".strip() if extras else base
    if "flash" in parts:
        return "Flash"
    return "Base"


def classify_model(hay: str, slug: str) -> tuple[str, str, str]:
    """Family, version label, variant. Family is the model line, not the publisher."""
    h = hay.lower()
    variant = _variant_from_slug(slug)

    def qwen_ver() -> str:
        if re.search(r"qwen\s*4|qwen4", h):
            return "Qwen4"
        if re.search(r"qwen\s*3[\.\-_]?8|qwen3\.8|qwen38", h):
            return "Qwen3.8"
        if re.search(r"qwen\s*3[\.\-_]?6|qwen3\.6|qwen36|qwopus\s*3[\.\-_]?6", h):
            return "Qwen3.6"
        if re.search(r"qwen\s*3[\.\-_]?5|qwen3\.5|qwen35", h):
            return "Qwen3.5"
        if re.search(r"qwen\s*3|qwen3|qwopus", h):
            return "Qwen3"
        return "Qwen"

    if re.search(r"deepseek", h) and re.search(r"v\s*4|v4", h):
        return "DeepSeek", "DeepSeek V4", variant
    if re.search(r"deepseek", h):
        return "DeepSeek", "DeepSeek R1", variant
    if re.search(r"diffusiongemma", h):
        return "DiffusionGemma", "DiffusionGemma", variant
    if re.search(r"gemma", h):
        return "Gemma", "Gemma 4", variant
    if re.search(r"qwen|qwopus", h) and re.search(r"flash[\.\-_]?next", h):
        return "Qwen", "Qwen3.8", "Flash Next"
    if re.search(r"qwen", h) and re.search(r"coder[\.\-_]?next", h):
        ver = qwen_ver()
        return "Qwen", ver if ver != "Qwen" else "Qwen3", "Coder Next"
    if re.search(r"qwen[\.\-_]?4|qwen4", h):
        return "Qwen", "Qwen4", variant
    if re.search(r"qwen|qwopus", h):
        return "Qwen", qwen_ver(), variant
    ornith = re.search(r"ornith[\.\-_]?(\d+\.\d+)", h)
    if ornith:
        return "Ornith", f"Ornith {ornith.group(1)}", variant
    if "ornith" in h:
        return "Ornith", "Ornith", variant
    laguna = re.search(r"laguna[\w.\-]*?(\d+\.\d+)", h)
    if laguna or "laguna" in h:
        ver = laguna.group(1) if laguna else ""
        return "Laguna", f"Laguna {ver}".strip(), variant
    if re.search(r"hermes", h):
        return "Hermes", "Hermes 4", variant
    if re.search(r"phi", h):
        return "Phi", "Phi 4", variant
    step = re.search(r"step[\.\-_]?(\d+\.\d+)", h)
    if step or "step" in h:
        return "Step", f"Step {step.group(1)}" if step else "Step", variant
    glm = re.search(r"glm[\.\-_]?(\d+(?:\.\d+)?)", h)
    if glm:
        return "GLM", f"GLM {glm.group(1)}", variant
    if re.search(r"mellum", h):
        return "Mellum", "Mellum 2", variant
    if re.search(r"qwythos", h):
        return "Qwythos", "Qwythos", variant
    pretty = _pretty_variant(slug) or "Other"
    return pretty or "Other", pretty or "—", variant


def recipe_identity(
    recipe: dict[str, Any],
    catalog: dict[str, dict[str, Any]],
    inventory: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    inv = str(recipe.get("inventory_path") or "").strip().strip("/")
    cid = str(recipe.get("catalog_id") or "").strip().strip("/")
    entry = catalog.get(cid) or catalog.get(inv) or {}
    measured = (inventory or {}).get(cid) or (inventory or {}).get(inv) or {}
    lab = str(entry.get("lab") or "").strip()
    if not lab and "/" in (cid or inv):
        lab = (cid or inv).split("/", 1)[0]
    slug = str(entry.get("slug") or "").strip()
    if not slug and "/" in (cid or inv):
        slug = (cid or inv).split("/", 1)[1]
    hay = " ".join(
        str(part)
        for part in (
            slug,
            inv,
            cid,
            entry.get("name"),
            recipe.get("name"),
            recipe.get("id"),
            recipe.get("served_name"),
        )
        if part
    )
    family, version, variant = classify_model(hay, slug) if slug or hay else ("Other", "—", "Base")
    param_b = _num_or_none(entry.get("param_b"))
    if param_b is None:
        param_b = _num_or_none(measured.get("param_b"))
    param_active = _num_or_none(entry.get("param_active_b"))
    if param_active is None:
        param_active = _num_or_none(measured.get("param_active_b"))
    architecture = str(entry.get("architecture") or measured.get("architecture") or "")
    if param_active is None and architecture == "dense":
        param_active = param_b
    return {
        "family": family,
        "lab": lab or "other",
        "version": version,
        "variant": variant or "Base",
        "quant": recipe_quant(recipe, entry, slug),
        "param_b": param_b,
        "param_active_b": param_active,
    }


def api_recipe_list() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    production = set(enabled_profiles())
    catalog = _catalog_by_id()
    inventory = _inventory_params()
    use_cases = load_use_cases()
    for profile_id in list_recipe_ids():
        try:
            recipe = load_recipe(profile_id)
        except SystemExit:
            continue
        item = recipe_public(recipe)
        lifecycle = recipe.get("lifecycle")
        item["lifecycle"] = lifecycle
        item["enabled"] = profile_id in production
        item["switchable"] = (
            lifecycle == LIFECYCLE_TESTING
            or (lifecycle in LIFECYCLE_LIVE and profile_id in production)
        )
        item["identity"] = recipe_identity(recipe, catalog, inventory)
        item["input_modes"] = recipe_input_modes(recipe)
        inv_path = str(recipe.get("inventory_path") or recipe.get("catalog_id") or "")
        cid = str(recipe.get("catalog_id") or "").strip().strip("/")
        measured = inventory.get(cid) or inventory.get(inv_path) or {}
        item["released"] = measured.get("release_date")
        item["released_source"] = measured.get("release_date_source") or ""
        item["pbm"] = recipe_pbm_fills(profile_id)
        item["evals"] = recipe_evals(inv_path)
        item["use_cases"] = use_cases.get(inv_path, [])
        items.append(item)
    return items


def curl_json(url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        with urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except (URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None


def eugr_running() -> bool:
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Names}}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return any(name in {"vllm_node", "spark-vllm-qwen36"} for name in out.splitlines())


def ds4_running() -> bool:
    pid_file = ROOT / "run" / "ds4-server.pid"
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def sparkinfer_running() -> bool:
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Names}}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return any("deepseek-v4-flash-spark" in name for name in out.splitlines())


def sglang_running() -> bool:
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Names}}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False
    return any(name.strip() == "qwen38-sglang" for name in out.splitlines())


def _docker_ps_names() -> set[str]:
    try:
        out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Names}}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return set()
    return {name.strip() for name in out.splitlines() if name.strip()}


def _active_recipe_container(engine: str, block: str) -> str | None:
    """Container name from the active recipe, when that recipe uses this engine."""
    if not STATE_FILE.is_file():
        return None
    try:
        state = json.loads(STATE_FILE.read_text())
        profile_id = state.get("profile")
        if not profile_id:
            return None
        recipe = load_recipe(str(profile_id))
    except (OSError, json.JSONDecodeError, SystemExit, ValueError):
        return None
    if str(recipe.get("engine") or "") != engine:
        return None
    section = recipe.get(block)
    if not isinstance(section, dict) or not section.get("container"):
        return None
    return str(section["container"])


_RECIPE_CONTAINERS_CACHE: dict[str, tuple[float, set[str]]] = {}


def _recipe_declared_containers(engine: str, block: str) -> set[str]:
    """Container names declared on recipes for this engine.

    The active-state file is not the only source: a status poll can delete it
    in the gap before `docker run`, and the custom name (vllm-fn-orca) would
    then be invisible.
    """
    key = f"{engine}:{block}"
    now = time.time()
    cached = _RECIPE_CONTAINERS_CACHE.get(key)
    if cached and now - cached[0] < 5:
        return cached[1]
    found: set[str] = set()
    for directory in (RECIPES_DIR, RECIPES_DRAFTS_DIR):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.yaml"):
            try:
                recipe = load_yaml(path)
            except (OSError, yaml.YAMLError, ValueError, SystemExit):
                continue
            if str(recipe.get("engine") or "") != engine:
                continue
            section = recipe.get(block)
            if isinstance(section, dict) and section.get("container"):
                found.add(str(section["container"]))
    _RECIPE_CONTAINERS_CACHE[key] = (now, found)
    return found


def _named_container_running(default: str, engine: str, block: str) -> bool:
    names = _docker_ps_names()
    if default in names:
        return True
    extra = _active_recipe_container(engine, block)
    if extra and extra in names:
        return True
    # State file still names the launch. Don't let some other recipe's
    # container keep a dead profile looking active.
    if STATE_FILE.is_file():
        return False
    return any(name in names for name in _recipe_declared_containers(engine, block))


def flashnext_running() -> bool:
    return _named_container_running("vllm-fn-tp1", "flashnext", "flashnext")


def tensorfold_running() -> bool:
    return _named_container_running("qwen38-flash-next-tf", "tensorfold", "tensorfold")


def llama_running() -> bool:
    pid_file = ROOT / "run" / "llama-server.pid"
    if not pid_file.is_file():
        return False
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def served_name_from_port(port: int) -> str | None:
    payload = curl_json(f"http://127.0.0.1:{port}/v1/models")
    if not payload:
        return None
    models = payload.get("data") or payload.get("models") or []
    if not models:
        return None
    first = models[0]
    return first.get("id") or first.get("name")


def _launch_pid_guards(profile_id: str) -> bool:
    """True while this profile's switch process is still in `up`.

    The engine container does not exist for a few seconds after write_state().
    A status poll in that window used to delete inference-active.json, and the
    load meter then had no started_at (or a clock rewritten at ready time).
    """
    pid = read_pid_file(SWITCH_PID_FILE)
    if not pid or not _pid_alive_not_zombie(pid):
        return False
    meta_profile = _read_switch_meta().get("profile")
    if isinstance(meta_profile, str) and meta_profile.strip():
        return meta_profile.strip() == str(profile_id)
    return True


def _clear_state_if_launch_done(profile_id: str) -> None:
    if _launch_pid_guards(profile_id):
        return
    clear_state()


def _engine_running(engine: str | None) -> bool:
    if engine == "eugr":
        return eugr_running()
    if engine == "llamacpp":
        return llama_running()
    if engine == "ds4":
        return ds4_running()
    if engine == "sparkinfer":
        return sparkinfer_running()
    if engine == "sglang":
        return sglang_running()
    if engine == "flashnext":
        return flashnext_running()
    if engine == "tensorfold":
        return tensorfold_running()
    return False


def _pending_launch_is_this_boot(recipe: dict[str, Any], engine_up: bool) -> bool:
    """True when the launch override is the container that is actually up.

    Matching only the engine published a Keys card over a still-running Orca
    container, with no state file and therefore no start clock.
    """
    if not engine_up:
        return False
    engine = str(recipe.get("engine") or "")
    section = recipe.get(engine)
    want = section.get("container") if isinstance(section, dict) else None
    if not want:
        return True
    return str(want) in _docker_ps_names()


def detect_active_profile() -> dict[str, Any] | None:
    if STATE_FILE.is_file():
        try:
            state = json.loads(STATE_FILE.read_text())
            profile_id = state.get("profile")
            if profile_id:
                recipe = load_recipe(profile_id)
                engine = recipe.get("engine")
                # docker run is minutes after write_state() on a first boot.
                # Publish the recipe anyway so the live card is not Idle.
                if not _engine_running(engine) and _launch_pid_guards(str(profile_id)):
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "eugr" and eugr_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "llamacpp" and llama_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "ds4" and ds4_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "sparkinfer" and sparkinfer_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "sglang" and sglang_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "flashnext" and flashnext_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "tensorfold" and tensorfold_running():
                    return {"profile": profile_id, "recipe": recipe, "state": state}
                if engine == "eugr" and not eugr_running() and not llama_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "llamacpp" and not llama_running() and not eugr_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "ds4" and not ds4_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "sparkinfer" and not sparkinfer_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "sglang" and not sglang_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "flashnext" and not flashnext_running():
                    _clear_state_if_launch_done(str(profile_id))
                elif engine == "tensorfold" and not tensorfold_running():
                    _clear_state_if_launch_done(str(profile_id))
        except (json.JSONDecodeError, OSError, SystemExit):
            pass

    eugr_up = eugr_running()
    llama_up = llama_running()
    ds4_up = ds4_running()
    sparkinfer_up = sparkinfer_running()
    sglang_up = sglang_running()
    flashnext_up = flashnext_running()
    tensorfold_up = tensorfold_running()
    if not (
        eugr_up
        or llama_up
        or ds4_up
        or sparkinfer_up
        or sglang_up
        or flashnext_up
        or tensorfold_up
    ):
        return None

    for profile_id in switchable_profile_ids():
        recipe = load_recipe(profile_id)
        engine = recipe.get("engine")
        port = int(recipe.get("port") or 0)
        if engine == "eugr" and eugr_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "llamacpp" and llama_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "ds4" and ds4_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "sparkinfer" and sparkinfer_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "sglang" and sglang_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "flashnext" and flashnext_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}
        if engine == "tensorfold" and tensorfold_up:
            served = served_name_from_port(port) if port else None
            if served and served == recipe.get("served_name"):
                return {"profile": profile_id, "recipe": recipe, "state": None}

    pending = ctxmod.read_launch_overrides().get("profile")
    if isinstance(pending, str) and pending.strip():
        try:
            recipe = load_recipe(pending.strip())
            engine = recipe.get("engine")
            engine_up = (
                (engine == "eugr" and eugr_up)
                or (engine == "llamacpp" and llama_up)
                or (engine == "ds4" and ds4_up)
                or (engine == "sparkinfer" and sparkinfer_up)
                or (engine == "sglang" and sglang_up)
                or (engine == "flashnext" and flashnext_up)
                or (engine == "tensorfold" and tensorfold_up)
            )
            if _pending_launch_is_this_boot(recipe, engine_up):
                return {"profile": pending.strip(), "recipe": recipe, "state": None}
        except SystemExit:
            pass
    return None


def _kept_started_at(profile_id: str) -> str | None:
    """Keep the original launch clock when `up` rewrites the state file at ready."""
    if not STATE_FILE.is_file():
        return None
    try:
        prev = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(prev, dict) or prev.get("profile") != profile_id:
        return None
    started = prev.get("started_at")
    if isinstance(started, str) and loading_elapsed_s(started) is not None:
        return started
    return None


def _remember_started_at(profile_id: str | None, started_at: str | None) -> None:
    """Fill a blank launch clock. Never replace one that is already set.

    A status poll can delete inference-active.json in the gap before the
    container exists. Recreate it while that profile's switch is still running
    so the next poll still has a start clock.
    """
    if not profile_id or not isinstance(started_at, str) or not started_at:
        return
    if not STATE_FILE.is_file():
        if not _launch_pid_guards(str(profile_id)):
            return
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            STATE_FILE.write_text(
                json.dumps(
                    {"profile": profile_id, "started_at": started_at},
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            return
        return
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(state, dict) or state.get("profile") != profile_id:
        return
    current = state.get("started_at")
    if isinstance(current, str) and current:
        return
    state["started_at"] = started_at
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return


def write_state(profile_id: str) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    started_at = _kept_started_at(profile_id) or datetime.now(timezone.utc).isoformat()
    STATE_FILE.write_text(
        json.dumps(
            {
                "profile": profile_id,
                "started_at": started_at,
            },
            indent=2,
        )
        + "\n"
    )


def clear_state() -> None:
    STATE_FILE.unlink(missing_ok=True)


def run_script(script: Path, *args: str, env: dict[str, str] | None = None) -> None:
    if not script.is_file():
        raise SystemExit(f"missing script: {script}")
    merged = os.environ.copy()
    if env:
        merged.update(env)
    subprocess.run([str(script), *args], check=True, env=merged)


def cmd_list() -> int:
    active = detect_active_profile()
    active_id = active["profile"] if active else None
    print(
        f"{'PROFILE':<24} {'ENGINE':<10} {'TIER':<8} {'LIFE':<10} "
        f"{'PORT':<6} {'TOK/S':<8} ACTIVE"
    )
    print("-" * 78)
    for profile_id in list_recipe_ids():
        recipe = load_recipe(profile_id)
        mark = "*" if profile_id == active_id else ""
        bench = benchmark_for_profile(profile_id) or {}
        tok = bench.get("tok_s")
        tok_s = f"{tok:.0f}" if isinstance(tok, (int, float)) else "—"
        print(
            f"{profile_id:<24} "
            f"{recipe.get('engine', '?'):<10} "
            f"{recipe.get('tier', '?'):<8} "
            f"{recipe.get('lifecycle', '?'):<10} "
            f"{recipe.get('port', '?'):<6} "
            f"{tok_s:<8} {mark}"
        )
    return 0


def cmd_status() -> int:
    active = detect_active_profile()
    if not active:
        print("Active profile: none")
        eu = "up" if eugr_running() else "down"
        la = "up" if llama_running() else "down"
        d4 = "up" if ds4_running() else "down"
        si = "up" if sparkinfer_running() else "down"
        sg = "up" if sglang_running() else "down"
        fn = "up" if flashnext_running() else "down"
        tf = "up" if tensorfold_running() else "down"
        print(
            f"Engines: eugr {eu}, llama.cpp {la}, ds4 {d4}, sparkinfer {si}, "
            f"sglang {sg}, flashnext {fn}, tensorfold {tf}"
        )
        return 0

    recipe = active["recipe"]
    profile_id = active["profile"]
    lines = [
        f"Active profile: {profile_id}",
        f"  name:   {recipe.get('name', '')}",
        f"  engine: {recipe.get('engine', '')}",
        f"  tier:   {recipe.get('tier', '')}",
        f"  port:   {recipe.get('port', '')}",
        f"  model:  {recipe.get('served_name', '')}",
        f"  client: http://sparky:9000/v1  (use model=sparky for Grok etc.)",
    ]
    if active.get("state") and active["state"].get("started_at"):
        lines.append(f"  since:  {active['state']['started_at']}")
    lines.append("---")
    print("\n".join(lines), flush=True)
    engine = recipe.get("engine")
    if engine == "eugr":
        run_script(SPARK_EUGR, "status")
    elif engine == "ds4":
        run_script(SPARK_DS4, "status")
    elif engine == "sparkinfer":
        run_script(SPARK_SPARKINFER, "status")
    elif engine == "sglang":
        run_script(SPARK_SGLANG, "status")
    elif engine == "flashnext":
        run_script(SPARK_FLASHNEXT, "status")
    elif engine == "tensorfold":
        run_script(SPARK_TENSORFOLD, "status")
    else:
        run_script(SPARK_LLAMA, "status")
    return 0


def _tensorfold_down_env() -> dict[str, str]:
    """Stop the TensorFold container that is actually serving.

    The launcher defaults to the Qwen kit. A GLM (or other) recipe has its
    own container name, and `down` has to hear that name or the model stays up.
    """
    names = _docker_ps_names()
    ordered: list[str] = []
    if STATE_FILE.is_file():
        try:
            profile_id = json.loads(STATE_FILE.read_text()).get("profile")
        except (OSError, json.JSONDecodeError):
            profile_id = None
        if profile_id:
            ordered.append(str(profile_id))
    for profile_id in list_recipe_ids():
        if profile_id in ordered:
            continue
        try:
            recipe = load_recipe(profile_id)
        except SystemExit:
            continue
        if recipe.get("engine") != "tensorfold":
            continue
        block = recipe.get("tensorfold")
        container = block.get("container") if isinstance(block, dict) else None
        if container and str(container) in names:
            ordered.append(profile_id)
    for profile_id in ordered:
        try:
            recipe = load_recipe(profile_id)
        except SystemExit:
            continue
        if recipe.get("engine") != "tensorfold":
            continue
        return {"SPARK_TENSORFOLD_RECIPE": str(recipe_path(profile_id))}
    return {}


def cmd_down() -> int:
    errors = 0
    tensorfold_env = _tensorfold_down_env()
    for script, args in (
        (SPARK_EUGR, ("down",)),
        (SPARK_LLAMA, ("down",)),
        (SPARK_DS4, ("down",)),
        (SPARK_SPARKINFER, ("down",)),
        (SPARK_SGLANG, ("down",)),
        (SPARK_FLASHNEXT, ("down",)),
        (SPARK_TENSORFOLD, ("down",)),
    ):
        try:
            env = tensorfold_env if script == SPARK_TENSORFOLD and tensorfold_env else None
            run_script(script, *args, env=env)
        except subprocess.CalledProcessError:
            errors += 1
    clear_state()
    return errors


def cmd_up(
    profile_id: str,
    *,
    ctx: int | None = None,
    kv: str | None = None,
    preset: str | None = None,
) -> int:
    if profile_id not in switchable_profile_ids():
        raise SystemExit(
            f"profile {profile_id!r} is not switchable — production index or testing draft required"
        )

    recipe = load_recipe(profile_id)
    ctx_i, kv_s = ctxmod.resolve_launch_ctx_kv(recipe, ctx=ctx, kv=kv, preset=preset)
    explicit_launch = ctx is not None or kv is not None or preset is not None
    active = detect_active_profile()
    if (
        not explicit_launch
        and active
        and active["profile"] == profile_id
        and engine_ready(recipe)
    ):
        print(f"Already active: {profile_id}")
        return cmd_status()

    logf = _begin_cli_switch_log(profile_id)
    # Portal switches already record the child pid. A CLI `up` must too, or the
    # next status poll treats the launch as finished and deletes started_at.
    own_switch_pid = os.environ.get(SWITCH_LOG_CAPTURE_ENV) != "1"
    if own_switch_pid:
        SWITCH_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        SWITCH_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    old_out, old_err = sys.stdout, sys.stderr
    if logf is not None:
        sys.stdout = _TeeIO(old_out, logf)
        sys.stderr = _TeeIO(old_err, logf)
    try:
        print("Stopping current engines (if any)...")
        cmd_down()
        write_state(profile_id)

        path = str(recipe_path(profile_id))
        engine = recipe.get("engine")
        launch_env = ctxmod.prepare_launch(recipe, profile_id, ctx=ctx, kv=kv, preset=preset)
        print(f"Starting {profile_id} ({engine}) ctx={ctx_i} kv={kv_s}...")

        if engine == "eugr":
            env = {"SPARK_EUGR_RECIPE": launch_env.get("SPARK_EUGR_RECIPE", recipe.get("eugr_recipe", ""))}
            run_script(SPARK_EUGR, "up", env=env)
        elif engine == "llamacpp":
            env = {"SPARK_LLAMA_RECIPE": launch_env.get("SPARK_LLAMA_RECIPE", path)}
            run_script(SPARK_LLAMA, "up", env=env)
        elif engine == "ds4":
            env = {"SPARK_DS4_RECIPE": launch_env.get("SPARK_DS4_RECIPE", path)}
            run_script(SPARK_DS4, "up", env=env)
        elif engine == "sparkinfer":
            env = {"SPARK_SPARKINFER_RECIPE": launch_env.get("SPARK_SPARKINFER_RECIPE", path)}
            run_script(SPARK_SPARKINFER, "up", env=env)
        elif engine == "sglang":
            env = {"SPARK_SGLANG_RECIPE": launch_env.get("SPARK_SGLANG_RECIPE", path)}
            run_script(SPARK_SGLANG, "up", env=env)
        elif engine == "flashnext":
            env = {"SPARK_FLASHNEXT_RECIPE": launch_env.get("SPARK_FLASHNEXT_RECIPE", path)}
            run_script(SPARK_FLASHNEXT, "up", env=env)
        elif engine == "tensorfold":
            env = {"SPARK_TENSORFOLD_RECIPE": launch_env.get("SPARK_TENSORFOLD_RECIPE", path)}
            run_script(SPARK_TENSORFOLD, "up", env=env)
        else:
            raise SystemExit(f"unsupported engine: {engine!r}")

        write_state(profile_id)
        if engine_ready(recipe):
            started = None
            if STATE_FILE.is_file():
                try:
                    raw_state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                    if isinstance(raw_state, dict):
                        started = raw_state.get("started_at")
                except (OSError, json.JSONDecodeError):
                    started = None
            maybe_record_ready_load(
                profile_id,
                recipe,
                started if isinstance(started, str) else None,
                port=int(recipe.get("port") or 0) or None,
            )
        print(f"Profile {profile_id} started — run: spark-inference status")
        return 0
    finally:
        if own_switch_pid:
            try:
                current = SWITCH_PID_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                current = ""
            if current == str(os.getpid()):
                SWITCH_PID_FILE.unlink(missing_ok=True)
        if logf is not None:
            sys.stdout = old_out
            sys.stderr = old_err
            logf.close()


def validate_profile_id(profile_id: str) -> str | None:
    profile_id = profile_id.strip()
    if not profile_id or not PROFILE_ID_RE.match(profile_id):
        return None
    if profile_id not in switchable_profile_ids():
        return None
    if resolve_recipe_path(profile_id) is None:
        return None
    return profile_id


_BENCHMARKS_CACHE: tuple[float, dict[str, Any]] | None = None


def load_benchmarks() -> dict[str, Any]:
    global _BENCHMARKS_CACHE
    mtime = BENCHMARKS_FILE.stat().st_mtime if BENCHMARKS_FILE.is_file() else 0.0
    if _BENCHMARKS_CACHE is not None and _BENCHMARKS_CACHE[0] == mtime:
        return _BENCHMARKS_CACHE[1]
    if not BENCHMARKS_FILE.is_file():
        profiles: dict[str, Any] = {}
    else:
        data = load_yaml(BENCHMARKS_FILE)
        raw = data.get("profiles") or {}
        profiles = raw if isinstance(raw, dict) else {}
    _BENCHMARKS_CACHE = (mtime, profiles)
    return profiles


_PBM_CACHE: tuple[float, dict[str, Any]] | None = None


def load_pbm_profiles() -> dict[str, Any]:
    """profile_id → perfbench-metrics entry."""
    global _PBM_CACHE
    mtime = PBM_FILE.stat().st_mtime if PBM_FILE.is_file() else 0.0
    if _PBM_CACHE is not None and _PBM_CACHE[0] == mtime:
        return _PBM_CACHE[1]
    if not PBM_FILE.is_file():
        profiles: dict[str, Any] = {}
    else:
        data = load_yaml(PBM_FILE)
        raw = data.get("profiles") or {}
        profiles = raw if isinstance(raw, dict) else {}
    _PBM_CACHE = (mtime, profiles)
    return profiles


def pbm_display_tok_s(profile_id: str) -> float | None:
    entry = load_pbm_profiles().get(profile_id)
    if not isinstance(entry, dict):
        return None
    val = entry.get(f"tok_s_{PBM_DISPLAY_FILL}")
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def save_benchmarks(profiles: dict[str, Any]) -> None:
    BENCHMARKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    BENCHMARKS_FILE.write_text(
        yaml.safe_dump({"profiles": profiles}, sort_keys=False, default_flow_style=False)
    )


def benchmark_for_profile(profile_id: str) -> dict[str, Any] | None:
    entry = load_benchmarks().get(profile_id)
    return entry if isinstance(entry, dict) else None


def make_bench_run_id(measured_at: str) -> str:
    slug = re.sub(r"[^0-9TZ]", "", measured_at.replace("+00:00", "Z"))[:17]
    return f"{slug}-{uuid.uuid4().hex[:6]}"


def _chown_benchmark_history_if_root(path: Path) -> None:
    if os.geteuid() != 0:
        return
    try:
        import pwd

        pw = pwd.getpwnam(BENCHMARK_HISTORY_OWNER)
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass


def _ensure_benchmark_history_file() -> None:
    if BENCHMARK_HISTORY_FILE.is_file():
        _chown_benchmark_history_if_root(BENCHMARK_HISTORY_FILE)
        return
    BENCHMARK_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    if BENCHMARK_HISTORY_LEGACY.is_file():
        BENCHMARK_HISTORY_FILE.write_text(BENCHMARK_HISTORY_LEGACY.read_text())
        _chown_benchmark_history_if_root(BENCHMARK_HISTORY_FILE)


_BENCH_HISTORY_CACHE: tuple[float, dict[str, Any]] | None = None


def load_benchmark_history_store() -> dict[str, Any]:
    global _BENCH_HISTORY_CACHE
    _ensure_benchmark_history_file()
    ensure_benchmark_history_migrated()
    mtime = (
        BENCHMARK_HISTORY_FILE.stat().st_mtime
        if BENCHMARK_HISTORY_FILE.is_file()
        else 0.0
    )
    if _BENCH_HISTORY_CACHE is not None and _BENCH_HISTORY_CACHE[0] == mtime:
        return _BENCH_HISTORY_CACHE[1]
    if not BENCHMARK_HISTORY_FILE.is_file():
        store: dict[str, Any] = {"profiles": {}}
    else:
        data = load_yaml(BENCHMARK_HISTORY_FILE)
        profiles = data.get("profiles") or {}
        if not isinstance(profiles, dict):
            profiles = {}
        store = {"profiles": profiles, "_meta": data.get("_meta") or {}}
    _BENCH_HISTORY_CACHE = (mtime, store)
    return store


def save_benchmark_history_store(store: dict[str, Any]) -> None:
    BENCHMARK_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"_meta": store.get("_meta") or {}, "profiles": store.get("profiles") or {}}
    BENCHMARK_HISTORY_FILE.write_text(
        yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)
    )
    _chown_benchmark_history_if_root(BENCHMARK_HISTORY_FILE)


def ensure_benchmark_history_migrated() -> None:
    global _history_migrated
    if _history_migrated:
        return
    _history_migrated = True
    store = {"profiles": {}, "_meta": {}}
    if BENCHMARK_HISTORY_FILE.is_file():
        try:
            data = load_yaml(BENCHMARK_HISTORY_FILE)
            store["profiles"] = data.get("profiles") or {}
            store["_meta"] = data.get("_meta") or {}
            if not isinstance(store["profiles"], dict):
                store["profiles"] = {}
        except SystemExit:
            store["profiles"] = {}
    if store["_meta"].get("migrated_from_latest"):
        return
    latest = load_benchmarks()
    for profile_id, entry in latest.items():
        if not isinstance(entry, dict) or entry.get("tok_s") is None:
            continue
        prof = store["profiles"].setdefault(profile_id, {"runs": []})
        runs = prof.setdefault("runs", [])
        if runs:
            continue
        measured_at = str(entry.get("measured_at") or datetime.now(timezone.utc).isoformat())
        run = {
            "id": make_bench_run_id(measured_at),
            "measured_at": measured_at,
            "method": entry.get("method"),
            "engine": entry.get("engine"),
            "tok_s": entry.get("tok_s"),
            "source": "import",
            "note": "",
            "tags": [],
        }
        for key in (
            "completion_tokens",
            "prompt_tokens",
            "elapsed_s",
            "tok_s_min",
            "tok_s_max",
            "sessions",
            "turns_per_session",
            "run_tok_s",
        ):
            if entry.get(key) is not None:
                run[key] = entry[key]
        if entry.get("note"):
            run["system_note"] = entry["note"]
        runs.append(run)
        entry_copy = dict(entry)
        entry_copy["latest_run_id"] = run["id"]
        latest[profile_id] = entry_copy
    store["_meta"]["migrated_from_latest"] = datetime.now(timezone.utc).isoformat()
    save_benchmark_history_store(store)
    if latest:
        save_benchmarks(latest)


def bench_history_runs(profile_id: str) -> list[dict[str, Any]]:
    store = load_benchmark_history_store()
    prof = store["profiles"].get(profile_id) or {}
    runs = prof.get("runs") or []
    return [r for r in runs if isinstance(r, dict)]


def bench_history_count(profile_id: str) -> int:
    return len(bench_history_runs(profile_id))


def append_benchmark_history_run(
    profile_id: str,
    entry: dict[str, Any],
    *,
    system_note: str | None = None,
    source: str = "auto",
) -> dict[str, Any]:
    store = load_benchmark_history_store()
    prof = store["profiles"].setdefault(profile_id, {"runs": []})
    runs = prof.setdefault("runs", [])
    measured_at = str(entry.get("measured_at") or datetime.now(timezone.utc).isoformat())
    run: dict[str, Any] = {
        "id": make_bench_run_id(measured_at),
        "measured_at": measured_at,
        "method": entry.get("method"),
        "engine": entry.get("engine"),
        "tok_s": entry.get("tok_s"),
        "source": source,
        "note": "",
        "tags": [],
    }
    for key in (
        "completion_tokens",
        "prompt_tokens",
        "elapsed_s",
        "tok_s_min",
        "tok_s_max",
        "sessions",
        "turns_per_session",
        "run_tok_s",
        "bench_standard_version",
        "context_fill_target_tokens",
        "tool_roundtrip_ok",
    ):
        if entry.get(key) is not None:
            run[key] = entry[key]
    if system_note:
        run["system_note"] = system_note
    runs.append(run)
    save_benchmark_history_store(store)
    return run


def list_bench_history(
    profile_id: str, *, limit: int = 50
) -> list[dict[str, Any]]:
    runs = bench_history_runs(profile_id)
    runs_sorted = sorted(
        runs,
        key=lambda r: str(r.get("measured_at") or ""),
        reverse=True,
    )
    return runs_sorted[: max(1, min(limit, 200))]


def get_bench_history_run(profile_id: str, run_id: str) -> dict[str, Any] | None:
    for run in bench_history_runs(profile_id):
        if run.get("id") == run_id:
            return run
    return None


def update_bench_history_run(
    profile_id: str,
    run_id: str,
    *,
    note: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    store = load_benchmark_history_store()
    prof = store["profiles"].get(profile_id)
    if not prof:
        raise RuntimeError(f"no benchmark history for profile {profile_id}")
    runs = prof.get("runs") or []
    for run in runs:
        if run.get("id") != run_id:
            continue
        if note is not None:
            run["note"] = note
        if tags is not None:
            run["tags"] = tags
        run["updated_at"] = datetime.now(timezone.utc).isoformat()
        save_benchmark_history_store(store)
        return run
    raise RuntimeError(f"benchmark run not found: {run_id}")


def validate_history_profile(profile_id: str) -> str | None:
    profile_id = profile_id.strip()
    if not profile_id or not PROFILE_ID_RE.match(profile_id):
        return None
    if resolve_recipe_path(profile_id) is None:
        return None
    return profile_id


_MODEL_FAMILY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"qwen[\.\-_]?4|qwen4", re.I), "Qwen4"),
    (re.compile(r"qwen3[\.\-_]?coder[\.\-_]?next|qwen[\.\-_]?coder[\.\-_]?next", re.I), "Qwen3 Coder Next"),
    (re.compile(r"qwen3[\.\-_]?coder|qwen[\.\-_]?coder", re.I), "Qwen3 Coder"),
    (re.compile(r"qwen3[\.\-_]?6|qwen36|qwen3-6", re.I), "Qwen3.6"),
    (re.compile(r"qwen3[\.\-_]?5|qwen35", re.I), "Qwen3.5"),
    (re.compile(r"qwen3[\.\-_]?30|qwen3-30", re.I), "Qwen3 30B"),
    (re.compile(r"gemma[\.\-_]?4", re.I), "Gemma 4"),
    (re.compile(r"hermes[\.\-_]?4", re.I), "Hermes 4"),
    (re.compile(r"deepseek[\.\-_]?r1", re.I), "DeepSeek R1"),
    (re.compile(r"deepseek[\.\-_]?v4", re.I), "DeepSeek V4"),
    (re.compile(r"phi[\.\-_]?4", re.I), "Phi-4"),
    (re.compile(r"step[\.\-_]?3[\.\-_]?7", re.I), "Step 3.7"),
    (re.compile(r"nemotron[\.\-_]?3", re.I), "Nemotron 3"),
    (re.compile(r"minimax[\.\-_]?m2", re.I), "MiniMax M2"),
    (re.compile(r"gpt[\.\-_]?oss", re.I), "GPT-OSS"),
    (re.compile(r"glm[\.\-_]?4", re.I), "GLM 4"),
]


def _family_haystack(recipe: dict[str, Any]) -> str:
    parts = [
        recipe.get("name"),
        recipe.get("id"),
        recipe.get("inventory_path"),
        recipe.get("catalog_id"),
        recipe.get("served_name"),
    ]
    return " ".join(str(p) for p in parts if p).lower()


def infer_model_family(recipe: dict[str, Any]) -> str:
    explicit = str(recipe.get("model_family") or "").strip()
    if explicit:
        return explicit
    hay = _family_haystack(recipe)
    for pattern, label in _MODEL_FAMILY_RULES:
        if pattern.search(hay):
            return label
    inv = str(recipe.get("inventory_path") or recipe.get("catalog_id") or "").strip()
    slug = inv.split("/", 1)[1] if "/" in inv else (inv or str(recipe.get("id") or "Other"))
    return slug.replace("-", " ").replace("_", " ").title()


def recipe_max_num_seqs(recipe: dict[str, Any] | None) -> int | None:
    """Scheduler cap declared on the recipe. Known before /metrics exists."""
    if not isinstance(recipe, dict):
        return None
    for block_key in (
        "sglang",
        "flashnext",
        "tensorfold",
        "eugr",
        "llamacpp",
        "ds4",
        "sparkinfer",
    ):
        block = recipe.get(block_key)
        if not isinstance(block, dict):
            continue
        for key in ("max_num_seqs", "max_running", "max_running_requests", "parallel"):
            if block.get(key) is None:
                continue
            try:
                return int(block[key])
            except (TypeError, ValueError):
                continue
    for key in ("max_num_seqs", "max_running", "max_running_requests"):
        if recipe.get(key) is None:
            continue
        try:
            return int(recipe[key])
        except (TypeError, ValueError):
            continue
    return None


def recipe_public(
    recipe: dict[str, Any],
    *,
    benchmarks: dict[str, Any] | None = None,
    history_profiles: dict[str, Any] | None = None,
) -> dict[str, Any]:
    profile_id = recipe.get("id")
    if benchmarks is None:
        bench = benchmark_for_profile(profile_id) if profile_id else None
    else:
        entry = benchmarks.get(profile_id) if profile_id else None
        bench = entry if isinstance(entry, dict) else None
    out = {
        "id": profile_id,
        "name": recipe.get("name"),
        "engine": recipe.get("engine"),
        "tier": recipe.get("tier"),
        "port": recipe.get("port"),
        "served_name": recipe.get("served_name"),
        "inventory_path": recipe.get("inventory_path") or recipe.get("catalog_id"),
        "roi_profile": recipe.get("roi_profile") or "",
        "model_family": infer_model_family(recipe),
        "tags": recipe.get("tags") or [],
        "favorite": bool(recipe.get("favorite")),
        "notes": (recipe.get("notes") or "").strip(),
    }
    out["context"] = ctxmod.context_public(recipe)
    load_info = load_time_public(profile_id, recipe)
    if load_info:
        out["load"] = load_info
    spec = recipe.get("speculative")
    if isinstance(spec, dict) and spec:
        out["speculative"] = spec
    mtp = recipe.get("mtp")
    if isinstance(mtp, dict) and mtp:
        out["mtp"] = mtp
    mm = cookbook_multimodal(recipe)
    if mm:
        out["multimodal"] = mm
    pbm_tok = pbm_display_tok_s(profile_id) if profile_id else None
    if pbm_tok is not None:
        out["tok_s"] = pbm_tok
        out["tok_s_method"] = "perfbench-metrics"
        out["pbm_tok_s_4k"] = pbm_tok
        pbm_entry = load_pbm_profiles().get(profile_id) or {}
        if pbm_entry.get("measured_at"):
            out["tok_s_measured_at"] = pbm_entry.get("measured_at")
    elif bench and bench.get("tok_s") is not None and bench.get("method") in BENCH_METHODS:
        out["tok_s"] = bench.get("tok_s")
        out["tok_s_method"] = bench.get("method")
        out["tok_s_measured_at"] = bench.get("measured_at")
        if bench.get("latest_run_id"):
            out["latest_run_id"] = bench.get("latest_run_id")
        if profile_id:
            if history_profiles is not None:
                prof = history_profiles.get(profile_id) or {}
                runs = prof.get("runs") or []
                out["bench_run_count"] = len(runs) if isinstance(runs, list) else 0
            else:
                out["bench_run_count"] = bench_history_count(profile_id)
    if (
        bench
        and bench.get("latest_run_id")
        and "latest_run_id" not in out
        and bench.get("method") in BENCH_METHODS
    ):
        out["latest_run_id"] = bench.get("latest_run_id")
    if profile_id and "bench_run_count" not in out:
        if history_profiles is not None:
            prof = history_profiles.get(profile_id) or {}
            runs = prof.get("runs") or []
            out["bench_run_count"] = len(runs) if isinstance(runs, list) else 0
        else:
            out["bench_run_count"] = bench_history_count(profile_id)
    return out


def golden_inventory_for_profile(profile_id: str) -> str | None:
    """Golden-map key for this profile so sibling recipes do not clobber verify."""
    if not profile_id or not GOLDEN_FILE.is_file():
        return None
    data = load_yaml(GOLDEN_FILE)
    hits = [
        str(inv)
        for inv, prof in (data.get("golden") or {}).items()
        if str(prof) == profile_id
    ]
    if len(hits) == 1:
        return hits[0]
    return None


def record_benchmark(
    profile_id: str,
    recipe: dict[str, Any],
    tok_s: float,
    *,
    method: str,
    completion_tokens: int | None = None,
    prompt_tokens: int | None = None,
    elapsed_s: float | None = None,
    note: str | None = None,
    tok_s_min: float | None = None,
    tok_s_max: float | None = None,
    sessions: int | None = None,
    turns_per_session: int | None = None,
    run_tok_s: list[float] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    engine = recipe.get("engine")
    profiles = load_benchmarks()
    entry = {
        "tok_s": round(float(tok_s), 1),
        "engine": engine,
        "method": method,
        "measured_at": now,
    }
    if completion_tokens is not None:
        entry["completion_tokens"] = completion_tokens
    if prompt_tokens is not None:
        entry["prompt_tokens"] = prompt_tokens
    if elapsed_s is not None:
        entry["elapsed_s"] = round(elapsed_s, 2)
    if tok_s_min is not None:
        entry["tok_s_min"] = round(float(tok_s_min), 1)
    if tok_s_max is not None:
        entry["tok_s_max"] = round(float(tok_s_max), 1)
    if sessions is not None:
        entry["sessions"] = sessions
    if turns_per_session is not None:
        entry["turns_per_session"] = turns_per_session
    if run_tok_s:
        entry["run_tok_s"] = [round(float(v), 1) for v in run_tok_s]
    if note:
        entry["note"] = note
    for key, val in extra.items():
        if val is not None:
            entry[key] = val
    run = append_benchmark_history_run(
        profile_id, entry, system_note=note, source="auto"
    )
    entry["latest_run_id"] = run["id"]
    profiles[profile_id] = entry
    save_benchmarks(profiles)

    inv_path = (
        golden_inventory_for_profile(profile_id)
        or recipe.get("inventory_path")
        or recipe.get("catalog_id")
    )
    if inv_path:
        if VERIFY_FILE.is_file():
            store = load_yaml(VERIFY_FILE)
        else:
            store = {"models": {}}
        models = store.setdefault("models", {})
        model_entry = models.setdefault(str(inv_path), {})
        model_entry["tok_s"] = entry["tok_s"]
        model_entry["tok_s_engine"] = engine
        model_entry["tok_s_profile"] = profile_id
        model_entry["updated_at"] = now
        model_entry["spark_status"] = "works"
        if note:
            model_entry["note"] = note
        VERIFY_FILE.write_text(
            yaml.safe_dump(store, sort_keys=False, default_flow_style=False)
        )

    trigger_inventory_rebuild()
    return entry


BENCH_WARMUP_SESSIONS = 1
BENCH_MEASURED_SESSIONS = 3
BENCH_TURNS_PER_SESSION = 3
BENCH_MAX_TOKENS = 256
BENCH_MIN_COMPLETION_TOKENS = 48
BENCH_TEMPERATURE = 0.0
BENCH_SYSTEM = (
    "You are a helpful assistant running a throughput benchmark. "
    "Follow instructions precisely and write substantive responses."
)
BENCH_USER_TURNS = [
    (
        "Task: design a small REST API for a model inventory service. "
        "Reply with exactly 8 numbered bullets; each bullet must be one full sentence."
    ),
    (
        "Expand bullets 3 and 4 into Python pseudocode with comments. "
        "Include at least 20 lines of code total."
    ),
    (
        "List 6 edge cases this API must handle and one pytest idea for each. "
        "Use a numbered list with two sentences per item."
    ),
]


def _chat_completion(
    port: int,
    model: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int,
    min_tokens: int,
    timeout: float = 180.0,
    engine: str | None = None,
) -> tuple[dict[str, Any], float]:
    req_body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "min_tokens": min_tokens,
        "temperature": BENCH_TEMPERATURE,
    }
    if (engine or "").strip().lower() == "ds4":
        req_body["thinking"] = {"type": "disabled"}
    if (engine or "").strip().lower() == "sparkinfer":
        req_body["chat_template_kwargs"] = {"thinking": False, "reasoning_effort": "low"}
    body = json.dumps(req_body).encode()
    req = Request(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    start = time.perf_counter()
    with urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode())
    elapsed = time.perf_counter() - start
    return payload, elapsed


def _completion_tokens(payload: dict[str, Any]) -> int:
    usage = payload.get("usage") or {}
    completion_tokens = usage.get("completion_tokens")
    if completion_tokens is not None:
        return int(completion_tokens)
    choice = (payload.get("choices") or [{}])[0]
    text = choice.get("message", {}).get("content") or choice.get("text") or ""
    return max(1, len(text.split()))


def _assistant_text(payload: dict[str, Any]) -> str:
    choice = (payload.get("choices") or [{}])[0]
    return (choice.get("message", {}).get("content") or choice.get("text") or "").strip()


def _bench_agent_session(
    port: int,
    model: str,
    turn_prompts: list[str],
    *,
    engine: str | None = None,
) -> tuple[int, int, float]:
    messages: list[dict[str, str]] = [{"role": "system", "content": BENCH_SYSTEM}]
    total_completion = 0
    total_prompt = 0
    total_elapsed = 0.0

    for user_text in turn_prompts:
        messages.append({"role": "user", "content": user_text})
        payload, elapsed = _chat_completion(
            port,
            model,
            messages,
            max_tokens=BENCH_MAX_TOKENS,
            min_tokens=BENCH_MIN_COMPLETION_TOKENS,
            engine=engine,
        )
        completion_tokens = _completion_tokens(payload)
        if completion_tokens < BENCH_MIN_COMPLETION_TOKENS:
            retry_text = user_text + " Write a longer, more detailed response."
            payload, retry_elapsed = _chat_completion(
                port,
                model,
                messages[:-1] + [{"role": "user", "content": retry_text}],
                max_tokens=BENCH_MAX_TOKENS,
                min_tokens=BENCH_MIN_COMPLETION_TOKENS,
                engine=engine,
            )
            elapsed += retry_elapsed
            completion_tokens = _completion_tokens(payload)
        if completion_tokens < BENCH_MIN_COMPLETION_TOKENS:
            raise RuntimeError(
                f"benchmark turn too short ({completion_tokens} tok) — model stopped early"
            )

        usage = payload.get("usage") or {}
        total_completion += completion_tokens
        total_prompt += int(usage.get("prompt_tokens") or 0)
        total_elapsed += elapsed
        messages.append({"role": "assistant", "content": _assistant_text(payload)})

    return total_completion, total_prompt, total_elapsed


def run_benchmark(
    *,
    warmup_sessions: int = BENCH_WARMUP_SESSIONS,
    measured_sessions: int = BENCH_MEASURED_SESSIONS,
    turns_per_session: int = BENCH_TURNS_PER_SESSION,
) -> dict[str, Any]:
    active = detect_active_profile()
    if not active:
        raise RuntimeError("no active profile")
    recipe = active["recipe"]
    profile_id = active["profile"]
    if not engine_ready(recipe):
        raise RuntimeError("active profile not ready — wait for /v1/models")

    port = int(recipe.get("port") or 0)
    served = recipe.get("served_name")
    turn_prompts = BENCH_USER_TURNS[:turns_per_session]
    if len(turn_prompts) < turns_per_session:
        raise RuntimeError("benchmark turn prompts misconfigured")

    engine = recipe.get("engine")
    for _ in range(warmup_sessions):
        _bench_agent_session(port, served, turn_prompts, engine=engine)

    run_rates: list[float] = []
    total_completion = 0
    total_prompt = 0
    total_elapsed = 0.0
    for _ in range(measured_sessions):
        completion_tokens, prompt_tokens, elapsed = _bench_agent_session(
            port, served, turn_prompts, engine=engine
        )
        if elapsed <= 0:
            raise RuntimeError("benchmark elapsed time was zero")
        run_rates.append(completion_tokens / elapsed)
        total_completion += completion_tokens
        total_prompt += prompt_tokens
        total_elapsed += elapsed

    tok_s = sum(run_rates) / len(run_rates)
    bench = record_benchmark(
        profile_id,
        recipe,
        tok_s,
        method="bench-agent",
        completion_tokens=total_completion,
        prompt_tokens=total_prompt,
        elapsed_s=total_elapsed,
        tok_s_min=min(run_rates),
        tok_s_max=max(run_rates),
        sessions=measured_sessions,
        turns_per_session=turns_per_session,
        run_tok_s=run_rates,
        note=(
            f"agent bench avg {tok_s:.1f} tok/s over {measured_sessions} sessions "
            f"× {turns_per_session} turns ({total_completion} tok in {total_elapsed:.1f}s)"
        ),
    )
    return {
        "profile": profile_id,
        "served_name": served,
        "tok_s": bench["tok_s"],
        "tok_s_min": bench.get("tok_s_min"),
        "tok_s_max": bench.get("tok_s_max"),
        "run_tok_s": run_rates,
        "sessions": measured_sessions,
        "turns_per_session": turns_per_session,
        "completion_tokens": total_completion,
        "prompt_tokens": total_prompt,
        "elapsed_s": round(total_elapsed, 2),
        "benchmark": bench,
    }


def engine_ready(recipe: dict[str, Any]) -> bool:
    port = int(recipe.get("port") or 0)
    if not port:
        return False
    served = served_name_from_port(port)
    return served == recipe.get("served_name")


def _pid_alive_not_zombie(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except OSError:
        return False
    return state != "Z"


def read_pid_file(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        pid = int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        path.unlink(missing_ok=True)
        return None
    return pid


def tail_log(path: Path, lines: int = 12) -> list[str]:
    if not path.is_file():
        return []
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-lines:]


class _TeeIO:
    def __init__(self, *streams: Any) -> None:
        self.streams = streams

    def write(self, data: str) -> int:
        for stream in self.streams:
            try:
                stream.write(data)
                stream.flush()
            except OSError:
                pass
        return len(data)

    def flush(self) -> None:
        for stream in self.streams:
            try:
                stream.flush()
            except OSError:
                pass


def _begin_cli_switch_log(profile_id: str) -> Any:
    """Truncate the shared switch log for a CLI `up` (portal jobs already capture stdout)."""
    if os.environ.get(SWITCH_LOG_CAPTURE_ENV) == "1":
        return None
    SWITCH_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _write_switch_meta(profile_id)
    logf = SWITCH_LOG_FILE.open("w", encoding="utf-8")
    logf.write(f"==> switch to {profile_id} {datetime.now(timezone.utc).isoformat()}\n")
    logf.flush()
    return logf


def tail_docker_logs(container: str, lines: int) -> list[str]:
    try:
        out = subprocess.check_output(
            ["docker", "logs", "--tail", str(max(1, int(lines))), container],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=2.0,
        )
    except FileNotFoundError:
        return []
    except subprocess.TimeoutExpired:
        return ["(docker logs timed out)"]
    except subprocess.CalledProcessError as exc:
        text = (exc.output or "").strip()
        if "No such container" in text:
            return []
        return [text] if text else []
    return out.splitlines()[-lines:]


def tail_eugr_engine_log(lines: int) -> tuple[str, list[str]]:
    try:
        names = subprocess.check_output(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            text=True,
            timeout=1.5,
        ).splitlines()
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        names = []
    for name in EUGR_LOG_CONTAINERS:
        if name in names:
            return name, tail_docker_logs(name, lines)
    return "vllm_node", []


def _read_switch_meta() -> dict[str, Any]:
    if not SWITCH_META_FILE.is_file():
        return {}
    try:
        data = json.loads(SWITCH_META_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_switch_meta(profile_id: str) -> None:
    SWITCH_META_FILE.parent.mkdir(parents=True, exist_ok=True)
    SWITCH_META_FILE.write_text(
        json.dumps(
            {
                "profile": profile_id,
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )


def _clear_switch_meta() -> None:
    SWITCH_META_FILE.unlink(missing_ok=True)


def _switch_target_profile() -> str | None:
    profile_id = _read_switch_meta().get("profile")
    if isinstance(profile_id, str) and profile_id.strip():
        return profile_id.strip()
    if not SWITCH_LOG_FILE.is_file():
        return None
    try:
        for line in SWITCH_LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[:5]:
            match = SWITCH_LOG_PROFILE_RE.match(line.strip())
            if match:
                return match.group(1)
    except OSError:
        return None
    return None


def active_switch_job() -> dict[str, Any]:
    pid = read_pid_file(SWITCH_PID_FILE)
    if pid and not _pid_alive_not_zombie(pid):
        SWITCH_PID_FILE.unlink(missing_ok=True)
        meta = _read_switch_meta()
        target = meta.get("profile") if isinstance(meta.get("profile"), str) else None
        if target:
            active = detect_active_profile()
            if active and active.get("profile") == target and engine_ready(active.get("recipe", {})):
                _clear_switch_meta()
        pid = None
    if not pid:
        SWITCH_PID_FILE.unlink(missing_ok=True)
        if not read_pid_file(SWITCH_PID_FILE):
            pass
        if not SWITCH_PID_FILE.is_file():
            _clear_switch_meta()
        return {"running": False}
    job: dict[str, Any] = {
        "running": True,
        "pid": pid,
        "log": SWITCH_LOG_FILE.name,
        "log_tail": tail_log(SWITCH_LOG_FILE),
    }
    meta = _read_switch_meta()
    profile_id = meta.get("profile") or _switch_target_profile()
    if isinstance(profile_id, str) and profile_id.strip():
        job["profile"] = profile_id.strip()
    if isinstance(meta.get("started_at"), str):
        job["started_at"] = meta["started_at"]
    return job


def _read_bench_result() -> dict[str, Any] | None:
    if not BENCH_RESULT_FILE.is_file():
        return None
    try:
        data = json.loads(BENCH_RESULT_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_bench_result(payload: dict[str, Any]) -> None:
    BENCH_RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    BENCH_RESULT_FILE.write_text(json.dumps(payload), encoding="utf-8")


def active_bench_job() -> dict[str, Any]:
    pid = read_pid_file(BENCH_PID_FILE)
    if pid:
        return {"running": True, "pid": pid}
    BENCH_PID_FILE.unlink(missing_ok=True)
    result = _read_bench_result()
    if not result:
        return {"running": False}
    out: dict[str, Any] = {"running": False, "result": result}
    if not result.get("ok", True):
        out["error"] = result.get("error") or "benchmark failed"
    return out


def start_bench_job() -> tuple[bool, str, dict[str, Any]]:
    if active_switch_job().get("running"):
        return False, "profile switch in progress", active_switch_job()

    job = active_bench_job()
    if job.get("running"):
        return False, "benchmark already running", job

    active = detect_active_profile()
    if not active:
        return False, "no active profile", {}
    if not engine_ready(active["recipe"]):
        return False, "active profile not ready — wait for /v1/models", {}

    BENCH_RESULT_FILE.unlink(missing_ok=True)
    BENCH_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "spark-inference.py"), "bench", "--write-result"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    BENCH_PID_FILE.write_text(str(proc.pid))
    _invalidate_status_cache()
    return True, "started", {"running": True, "pid": proc.pid}




def resolve_log_recipe() -> dict[str, Any] | None:
    """Recipe whose engine log the portal should tail (active or in-flight switch)."""
    active = detect_active_profile()
    if active:
        return active["recipe"]

    switch_job = active_switch_job()
    profile_id = switch_job.get("profile") if switch_job.get("running") else None
    if not profile_id:
        profile_id = _read_switch_meta().get("profile")
    if isinstance(profile_id, str) and profile_id.strip():
        try:
            return load_recipe(profile_id.strip())
        except SystemExit:
            return None
    return None


def api_inference_logs(lines: int = 30) -> dict[str, Any]:
    switch_job = active_switch_job()
    recipe = resolve_log_recipe()
    engine = (recipe or {}).get("engine")
    sections: list[dict[str, Any]] = []
    if switch_job.get("running"):
        sections.append(
            {
                "file": SWITCH_LOG_FILE.name,
                "lines": tail_log(SWITCH_LOG_FILE, min(lines, 24)),
                "kind": "switch",
            }
        )
    if engine == "eugr":
        label, eng_lines = tail_eugr_engine_log(lines)
        sections.append(
            {
                "file": label,
                "lines": eng_lines,
                "kind": "engine",
                "engine": "eugr",
            }
        )
        return {
            "ok": True,
            "file": label,
            "engine": "eugr",
            "lines": eng_lines,
            "sections": sections,
            "switch": switch_job,
        }
    engine_path = engine_log_file(recipe)
    sections.append(
        {
            "file": engine_path.name,
            "lines": tail_log(engine_path, lines),
            "kind": "engine",
            "engine": engine,
        }
    )
    return {
        "ok": True,
        "file": engine_path.name,
        "engine": engine,
        "lines": tail_log(engine_path, lines),
        "sections": sections,
        "switch": switch_job,
    }

def engine_log_file(recipe: dict[str, Any] | None) -> Path:
    if not recipe:
        if active_switch_job().get("running"):
            return SWITCH_LOG_FILE
        return LOG_DIR / "llama-server.log"
    engine = recipe.get("engine")
    if engine == "eugr":
        return Path("vllm_node")
    if engine == "ds4":
        return LOG_DIR / "ds4-server.log"
    if engine == "sparkinfer":
        return LOG_DIR / "sparkinfer.log"
    if engine == "sglang":
        return LOG_DIR / "sglang.log"
    if engine == "flashnext":
        return LOG_DIR / "flashnext.log"
    if engine == "tensorfold":
        return LOG_DIR / "tensorfold.log"
    return LOG_DIR / "llama-server.log"


def api_profiles(
    active_id: str | None = None,
    *,
    benchmarks: dict[str, Any] | None = None,
    history_profiles: dict[str, Any] | None = None,
    eugr_up: bool | None = None,
    llama_up: bool | None = None,
    ds4_up: bool | None = None,
    sparkinfer_up: bool | None = None,
    sglang_up: bool | None = None,
    flashnext_up: bool | None = None,
    tensorfold_up: bool | None = None,
) -> list[dict[str, Any]]:
    if benchmarks is None:
        benchmarks = load_benchmarks()
    if history_profiles is None:
        history_profiles = load_benchmark_history_store().get("profiles") or {}
    if eugr_up is None:
        eugr_up = eugr_running()
    if llama_up is None:
        llama_up = llama_running()
    if ds4_up is None:
        ds4_up = ds4_running()
    if sparkinfer_up is None:
        sparkinfer_up = sparkinfer_running()
    if sglang_up is None:
        sglang_up = sglang_running()
    if flashnext_up is None:
        flashnext_up = flashnext_running()
    if tensorfold_up is None:
        tensorfold_up = tensorfold_running()
    profiles = []
    production = set(enabled_profiles())
    switchable = switchable_profile_ids()
    for profile_id in list_recipe_ids():
        recipe = load_recipe(profile_id)
        item = recipe_public(
            recipe,
            benchmarks=benchmarks,
            history_profiles=history_profiles,
        )
        item["lifecycle"] = recipe.get("lifecycle")
        item["enabled"] = profile_id in production
        item["switchable"] = profile_id in switchable
        item["active"] = profile_id == active_id
        if active_id == profile_id:
            item["ready"] = engine_ready(recipe)
            item["starting"] = not item["ready"] and (
                (recipe.get("engine") == "llamacpp" and llama_up)
                or (recipe.get("engine") == "eugr" and eugr_up)
                or (recipe.get("engine") == "ds4" and ds4_up)
                or (recipe.get("engine") == "sparkinfer" and sparkinfer_up)
                or (recipe.get("engine") == "sglang" and sglang_up)
                or (recipe.get("engine") == "flashnext" and flashnext_up)
                or (recipe.get("engine") == "tensorfold" and tensorfold_up)
            )
        else:
            item["ready"] = False
            item["starting"] = False
        profiles.append(item)
    return profiles


LOADING_PHASE_COPY: dict[str, tuple[str, str]] = {
    "switch": ("Switching", "Stopping previous engine and launching new profile"),
    "waiting": ("Waiting for engine", "Profile selected — engine not up yet"),
    "starting": (
        "Engine starting",
        "Engine up · API not ready yet (weights, compile, warmup)",
    ),
}

TIER_EXPECT_HINTS: dict[tuple[str, str], tuple[int, int, str]] = {
    ("heavy", "eugr"): (
        300,
        720,
        "Heavy vLLM profiles (eugr build) on Spark often take 5–12 min (weights, compile, warmup).",
    ),
    ("heavy", "llamacpp"): (120, 360, "Large GGUF loads on Spark often take 2–6 min."),
    ("heavy", "ds4"): (180, 900, "DwarfStar (ds4) 81GB GGUF load on Spark often takes 3–15 min."),
    ("heavy", "sglang"): (
        300,
        900,
        "SGLang DFlash2 on Spark often takes 5–15 min (image, graphs, warmup).",
    ),
    ("heavy", "flashnext"): (
        600,
        1200,
        "Flash-Next first boot often takes 11–20 min (PLE pack ~27 GiB, graphs, warmup).",
    ),
    ("heavy", "tensorfold"): (
        600,
        1800,
        "TensorFold Zig first boot often takes 10–30 min (INT4-AR load ~122 GiB, image pull, warmup).",
    ),
    ("fast", "eugr"): (30, 120, "Fast vLLM profiles (eugr build) usually ready within 30s–2 min."),
    ("fast", "llamacpp"): (15, 90, "Fast GGUF profiles usually ready within 15s–90s."),
}

DEFAULT_TIER_EXPECT = (60, 300, "First ready can take a few minutes depending on model size.")

LOAD_SAMPLE_MIN_S = 8
# Two hours covers a cold Flash-Next / TensorFold boot (weights, autotune,
# CUDA graphs). Longer than this is a stale state file, not a load.
LOAD_SAMPLE_MAX_S = 7200
LOAD_SAMPLES_KEEP = 8
_LOAD_TIMES_LOCK = threading.Lock()
_LOAD_TIMES_CACHE: dict[str, Any] = {"mtime": None, "data": None}
_SGLANG_SEED_AT: dict[str, float] = {}


def loading_elapsed_s(started_at: str | None) -> int | None:
    if not started_at:
        return None
    try:
        ts = datetime.fromisoformat(started_at)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))
    except (TypeError, ValueError):
        return None


def _median_int(values: list[int]) -> int:
    xs = sorted(values)
    return int(xs[len(xs) // 2])


def _read_load_times() -> dict[str, Any]:
    try:
        mtime = LOAD_TIMES_FILE.stat().st_mtime
    except OSError:
        return {"profiles": {}}
    cached = _LOAD_TIMES_CACHE
    if cached.get("mtime") == mtime and isinstance(cached.get("data"), dict):
        return cached["data"]
    try:
        data = json.loads(LOAD_TIMES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        data = {"profiles": {}}
    if not isinstance(data, dict):
        data = {"profiles": {}}
    data.setdefault("profiles", {})
    _LOAD_TIMES_CACHE["mtime"] = mtime
    _LOAD_TIMES_CACHE["data"] = data
    return data


def _write_load_times(data: dict[str, Any]) -> None:
    LOAD_TIMES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOAD_TIMES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(LOAD_TIMES_FILE)
    try:
        _LOAD_TIMES_CACHE["mtime"] = LOAD_TIMES_FILE.stat().st_mtime
    except OSError:
        _LOAD_TIMES_CACHE["mtime"] = None
    _LOAD_TIMES_CACHE["data"] = data


def observed_load(profile_id: str | None) -> dict[str, Any] | None:
    if not profile_id:
        return None
    entry = (_read_load_times().get("profiles") or {}).get(profile_id)
    if not isinstance(entry, dict):
        return None
    samples: list[int] = []
    for raw in entry.get("samples") or []:
        try:
            samples.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not samples:
        try:
            last = int(entry.get("last_s"))
        except (TypeError, ValueError):
            return None
        samples = [last]
    last = int(entry.get("last_s") or samples[-1])
    typical = int(entry.get("typical_s") or _median_int(samples))
    return {
        "last_s": last,
        "typical_s": typical,
        "n": len(samples),
        "source": str(entry.get("source") or "observed"),
    }


def record_load_time(
    profile_id: str,
    *,
    elapsed_s: int,
    boot_id: str,
    source: str = "observed",
) -> None:
    if not profile_id or elapsed_s < LOAD_SAMPLE_MIN_S or elapsed_s > LOAD_SAMPLE_MAX_S:
        return
    with _LOAD_TIMES_LOCK:
        data = _read_load_times()
        profiles = data.setdefault("profiles", {})
        entry = profiles.get(profile_id) if isinstance(profiles.get(profile_id), dict) else {}
        if entry.get("boot_id") == boot_id:
            return
        samples = []
        for raw in entry.get("samples") or []:
            try:
                samples.append(int(raw))
            except (TypeError, ValueError):
                continue
        samples.append(int(elapsed_s))
        samples = samples[-LOAD_SAMPLES_KEEP:]
        profiles[profile_id] = {
            "last_s": int(elapsed_s),
            "typical_s": _median_int(samples),
            "samples": samples,
            "boot_id": boot_id,
            "source": source,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _write_load_times(data)


def _sglang_server_info(port: int) -> dict[str, Any] | None:
    try:
        req = Request(
            f"http://127.0.0.1:{int(port)}/get_server_info",
            headers={"Accept": "application/json"},
        )
        with urlopen(req, timeout=0.8) as resp:
            info = json.loads(resp.read().decode())
    except (URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return None
    return info if isinstance(info, dict) else None


def _sglang_startup_s(port: int) -> int | None:
    info = _sglang_server_info(port)
    if not info:
        return None
    st = info.get("startup_time")
    if not isinstance(st, dict):
        return None
    for key in ("tokenizer_e2e", "scheduler_e2e"):
        try:
            val = float(st.get(key))
        except (TypeError, ValueError):
            continue
        if LOAD_SAMPLE_MIN_S <= val <= LOAD_SAMPLE_MAX_S:
            return int(round(val))
    return None


def _mm_caps_from_block(block: dict[str, Any]) -> dict[str, Any]:
    caps: dict[str, Any] = {}
    px = block.get("image_max_pixels")
    if px is not None:
        try:
            caps["image_max_pixels"] = int(px)
        except (TypeError, ValueError):
            pass
    per = block.get("mm_per_request") if isinstance(block.get("mm_per_request"), dict) else {}
    if per.get("image") is not None:
        try:
            caps["image_per_request"] = int(per["image"])
        except (TypeError, ValueError):
            pass
    if per.get("video") is not None:
        try:
            caps["video_per_request"] = int(per["video"])
        except (TypeError, ValueError):
            pass
    return caps


def cookbook_multimodal(recipe: dict[str, Any] | None) -> dict[str, Any] | None:
    """Intended modalities from the recipe. Not proof the tower is in VRAM."""
    if not recipe:
        return None
    engine = str(recipe.get("engine") or "")
    tags = {str(t).lower() for t in (recipe.get("tags") or [])}
    sg = recipe.get("sglang") if isinstance(recipe.get("sglang"), dict) else {}
    fn = recipe.get("flashnext") if isinstance(recipe.get("flashnext"), dict) else {}
    if engine == "sglang":
        caps = _mm_caps_from_block(sg)
        if sg.get("language_only") is True:
            return {"vision": False}
        if sg.get("language_only") is False or "vision" in tags:
            return {"vision": True, **caps}
        return None
    if engine == "flashnext":
        caps = _mm_caps_from_block(fn)
        # An explicit vision flag wins. Ablit is a language o_proj splice and
        # does not by itself unload the tower.
        if fn.get("vision") is False:
            return {"vision": False}
        if fn.get("vision") is True:
            return {"vision": True, **caps}
        if fn.get("ablit") is True:
            return {"vision": False}
        if fn.get("ablit") is False or "vision" in tags:
            return {"vision": True, **caps}
        return None
    if engine == "tensorfold":
        tf = recipe.get("tensorfold") if isinstance(recipe.get("tensorfold"), dict) else {}
        if tf.get("vision") is False:
            return {"vision": False}
        if tf.get("vision") is True or "vision" in tags:
            return {"vision": True, "image_per_request": 50, "video_per_request": 4}
        return None
    if "vision" in tags:
        return {"vision": True}
    return None


def _mm_from_sglang_info(info: dict[str, Any]) -> dict[str, Any] | None:
    language_only = info.get("language_only")
    if language_only is True:
        return {"vision": False}
    if language_only is not False:
        return None
    out: dict[str, Any] = {"vision": True}
    cfg = info.get("mm_process_config") if isinstance(info.get("mm_process_config"), dict) else {}
    img_cfg = cfg.get("image") if isinstance(cfg.get("image"), dict) else {}
    px = img_cfg.get("max_pixels")
    if px is not None:
        try:
            out["image_max_pixels"] = int(px)
        except (TypeError, ValueError):
            pass
    limit = info.get("limit_mm_data_per_request")
    if isinstance(limit, dict):
        if limit.get("image") is not None:
            try:
                out["image_per_request"] = int(limit["image"])
            except (TypeError, ValueError):
                pass
        if limit.get("video") is not None:
            try:
                out["video_per_request"] = int(limit["video"])
            except (TypeError, ValueError):
                pass
    return out


_MM_CACHE: tuple[float, str, dict[str, Any] | None] = (0.0, "", None)


def live_multimodal(recipe: dict[str, Any] | None, *, ready: bool, port: int | None) -> dict[str, Any] | None:
    """What this serve actually loaded. Cookbook tags are not live (vision can sit on disk)."""
    global _MM_CACHE
    book = cookbook_multimodal(recipe)
    if not ready or not recipe:
        return book
    engine = str(recipe.get("engine") or "")
    if engine != "sglang":
        # flashnext / eugr: no live /get_server_info probe. Cookbook is the serve intent.
        return book
    port_i = int(port or recipe.get("port") or 8000)
    key = f"{recipe.get('id')}:{port_i}"
    now = time.time()
    cached_at, cached_key, cached_val = _MM_CACHE
    if cached_key == key and now - cached_at < 15:
        return cached_val
    info = _sglang_server_info(port_i)
    live = _mm_from_sglang_info(info) if info else None
    if live and book:
        out = {**book, **live}
    else:
        out = live or book
    _MM_CACHE = (now, key, out)
    return out


def recipe_runtime_container(recipe: dict[str, Any] | None) -> str | None:
    if not recipe:
        return None
    engine = str(recipe.get("engine") or "")
    defaults = {
        "flashnext": ("flashnext", "vllm-fn-tp1"),
        "tensorfold": ("tensorfold", "qwen38-flash-next-tf"),
    }
    spec = defaults.get(engine)
    if spec is None:
        return None
    block_name, default = spec
    block = recipe.get(block_name)
    if isinstance(block, dict) and block.get("container"):
        return str(block["container"])
    return default


def _normalize_docker_started(raw: str) -> str | None:
    text = raw.strip()
    if not text or text.startswith("0001-"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if "." in text:
        head, rest = text.split(".", 1)
        tz_at = max(rest.rfind("+"), rest.rfind("-"))
        if tz_at > 0:
            frac, tz = rest[:tz_at], rest[tz_at:]
        else:
            frac, tz = rest, ""
        digits = "".join(ch for ch in frac if ch.isdigit())
        text = f"{head}.{(digits + '000000')[:6]}{tz}"
    if loading_elapsed_s(text) is None:
        return None
    return text


_CONTAINER_START_CACHE: dict[str, tuple[float, str | None]] = {}


def container_started_at(name: str) -> str | None:
    now = time.time()
    cached = _CONTAINER_START_CACHE.get(name)
    if cached and now - cached[0] < 5:
        return cached[1]
    started: str | None = None
    try:
        raw = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.StartedAt}}", name],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raw = ""
    if raw:
        started = _normalize_docker_started(raw)
    _CONTAINER_START_CACHE[name] = (now, started)
    return started


def load_clock(recipe: dict[str, Any] | None, state_started_at: str | None) -> str | None:
    """Launch clock for the load meter and the ready-time sample.

    `up` rewrites inference-active.json when the launcher returns. If an earlier
    poll deleted the file, that rewrite stamps "now" and the sample collapses
    to a few seconds. A running container's StartedAt is the real boot. Use it
    when the state clock is missing or was clearly rewritten at the end.
    """
    if isinstance(state_started_at, str) and loading_elapsed_s(state_started_at) is None:
        state_started_at = None
    name = recipe_runtime_container(recipe)
    container_at: str | None = None
    if name and name in _docker_ps_names():
        container_at = container_started_at(name)
    if not container_at:
        return state_started_at
    if not state_started_at:
        return container_at
    state_elapsed = loading_elapsed_s(state_started_at)
    cont_elapsed = loading_elapsed_s(container_at)
    if state_elapsed is None or cont_elapsed is None:
        return state_started_at
    # A clock rewritten at ready is only a few seconds old while the container
    # has been up for the whole load. A healthy state file is at or before
    # the container start, so its elapsed is not shorter.
    if (
        state_elapsed <= 120
        and state_elapsed + LOAD_SAMPLE_MIN_S <= cont_elapsed <= LOAD_SAMPLE_MAX_S
    ):
        return container_at
    return state_started_at


def maybe_record_ready_load(
    profile_id: str | None,
    recipe: dict[str, Any] | None,
    started_at: str | None,
    *,
    port: int | None = None,
) -> None:
    """Record wall-clock ready time once per boot; seed SGLang from engine startup_time."""
    if not profile_id:
        return
    started_at = load_clock(recipe, started_at)
    elapsed = loading_elapsed_s(started_at)
    if elapsed is not None and LOAD_SAMPLE_MIN_S <= elapsed <= LOAD_SAMPLE_MAX_S:
        record_load_time(profile_id, elapsed_s=elapsed, boot_id=str(started_at), source="observed")
        return
    if observed_load(profile_id):
        return
    engine = str((recipe or {}).get("engine") or "")
    if engine != "sglang":
        return
    now = time.time()
    if now - _SGLANG_SEED_AT.get(profile_id, 0) < 60:
        return
    _SGLANG_SEED_AT[profile_id] = now
    seed = _sglang_startup_s(int(port or (recipe or {}).get("port") or 8000))
    if seed is None:
        return
    record_load_time(profile_id, elapsed_s=seed, boot_id=f"seed:sglang:{seed}", source="engine")


def tier_expect(tier: str | None, engine: str | None) -> dict[str, Any]:
    tier_key = (tier or "fast").strip().lower()
    engine_key = (engine or "eugr").strip().lower()
    min_s, max_s, hint = TIER_EXPECT_HINTS.get(
        (tier_key, engine_key),
        DEFAULT_TIER_EXPECT,
    )
    return {
        "tier": tier_key,
        "typical_min_s": min_s,
        "typical_max_s": max_s,
        "hint": hint,
    }


def load_expect(
    recipe: dict[str, Any] | None,
    profile_id: str | None,
    elapsed: int | None,
) -> dict[str, Any]:
    bucket = tier_expect(
        (recipe or {}).get("tier"),
        (recipe or {}).get("engine"),
    )
    obs = observed_load(profile_id)
    if obs:
        typical = int(obs["typical_s"])
        source = obs["source"]
        last_s = int(obs["last_s"])
        n = int(obs["n"])
        hint = f"Last ready in {_fmt_eta_s(last_s)}. Typically {_fmt_eta_s(typical)} on this box."
    else:
        typical = int(bucket["typical_min_s"])
        source = "tier"
        last_s = None
        n = 0
        hint = bucket["hint"]
    eta = None
    pct = None
    overtime = False
    if elapsed is not None and typical > 0:
        eta = max(0, typical - elapsed)
        overtime = elapsed >= typical
        pct = round(0.95 if overtime else min(0.95, elapsed / typical), 3)
    return {
        **bucket,
        "typical_s": typical,
        "last_s": last_s,
        "samples": n,
        "source": source,
        "eta_s": eta,
        "pct": pct,
        "overtime": overtime,
        "hint": hint,
    }


def load_time_public(profile_id: str | None, recipe: dict[str, Any] | None) -> dict[str, Any]:
    bucket = tier_expect((recipe or {}).get("tier"), (recipe or {}).get("engine"))
    obs = observed_load(profile_id)
    if obs:
        return {
            "typical_s": obs["typical_s"],
            "last_s": obs["last_s"],
            "n": obs["n"],
            "source": obs["source"],
            "typical_min_s": bucket["typical_min_s"],
            "typical_max_s": bucket["typical_max_s"],
        }
    return {
        "typical_s": bucket["typical_min_s"],
        "last_s": None,
        "n": 0,
        "source": "tier",
        "typical_min_s": bucket["typical_min_s"],
        "typical_max_s": bucket["typical_max_s"],
    }


def _fmt_eta_s(seconds: int) -> str:
    n = max(0, int(seconds))
    if n < 60:
        return f"{n}s"
    m, r = divmod(n, 60)
    if m < 60:
        return f"{m}m {r}s" if r else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def enrich_loading_state(
    loading: dict[str, Any],
    recipe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    phase = loading.get("phase") or ""
    if phase == "model":
        phase = "starting"
        loading["phase"] = "starting"
    label, detail = LOADING_PHASE_COPY.get(phase, ("Loading", ""))
    loading["phase_label"] = label
    loading["detail"] = detail
    elapsed = loading_elapsed_s(loading.get("started_at"))
    if elapsed is not None:
        loading["elapsed_s"] = elapsed
    if recipe:
        loading["engine"] = recipe.get("engine")
        loading["tier"] = recipe.get("tier")
    if phase in {"starting", "waiting", "switch"}:
        expect = load_expect(recipe, loading.get("profile"), elapsed)
        if phase == "switch":
            expect = {
                **expect,
                "hint": "Switching, then engine startup. " + expect["hint"],
            }
        loading["expect"] = expect
    return loading


def api_loading_state(
    *,
    switch_job: dict[str, Any] | None = None,
    active_id: str | None = None,
    recipe: dict[str, Any] | None = None,
    ready: bool = False,
    starting: bool = False,
    active_started_at: str | None = None,
) -> dict[str, Any] | None:
    switch_job = switch_job if switch_job is not None else active_switch_job()
    if switch_job.get("running"):
        started_at = switch_job.get("started_at")
        profile_id = switch_job.get("profile")
        target_recipe: dict[str, Any] | None = None
        if not profile_id:
            return enrich_loading_state(
                {
                    "phase": "switch",
                    "profile": None,
                    "name": None,
                    "started_at": started_at,
                }
            )
        try:
            target_recipe = load_recipe(profile_id)
            name = target_recipe.get("name") or profile_id
        except SystemExit:
            name = profile_id
        return enrich_loading_state(
            {
                "phase": "switch",
                "profile": profile_id,
                "name": name,
                "started_at": started_at,
            },
            target_recipe,
        )

    if active_id and recipe and not ready:
        phase = "starting" if starting else "waiting"
        return enrich_loading_state(
            {
                "phase": phase,
                "profile": active_id,
                "name": recipe.get("name") or active_id,
                "started_at": active_started_at,
            },
            recipe,
        )
    return None


_EUGR_STACK_CACHE: dict[str, Any] | None = None
_EUGR_STACK_CACHE_AT: float = 0.0
_EUGR_STACK_TTL_S = 3600.0


def api_eugr_stack(*, force: bool = False) -> dict[str, Any] | None:
    """Cached eugr upstream check — avoid subprocess spawn on every status poll."""
    global _EUGR_STACK_CACHE, _EUGR_STACK_CACHE_AT
    if not SPARK_EUGR_CHECK.is_file():
        return None
    now = time.time()
    if (
        not force
        and _EUGR_STACK_CACHE is not None
        and (now - _EUGR_STACK_CACHE_AT) < _EUGR_STACK_TTL_S
    ):
        return _EUGR_STACK_CACHE
    try:
        spec = importlib.util.spec_from_file_location("spark_eugr_check", SPARK_EUGR_CHECK)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        payload = mod.build_check_payload(force=force)
        if not isinstance(payload, dict):
            return None
        _EUGR_STACK_CACHE = payload
        _EUGR_STACK_CACHE_AT = now
        return payload
    except Exception:
        return _EUGR_STACK_CACHE


_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE_TTL_S = 1.0


def _invalidate_status_cache() -> None:
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.clear()


def _build_api_status(*, lite: bool = False) -> dict[str, Any]:
    benchmarks = load_benchmarks()
    history_profiles = (
        {}
        if lite
        else (load_benchmark_history_store().get("profiles") or {})
    )
    eugr_up = eugr_running()
    llama_up = llama_running()
    ds4_up = ds4_running()
    sparkinfer_up = sparkinfer_running()
    sglang_up = sglang_running()
    flashnext_up = flashnext_running()
    tensorfold_up = tensorfold_running()
    active = detect_active_profile()
    active_id = active["profile"] if active else None
    recipe = active["recipe"] if active else None
    ready = engine_ready(recipe) if recipe else False
    port = int(recipe.get("port") or 0) if recipe else None
    switch_job = active_switch_job()
    # cmd_down() deletes the state file before write_state(). Cover that gap
    # from the switch job so the recipe card is filled the moment a load starts.
    if not (active and recipe) and switch_job.get("running"):
        pending_id = str(switch_job.get("profile") or "").strip()
        if pending_id:
            try:
                pending_recipe = load_recipe(pending_id)
            except SystemExit:
                pending_recipe = None
            if pending_recipe:
                started = switch_job.get("started_at")
                active = {
                    "profile": pending_id,
                    "recipe": pending_recipe,
                    "state": {"started_at": started} if isinstance(started, str) else {},
                }
                active_id = pending_id
                recipe = pending_recipe
                ready = False
                port = int(pending_recipe.get("port") or 0) or None
    active_started_at = (active.get("state") or {}).get("started_at") if active else None
    if recipe:
        clock = load_clock(
            recipe,
            active_started_at if isinstance(active_started_at, str) else None,
        )
        if clock:
            active_started_at = clock
            _remember_started_at(active_id, clock)
    if ready and active_id and recipe:
        maybe_record_ready_load(
            active_id,
            recipe,
            active_started_at,
            port=port,
        )

    payload: dict[str, Any] = {
        "active": None,
        "loading": None,
        "profiles": (
            []
            if lite
            else api_profiles(
                active_id,
                benchmarks=benchmarks,
                history_profiles=history_profiles,
                eugr_up=eugr_up,
                llama_up=llama_up,
                ds4_up=ds4_up,
                sparkinfer_up=sparkinfer_up,
                sglang_up=sglang_up,
                flashnext_up=flashnext_up,
                tensorfold_up=tensorfold_up,
            )
        ),
        "engines": {
            "eugr": eugr_up,
            "llamacpp": llama_up,
            "ds4": ds4_up,
            "sparkinfer": sparkinfer_up,
            "sglang": sglang_up,
            "flashnext": flashnext_up,
            "tensorfold": tensorfold_up,
        },
        "switch": switch_job,
        "bench": active_bench_job(),
        "urls": {
            "openwebui": "http://sparky:3000",
            "portal": "http://sparky/",
        },
    }

    if active and recipe:
        starting = not ready and (
            bool(switch_job.get("running") and switch_job.get("profile") == active_id)
            or (recipe.get("engine") == "llamacpp" and llama_up)
            or (recipe.get("engine") == "eugr" and eugr_up)
            or (recipe.get("engine") == "ds4" and ds4_up)
            or (recipe.get("engine") == "sparkinfer" and sparkinfer_up)
            or (recipe.get("engine") == "sglang" and sglang_up)
            or (recipe.get("engine") == "flashnext" and flashnext_up)
            or (recipe.get("engine") == "tensorfold" and tensorfold_up)
        )
        active_pub = recipe_public(
                recipe,
                benchmarks=benchmarks,
                history_profiles=history_profiles,
            )
        launch = ctxmod.read_launch_overrides()
        if launch.get("profile") == active_id:
            ctx_pub = active_pub.setdefault("context", {})
            if launch.get("ctx") is not None:
                ctx_pub["effective"] = launch.get("ctx")
            if launch.get("kv"):
                ctx_pub["kv_effective"] = launch.get("kv")
        card_started = active_started_at if isinstance(active_started_at, str) else None
        if not card_started:
            raw_started = (active.get("state") or {}).get("started_at")
            card_started = raw_started if isinstance(raw_started, str) else None
        payload["active"] = {
            **active_pub,
            "started_at": card_started,
            "max_num_seqs": recipe_max_num_seqs(recipe),
            "ready": ready,
            "starting": starting,
            "api_url": f"http://sparky:{port}/v1" if port else None,
            "log_file": engine_log_file(recipe).name,
        }
        mm = live_multimodal(recipe, ready=ready, port=port)
        if mm:
            payload["active"]["multimodal"] = mm
        payload["urls"]["api"] = payload["active"]["api_url"]
        bench = benchmarks.get(active_id) if active_id else None
        if isinstance(bench, dict) and bench:
            payload["active"]["benchmark"] = bench
    payload["loading"] = api_loading_state(
        switch_job=switch_job,
        active_id=active_id,
        recipe=recipe,
        ready=ready,
        starting=bool(payload.get("active") and payload["active"].get("starting")),
        active_started_at=active_started_at,
    )

    if not lite:
        payload["benchmarks"] = benchmarks
    eugr_stack = api_eugr_stack()
    if eugr_stack is not None:
        payload["eugr_stack"] = eugr_stack
    return payload


def api_status(*, lite: bool = False, force: bool = False) -> dict[str, Any]:
    """Status snapshot; lite skips profiles/benchmarks/eugr_stack for nav polls."""
    cache_key = "lite" if lite else "full"
    now = time.time()
    if not force:
        with _STATUS_CACHE_LOCK:
            entry = _STATUS_CACHE.get(cache_key)
            if entry and (now - entry[0]) < _STATUS_CACHE_TTL_S:
                return entry[1]
    payload = _build_api_status(lite=lite)
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE[cache_key] = (now, payload)
    return payload


def start_switch_job(profile_id: str, *, ctx: int | None = None, kv: str | None = None, preset: str | None = None) -> tuple[bool, str, dict[str, Any]]:
    profile_id = validate_profile_id(profile_id)
    if not profile_id:
        return False, "unknown or disabled profile", {}

    if active_switch_job().get("running"):
        return False, "profile switch already running", active_switch_job()

    if active_bench_job().get("running"):
        return False, "benchmark running", active_bench_job()

    active = detect_active_profile()
    explicit_launch = ctx is not None or kv is not None or preset is not None
    if (
        active
        and active["profile"] == profile_id
        and engine_ready(active["recipe"])
        and not explicit_launch
    ):
        return False, "profile already active", api_status()

    SWITCH_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    SWITCH_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    _write_switch_meta(profile_id)
    with SWITCH_LOG_FILE.open("w", encoding="utf-8") as log:
        log.write(f"==> switch to {profile_id} {datetime.now(timezone.utc).isoformat()}\n")
        up_cmd = [sys.executable, str(ROOT / "scripts" / "spark-inference.py"), "up", profile_id]
        if ctx is not None:
            up_cmd.extend(["--ctx", str(int(ctx))])
        if kv:
            up_cmd.extend(["--kv", str(kv)])
        if preset:
            up_cmd.extend(["--preset", str(preset)])
        child_env = os.environ.copy()
        child_env[SWITCH_LOG_CAPTURE_ENV] = "1"
        proc = subprocess.Popen(
            up_cmd,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=child_env,
        )
    SWITCH_PID_FILE.write_text(str(proc.pid))
    _invalidate_status_cache()
    job = active_switch_job()
    job["profile"] = profile_id
    job["started_at"] = datetime.now(timezone.utc).isoformat()
    return True, "started", job


def api_down() -> dict[str, Any]:
    if active_switch_job().get("running"):
        raise RuntimeError("profile switch in progress")
    if active_bench_job().get("running"):
        raise RuntimeError("benchmark in progress")
    cmd_down()
    _invalidate_status_cache()
    return api_status(force=True)


def api_route_path(path: str) -> str:
    return path.split("?", 1)[0].rstrip("/") or "/"


def api_query_flags(path: str) -> dict[str, bool]:
    flags = {"lite": False}
    if "?" not in path:
        return flags
    for part in path.split("?", 1)[1].split("&"):
        key, _, value = part.partition("=")
        if key == "lite" and value.lower() in {"1", "true", "yes"}:
            flags["lite"] = True
    return flags




def api_context_plan(profile_id: str) -> dict[str, Any]:
    profile_id = validate_profile_id(profile_id)
    if not profile_id:
        raise ValueError("unknown or disabled profile")
    recipe = load_recipe(profile_id)
    active = detect_active_profile()
    active_id = active.get("profile") if active else None
    ctx = ctxmod.context_public(recipe)
    if active_id == profile_id:
        launch = ctxmod.read_launch_overrides()
        if launch.get("profile") == profile_id:
            ctx["effective"] = launch.get("ctx")
            ctx["kv_effective"] = launch.get("kv")
    return {
        "profile": profile_id,
        "engine": recipe.get("engine"),
        "context": ctx,
    }


def api_dispatch(

    method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]] | None:
    """HTTP route table for spark-inference-api (hot-reloaded with this module)."""
    body = body or {}
    route = api_route_path(path)

    if method == "GET":
        if route.startswith("/api/inference/context"):
            q = path.split("?", 1)[1] if "?" in path else ""
            prof = ""
            for part in q.split("&"):
                k, _, v = part.partition("=")
                if k == "profile":
                    prof = v.strip()
            if not prof:
                return 400, {"ok": False, "error": "profile query required"}
            try:
                return 200, api_context_plan(prof)
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
        if route == "/api/inference/status":
            lite = api_query_flags(path)["lite"]
            return 200, {"ok": True, **api_status(lite=lite)}
        if route == "/api/inference/recipes":
            return 200, {"ok": True, "recipes": api_recipe_list()}
        hist_match = BENCH_HISTORY_LIST_RE.match(route)
        if hist_match:
            profile = validate_history_profile(hist_match.group(1))
            if not profile:
                return 404, {"ok": False, "error": "unknown profile"}
            limit = 50
            if "?" in path:
                for part in path.split("?", 1)[1].split("&"):
                    if part.startswith("limit="):
                        try:
                            limit = max(1, min(200, int(part.split("=", 1)[1])))
                        except ValueError:
                            pass
            runs = list_bench_history(profile, limit=limit)
            latest = benchmark_for_profile(profile)
            return 200, {
                "ok": True,
                "profile": profile,
                "latest": latest,
                "runs": runs,
                "count": bench_history_count(profile),
            }
        run_match = BENCH_HISTORY_RUN_RE.match(route)
        if run_match:
            profile = validate_history_profile(run_match.group(1))
            if not profile:
                return 404, {"ok": False, "error": "unknown profile"}
            run = get_bench_history_run(profile, run_match.group(2))
            if not run:
                return 404, {"ok": False, "error": "run not found"}
            return 200, {"ok": True, "profile": profile, "run": run}
        if path.startswith("/api/inference/logs"):
            lines = 30
            if "?" in path:
                for part in path.split("?", 1)[1].split("&"):
                    if part.startswith("lines="):
                        try:
                            lines = max(5, min(200, int(part.split("=", 1)[1])))
                        except ValueError:
                            pass
            return 200, api_inference_logs(lines)
        return None

    if method == "PATCH":
        run_match = BENCH_HISTORY_RUN_RE.match(route)
        if not run_match:
            return None
        profile = validate_history_profile(run_match.group(1))
        if not profile:
            return 404, {"ok": False, "error": "unknown profile"}
        note = body.get("note")
        tags = body.get("tags")
        if note is None and tags is None:
            return 400, {"ok": False, "error": "note or tags required"}
        if tags is not None and not isinstance(tags, list):
            return 400, {"ok": False, "error": "tags must be a list"}
        try:
            run = update_bench_history_run(
                profile,
                run_match.group(2),
                note=str(note) if note is not None else None,
                tags=[str(t) for t in tags] if tags is not None else None,
            )
        except RuntimeError as exc:
            return 404, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "profile": profile, "run": run}

    if method != "POST":
        return None

    if route == "/api/inference/switch":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        profile = str(body.get("profile", "")).strip()
        if not validate_profile_id(profile):
            return 400, {"ok": False, "error": "unknown or disabled profile"}
        recipe = load_recipe(profile)
        if recipe.get("tier") == "heavy" and not body.get("confirm_heavy"):
            return 400, {
                "ok": False,
                "error": "heavy tier requires confirm_heavy",
                "profile": profile,
                "notes": (recipe.get("notes") or "").strip(),
            }
        ctx = body.get("ctx")
        try:
            ctx_i = int(ctx) if ctx is not None and str(ctx).strip() != "" else None
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "invalid ctx"}
        kv = str(body.get("kv") or "").strip() or None
        preset = str(body.get("preset") or "").strip() or None
        ok, message, job = start_switch_job(profile, ctx=ctx_i, kv=kv, preset=preset)
        if not ok:
            code = 409 if "already" in message else 400
            return code, {"ok": False, "error": message, "job": job}
        return 202, {"ok": True, "message": message, "profile": profile, "job": job}

    if route == "/api/inference/bench":
        ok, message, job = start_bench_job()
        if not ok:
            code = 409 if "already" in message or "progress" in message else 400
            return code, {"ok": False, "error": message, "bench": job}
        return 202, {"ok": True, "message": message, "bench": job}

    if route == "/api/inference/recipes/scaffold":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        inv = str(body.get("inventory_path", "")).strip()
        engine = str(body.get("engine", "")).strip().lower()
        name = str(body.get("name", "")).strip() or None
        tier = str(body.get("tier", "")).strip() or None
        try:
            if body.get("auto") or not engine:
                recipe = scaffold_auto(
                    inv,
                    body,
                    name=name,
                    tier=tier,
                    engine=engine or None,
                )
            else:
                recipe = scaffold_recipe(inv, engine, name=name, tier=tier)
        except RuntimeError as exc:
            return 400, {"ok": False, "error": str(exc)}
        pub = recipe_public(recipe)
        pub["lifecycle"] = recipe.get("lifecycle")
        pub["roi_suggestion"] = roimod.suggest(str(recipe.get("inventory_path") or inv))
        return 201, {"ok": True, "recipe": pub}

    if route == "/api/inference/recipes/testing":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        profile = str(body.get("profile", "")).strip()
        try:
            recipe = set_recipe_lifecycle(profile, LIFECYCLE_TESTING)
        except RuntimeError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "recipe": recipe_public(recipe)}

    if route == "/api/inference/recipes/favorite":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        profile = str(body.get("profile", "")).strip()
        try:
            recipe = set_recipe_favorite(profile, bool(body.get("favorite")))
        except RuntimeError as exc:
            return 400, {"ok": False, "error": str(exc)}
        pub = recipe_public(recipe)
        pub["lifecycle"] = recipe.get("lifecycle")
        pub["favorite"] = bool(recipe.get("favorite"))
        return 200, {"ok": True, "recipe": pub}

    if route == "/api/inference/recipes/promote":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        profile = str(body.get("profile", "")).strip()
        try:
            recipe = promote_recipe(profile)
        except RuntimeError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "recipe": recipe_public(recipe)}

    if route == "/api/inference/recipes/discard":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        profile = str(body.get("profile", "")).strip()
        try:
            discard_recipe(profile)
        except RuntimeError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "profile": profile}

    if route == "/api/inference/down":
        if not body.get("confirm"):
            return 400, {"ok": False, "error": "confirmation required"}
        try:
            status = api_down()
        except RuntimeError as exc:
            return 409, {"ok": False, "error": str(exc)}
        return 200, {"ok": True, "message": "stopped", **status}

    return None


def cmd_logs(profile_id: str | None) -> int:
    active = detect_active_profile()
    target = profile_id or (active["profile"] if active else None)
    if not target:
        raise SystemExit("no active profile — pass: spark-inference logs <profile>")

    recipe = load_recipe(target)
    engine = recipe.get("engine")
    if engine == "eugr":
        run_script(SPARK_EUGR, "logs")
    elif engine == "ds4":
        run_script(SPARK_DS4, "logs")
    elif engine == "sparkinfer":
        run_script(SPARK_SPARKINFER, "logs")
    elif engine == "sglang":
        run_script(SPARK_SGLANG, "logs")
    elif engine == "flashnext":
        run_script(SPARK_FLASHNEXT, "logs")
    elif engine == "tensorfold":
        run_script(SPARK_TENSORFOLD, "logs")
    else:
        run_script(SPARK_LLAMA, "logs")
    return 0


def cmd_bench_history_cli(argv: list[str]) -> int:
    if len(argv) < 3:
        raise SystemExit(
            "usage: spark-inference bench {history|show|note|latest} ..."
        )
    sub = argv[2]
    as_json = "--json" in argv

    if sub == "history":
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference bench history <profile> [--json]")
        profile = validate_history_profile(argv[3])
        if not profile:
            raise SystemExit(f"unknown profile: {argv[3]}")
        limit = 50
        for i, arg in enumerate(argv):
            if arg == "--limit" and i + 1 < len(argv):
                try:
                    limit = max(1, min(200, int(argv[i + 1])))
                except ValueError:
                    pass
        runs = list_bench_history(profile, limit=limit)
        if as_json:
            print(
                json.dumps(
                    {
                        "profile": profile,
                        "latest": benchmark_for_profile(profile),
                        "runs": runs,
                        "count": bench_history_count(profile),
                    },
                    indent=2,
                )
            )
            return 0
        if not runs:
            print(f"No benchmark history for {profile}")
            return 0
        print(f"Benchmark history: {profile} ({bench_history_count(profile)} runs)")
        for run in runs:
            tok = run.get("tok_s")
            when = (run.get("measured_at") or "")[:19].replace("T", " ")
            note = (run.get("note") or "").strip()
            tag = f"  {note}" if note else ""
            print(f"  {when}  {tok} tok/s  {run.get('id')}{tag}")
        return 0

    if sub == "show":
        if len(argv) < 5:
            raise SystemExit("usage: spark-inference bench show <profile> <run_id> [--json]")
        profile = validate_history_profile(argv[3])
        if not profile:
            raise SystemExit(f"unknown profile: {argv[3]}")
        run = get_bench_history_run(profile, argv[4])
        if not run:
            raise SystemExit(f"run not found: {argv[4]}")
        if as_json:
            print(json.dumps({"profile": profile, "run": run}, indent=2))
        else:
            print(yaml.safe_dump(run, sort_keys=False, default_flow_style=False))
        return 0

    if sub == "latest":
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference bench latest <profile> [--json]")
        profile = validate_history_profile(argv[3])
        if not profile:
            raise SystemExit(f"unknown profile: {argv[3]}")
        latest = benchmark_for_profile(profile)
        if not latest:
            raise SystemExit(f"no benchmark for {profile}")
        if as_json:
            print(json.dumps({"profile": profile, "latest": latest}, indent=2))
        else:
            print(yaml.safe_dump(latest, sort_keys=False, default_flow_style=False))
        return 0

    if sub == "note":
        if len(argv) < 5:
            raise SystemExit(
                "usage: spark-inference bench note <profile> <run_id> <text>"
            )
        profile = validate_history_profile(argv[3])
        if not profile:
            raise SystemExit(f"unknown profile: {argv[3]}")
        run_id = argv[4]
        text = " ".join(a for a in argv[5:] if a != "--json").strip()
        if not text:
            raise SystemExit("note text required")
        try:
            run = update_bench_history_run(profile, run_id, note=text)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        if as_json:
            print(json.dumps({"profile": profile, "run": run}, indent=2))
        else:
            print(f"Updated note on {run_id}")
        return 0

    raise SystemExit(f"unknown bench subcommand: {sub}")


def cmd_bench(write_result: bool = False) -> int:
    standard = os.environ.get("BENCH_STANDARD", "v2").strip().lower()
    try:
        if standard in {"v2", "2", "2.0", "bench-agent-v2"}:
            active = detect_active_profile()
            if not active:
                raise RuntimeError("no active profile")
            result = benchv2.run_benchmark_v2(
                profile_id=active["profile"],
                recipe=active["recipe"],
                engine_ready=engine_ready,
                record_benchmark=record_benchmark,
            )
        else:
            result = run_benchmark()
    except (RuntimeError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        if write_result:
            _write_bench_result({"ok": False, "error": str(exc)})
            BENCH_PID_FILE.unlink(missing_ok=True)
        raise SystemExit(str(exc)) from exc
    if write_result:
        _write_bench_result({"ok": True, **result})
        BENCH_PID_FILE.unlink(missing_ok=True)
    runs = ", ".join(f"{v:.1f}" for v in result.get("run_tok_s") or [])
    print(
        f"Benchmark {result['profile']}: {result['tok_s']:.1f} tok/s avg "
        f"({result['sessions']} sessions × {result['turns_per_session']} turns, "
        f"{result['completion_tokens']} tokens in {result['elapsed_s']:.1f}s)"
    )
    if runs:
        print(f"  session tok/s: {runs}")
    if result.get("tok_s_min") is not None and result.get("tok_s_max") is not None:
        print(
            f"  range: {result['tok_s_min']:.1f}–{result['tok_s_max']:.1f} tok/s"
        )
    return 0


def _print_scaffolded(recipe: dict[str, Any], label: str = "Scaffolded draft") -> None:
    print(f"{label} {recipe['id']} -> {draft_recipe_path(recipe['id'])}")
    for line in roimod.suggestion_lines(str(recipe.get("id") or ""), str(recipe.get("inventory_path") or "")):
        print(line)


def _roi_new_fields(argv: list[str]) -> dict[str, str]:
    fields: dict[str, str] = {}
    for arg in argv:
        if "=" not in arg:
            raise SystemExit(f"expected key=value, got {arg}")
        key, value = arg.split("=", 1)
        fields[key.strip().replace("-", "_")] = value.strip()
    return fields


def cmd_recipe(argv: list[str]) -> int:
    if len(argv) < 3:
        raise SystemExit(
            "usage: spark-inference recipe {list|scaffold|testing|promote|discard|roi|roi-new} ..."
        )
    sub = argv[2]
    if sub == "list":
        for item in api_recipe_list():
            print(
                f"{item['id']:<24} {item.get('lifecycle', '?'):<10} "
                f"{item.get('engine', '?'):<10} "
                f"{'on' if item.get('enabled') else 'off':<4} "
                f"{item.get('inventory_path') or '—'}"
            )
        return 0
    if sub == "scaffold":
        if len(argv) < 4:
            raise SystemExit(
                "usage: spark-inference recipe scaffold <lab/slug> [llamacpp|eugr|ds4] "
                "(omit engine for auto-detect)"
            )
        if len(argv) >= 5:
            eng = argv[4].strip().lower()
            if eng == "ds4":
                recipe = scaffold_ds4_recipe(argv[3])
            else:
                recipe = scaffold_recipe(argv[3], argv[4])
        else:
            recipe = scaffold_auto(argv[3])
        _print_scaffolded(recipe)
        return 0
    if sub == "scaffold-dflash":
        if len(argv) < 4:
            raise SystemExit(
                "usage: spark-inference recipe scaffold-dflash <lab/slug>"
            )
        recipe = scaffold_dflash_recipe(argv[3])
        _print_scaffolded(recipe, "Scaffolded DFlash draft")
        return 0
    if sub == "scaffold-dspark":
        if len(argv) < 4:
            raise SystemExit(
                "usage: spark-inference recipe scaffold-dspark <lab/slug>"
            )
        recipe = scaffold_dspark_recipe(argv[3])
        _print_scaffolded(recipe, "Scaffolded DSpark draft")
        return 0
    if sub == "scaffold-dflash2":
        if len(argv) < 4:
            raise SystemExit(
                "usage: spark-inference recipe scaffold-dflash2 <lab/slug>"
            )
        recipe = scaffold_dflash2_recipe(argv[3])
        _print_scaffolded(recipe, "Scaffolded DFlash2 draft")
        return 0
    if sub == "favorite":
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference recipe favorite <profile> [on|off]")
        flag = argv[4] if len(argv) > 4 else "on"
        on = flag not in ("off", "0", "false", "no")
        recipe = set_recipe_favorite(argv[3], on)
        print(f"{'Starred' if on else 'Unstarred'}: {recipe['id']}")
        return 0
    if sub == "testing":
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference recipe testing <profile>")
        recipe = set_recipe_lifecycle(argv[3], LIFECYCLE_TESTING)
        print(f"Marked testing: {recipe['id']}")
        return 0
    if sub in ("promote", "works"):
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference recipe works <profile>")
        recipe = promote_recipe(argv[3])
        print(f"Marked works: {recipe['id']}")
        return 0
    if sub == "discard":
        if len(argv) < 4:
            raise SystemExit("usage: spark-inference recipe discard <profile>")
        discard_recipe(argv[3])
        print(f"Discarded draft: {argv[3]}")
        return 0
    if sub == "roi":
        if len(argv) < 5:
            raise SystemExit("usage: spark-inference recipe roi <recipe-id> <roi-profile-id>")
        try:
            roimod.assign_recipe(argv[3], argv[4])
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"Tagged {argv[3]} as {argv[4]}")
        return 0
    if sub == "roi-new":
        if len(argv) < 5:
            raise SystemExit(
                "usage: spark-inference recipe roi-new <recipe-id> "
                "id= name= family= version= params= provider= model= in= out= [variant=] [proxy=true]"
            )
        try:
            prof = roimod.create_profile(_roi_new_fields(argv[4:]))
            roimod.assign_recipe(argv[3], prof["id"])
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"Created {prof['id']} and tagged {argv[3]}")
        return 0
    raise SystemExit(f"unknown recipe subcommand: {sub}")


def usage() -> None:
    print(
        """Usage: spark-inference {list|status|up <profile>|down|logs [profile]|bench|recipe ...}

Recipe-driven inference control (Phase 5). One GPU workload at a time.
bench — agent benchmark on active profile (default BENCH_STANDARD=v2: ~50k ctx + tools).
recipe scaffold <lab/slug> [llamacpp|eugr] — Model Lab draft (auto-detect if engine omitted)
recipe scaffold-dflash <lab/slug> — DFlash sidecar + target eugr draft
recipe scaffold-dspark <lab/slug> — DSpark sidecar + target eugr draft
recipe scaffold-dflash2 <lab/slug> — DFlash2 sidecar + PR 52816 overlay
recipe testing|works|promote|discard <profile> — lifecycle (draft → testing → works)
recipe roi <recipe-id> <roi-profile-id> — tag a recipe with an existing ROI profile
recipe roi-new <recipe-id> id= name= family= version= params= provider= model= in= out= — create one and tag"""
    )


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        usage()
        return 1

    cmd = argv[1]
    if cmd == "list":
        return cmd_list()
    if cmd == "status":
        return cmd_status()
    if cmd == "down":
        return cmd_down()
    if cmd == "up":
        if len(argv) < 3:
            raise SystemExit("usage: spark-inference up <profile> [--ctx N] [--kv TYPE] [--preset ID]")
        profile_id = argv[2]
        ctx = kv = preset = None
        i = 3
        while i < len(argv):
            if argv[i] == "--ctx" and i + 1 < len(argv):
                ctx = int(argv[i + 1])
                i += 2
            elif argv[i] == "--kv" and i + 1 < len(argv):
                kv = argv[i + 1]
                i += 2
            elif argv[i] == "--preset" and i + 1 < len(argv):
                preset = argv[i + 1]
                i += 2
            else:
                raise SystemExit(f"unknown option: {argv[i]}")
        return cmd_up(profile_id, ctx=ctx, kv=kv, preset=preset)
    if cmd == "logs":
        return cmd_logs(argv[2] if len(argv) > 2 else None)
    if cmd == "bench":
        if len(argv) > 2 and argv[2] in ("history", "show", "note", "latest"):
            return cmd_bench_history_cli(argv)
        return cmd_bench(write_result="--write-result" in argv)
    if cmd == "recipe":
        return cmd_recipe(argv)

    usage()
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode) from exc