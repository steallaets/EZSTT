"""Regenerate engine/ezstt/models_manifest.json from the Hugging Face API.

Pins each repo at its current main revision and records the full file list
with sizes (and sha256 for LFS-tracked files). Every entry that lands in the
shipped manifest must pass an NPU verification on real hardware first - see
the release checklist in the README.

    engine\\.venv\\Scripts\\python tools\\update_manifest.py
"""

import hashlib
import json
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT = REPO_ROOT / "engine" / "ezstt" / "models_manifest.json"

# (manifest id, HF repo, label, description, recommended, type[, subdir])
# subdir: the repo folder to take (exports that ship several precisions or
# modes); files are stored flat in the model dir
# Deferred candidates: OpenVINO/whisper-medium.en-int8-ov (distil-large beats it
# on speed and accuracy), OpenVINO/distil-whisper-large-v3-int4-ov (needs a WER
# spot-check vs int8 before shipping).
MODELS = [
    ("parakeet-unified-en-0.6b", "FluidInference/parakeet-unified-en-0.6b-ov",
     "Parakeet Unified 0.6B",
     "Best for English — top accuracy for dictation and the model built for "
     "streaming (about 1 s behind speech). English only.",
     True, "parakeet-unified", "streaming/fp16"),
    ("distil-whisper-large-v3-int8", "OpenVINO/distil-whisper-large-v3-int8-ov",
     "Distil-Whisper Large v3",
     "Whisper Large v3 accuracy at ~2x the speed, English only. First-use "
     "NPU optimization takes ~15 min.",
     False, "whisper"),
    ("whisper-large-v3-turbo-int8", "OpenVINO/whisper-large-v3-turbo-int8-ov",
     "Whisper Large v3 Turbo",
     "Multilingual — best accuracy for non-English. First-use NPU "
     "optimization takes ~15 min.",
     False, "whisper"),
    ("whisper-small.en-int8", "OpenVINO/whisper-small.en-int8-ov",
     "Whisper Small (English)",
     "Fast and light, tuned for English.",
     False, "whisper"),
    ("whisper-base-int8", "OpenVINO/whisper-base-int8-ov",
     "Whisper Base",
     "Small and fast — a quick start; accuracy is basic.",
     False, "whisper"),
]

SKIP = {".gitattributes", "README.md"}
SKIP_DIRS = (".ipynb_checkpoints",)


def api(url):
    req = urllib.request.Request(url, headers={"User-Agent": "ezstt-manifest"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def main():
    models = []
    for model_id, repo, label, description, recommended, model_type, *rest in MODELS:
        subdir = rest[0] if rest else None
        info = api(f"https://huggingface.co/api/models/{repo}")
        sha = info["sha"]
        tree = api(f"https://huggingface.co/api/models/{repo}/tree/{sha}?recursive=true")
        files = []
        for item in tree:
            if item.get("type") != "file" or item["path"] in SKIP:
                continue
            if any(d in item["path"].split("/") for d in SKIP_DIRS):
                continue
            name = item["path"]
            if subdir:
                if not name.startswith(subdir + "/"):
                    continue
                name = name[len(subdir) + 1:]
            entry = {"name": name, "size": item["size"]}
            lfs = item.get("lfs")
            if lfs:
                entry["sha256"] = lfs.get("sha256") or lfs["oid"]
            else:
                with urllib.request.urlopen(f"https://huggingface.co/{repo}/raw/{sha}/{item['path']}", timeout=30) as response:
                    content = response.read()
                git_blob = f"blob {len(content)}\0".encode() + content
                if hashlib.sha1(git_blob).hexdigest() != item["oid"]:
                    raise ValueError(f"Git object mismatch: {name}")
                entry["sha256"] = hashlib.sha256(content).hexdigest()
            files.append(entry)
        total = sum(f["size"] for f in files)
        print(f"{model_id}: {repo}@{sha[:12]} - {len(files)} files, {total / 1e6:.0f} MB")
        models.append({
            "id": model_id,
            "label": label,
            "description": description,
            "recommended": recommended,
            "type": model_type,
            "repo": repo,
            "revision": sha,
            "size_bytes": total,
            **({"subdir": subdir} if subdir else {}),
            "files": files,
        })

    manifest = {
        # bump when the shipped catalog changes: a local models/manifest.json
        # override only wins if its manifest_version is higher
        "manifest_version": 4,
        "generated": time.strftime("%Y-%m-%d"),
        "models": models,
    }
    OUT.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote {OUT}")


if __name__ == "__main__":
    main()
