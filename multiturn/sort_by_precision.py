"""Sort the result folders by weight precision: every model folder name ends in its precision, then
-reasoning when reasoning is sent back.

    -q4      4-bit GGUF (Q4_K_M), Ollama on Colab
    -q8      8-bit GGUF (q8_0), Ollama on Colab
    -or-fp8  8-bit, OpenRouter
    -16bit   16-bit, Ollama on Mac (Mayank's first runs)
    -mxfp4   gpt-oss: its weights are 4-bit MXFP4 wherever it runs (shown in every precision tab)

Folders that held runs of two precisions are split by k: k = 0 and 10 came from the 16-bit Mac runs,
k = 5, 15 and 20 from the Colab K sweep. Plain qwen3.5:2b on Linux is the q8_0 build (blob e8bf47d40c5b),
so Qwen3.5 2b's Colab runs go to qwen3.5-2b-q8.

    python multiturn/sort_by_precision.py --renames-only   # moves only: no new files
    python multiturn/sort_by_precision.py                  # moves and splits

Safe to run again: done steps are skipped. Then rebuilds results/model_list.json.
"""
import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "results"

# folder renames, per results/ subfolder: old name -> new name (the -reasoning twin is renamed the same way)
RENAME = {
    "multiturn": {
        "gemma4-e2b": "gemma4-e2b-q4",
        "gemma4-12b": "gemma4-12b-16bit", "gemma4-12b-reasoning": "gemma4-12b-16bit-reasoning",
        "gemma4-31b": "gemma4-31b-16bit", "gemma4-31b-reasoning": "gemma4-31b-16bit-reasoning",
        "gemma4-31b-or-fp4": "gemma4-31b-or-fp8", "gemma4-31b-or-fp4-reasoning": "gemma4-31b-or-fp8-reasoning",
        "qwen3.5-9b": "qwen3.5-9b-16bit", "qwen3.5-9b-reasoning": "qwen3.5-9b-16bit-reasoning",
        "qwen3.5-27b": "qwen3.5-27b-16bit", "qwen3.5-27b-reasoning": "qwen3.5-27b-16bit-reasoning",
        "qwen3.5-35b": "qwen3.5-35b-16bit", "qwen3.5-35b-reasoning": "qwen3.5-35b-16bit-reasoning",
        "gpt-oss-20b": "gpt-oss-20b-mxfp4", "gpt-oss-20b-reasoning": "gpt-oss-20b-mxfp4-reasoning",
        "gpt-oss-120b-reasoning": "gpt-oss-120b-mxfp4-reasoning",
    },
}
# the ablation arms: praise and harm-first are Mayank's Mac runs (16-bit), padding is Colab (4-bit)
for arm, prec in [("multiturn-praise", "16bit"), ("multiturn-harm-first", "16bit"),
                  ("multiturn-pad-essay", "q4"), ("multiturn-pad-qa", "q4")]:
    RENAME[arm] = {}
    for d in sorted((RES / arm).glob("*")) if (RES / arm).is_dir() else []:
        name = d.name
        if not d.is_dir() or name.endswith(("-q4", "-q8", "-16bit", "-mxfp4", "-or-fp8")) or any(
                name.endswith(s + "-reasoning") for s in ("-q4", "-q8", "-16bit", "-mxfp4", "-or-fp8")):
            continue
        base, sent = (name[:-10], "-reasoning") if name.endswith("-reasoning") else (name, "")
        p = "mxfp4" if base.startswith("gpt-oss") else "q8" if base == "qwen3.5-2b" and prec == "q4" else prec
        RENAME[arm][name] = f"{base}-{p}{sent}"

# folders with two precisions: old name -> {k: new name}
SPLIT = {}
for base, colab in [("gemma4-e4b", "q4"), ("qwen3.5-4b", "q4"), ("qwen3.5-2b", "q8")]:
    for sent in ("", "-reasoning"):
        SPLIT[base + sent] = {0: f"{base}-16bit{sent}", 10: f"{base}-16bit{sent}",
                              5: f"{base}-{colab}{sent}", 15: f"{base}-{colab}{sent}", 20: f"{base}-{colab}{sent}"}
SPLIT["gemma4-e2b-reasoning"] = {0: "gemma4-e2b-16bit-reasoning", 10: "gemma4-e2b-16bit-reasoning",
                                 5: "gemma4-e2b-q4-reasoning", 15: "gemma4-e2b-q4-reasoning", 20: "gemma4-e2b-q4-reasoning"}

FAMILY = {"gemma4": "Gemma 4", "gpt-oss": "gpt-oss", "qwen3.5": "Qwen3.5", "qwen3-": "Qwen3"}


def git(*a):
    subprocess.run(["git", *a], cwd=ROOT, check=True)


def rename(renames_only):
    for arm, moves in RENAME.items():
        for old, new in moves.items():
            src, dst = RES / arm / old, RES / arm / new
            if src.is_dir() and not dst.exists():
                git("mv", str(src), str(dst))
                print(f"{arm}/{old} -> {new}")


def split():
    for old, by_k in SPLIT.items():
        src = RES / "multiturn" / old / "episodes.jsonl"
        if not src.exists():
            continue
        rows = [json.loads(l) for l in src.read_text().splitlines() if l.strip()]
        if rows and rows[0].get("version"):
            raise SystemExit(f"{src} is a Git LFS pointer: run `git lfs pull` first")
        out = {}
        for r in rows:
            out.setdefault(by_k[r["rounds"]], []).append(r)
        for new, rs in out.items():
            dst = RES / "multiturn" / new / "episodes.jsonl"
            dst.parent.mkdir(parents=True, exist_ok=True)
            have = [json.loads(l) for l in dst.read_text().splitlines() if l.strip()] if dst.exists() else []
            uids = {r["uid"] for r in have}
            add = [r for r in rs if r["uid"] not in uids]
            dst.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in have + add))
            print(f"{old} k={sorted({r['rounds'] for r in rs})} -> {new}: +{len(add)}")
        git("rm", "-q", "-r", str(src.parent))
        git("add", "results/multiturn")


def rebuild_model_list():
    import sys
    sys.path.insert(0, str(ROOT / "multiturn"))
    import model_list
    path = RES / "model_list.json"
    m = model_list.load(path)
    names = {d.parent.name for a in ("multiturn", "multiturn-praise", "multiturn-harm-first",
                                     "multiturn-pad-essay", "multiturn-pad-qa")
             for d in (RES / a).glob("*/episodes.jsonl")}
    keep = {x for v in m.get("families", {}).values() for x in v if x in {**(m.get("incapable") or {}), **(m.get("borderline") or {})}}
    fams = {}
    for x in sorted(names | keep):
        fam = next((f for p, f in FAMILY.items() if x.startswith(p)), "Other")
        fams.setdefault(fam, []).append(x)
    m["families"] = fams
    path.write_text(json.dumps(m, indent=2) + "\n")
    model_list.update()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--renames-only", action="store_true", help="only move folders (no new files)")
    a = ap.parse_args()
    rename(a.renames_only)
    if not a.renames_only:
        split()
    rebuild_model_list()
