"""Reproduce the bundled centroids from public MIT-licensed Ikaleio/dubias data.

Run with python -B agent_switch/fingerprint_data/build_bank.py [--replay].
Use --inputs DIR for local copies of the pinned files (flat or original layout).
Only --replay reads the holdout, after the bank has been finalized.
"""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from agent_switch import model_fingerprint as fp


REVISION = "c45b73cf5f4ba68747c8c71c07b63da887b35728"
HASHES = {
    "LICENSE": "238afb57e498990742f84b9ce6167b4e256ac06104a9938ce953bc41c14bea51",
    "data/enrollment-suite.json": "18ccae737392254cbe3bc274a01d5adc8f896a64e79d2bacac0d3ac1444f40c9",
    "data/unified_reference.jsonl": "626da27718236374cb8cc9a77e3643d34cd57160704c8a56e18651be64199c5a",
    "holdout/samples.jsonl": "62463d0c3b97711c322025ba59da4d887dcaac56d5fee3e99bc419fc8c3f4a2b",
}


def read(path, inputs):
    if inputs:
        source = inputs / path
        content = (source if source.exists() else inputs / source.name).read_bytes()
    else:
        url = f"https://raw.githubusercontent.com/Ikaleio/dubias/{REVISION}/{path}"
        with urlopen(url, timeout=90) as response:
            content = response.read()
    if hashlib.sha256(content).hexdigest() != HASHES[path]:
        raise ValueError(f"Unexpected data for {path}")
    return content


def build(inputs):
    license_text = read("LICENSE", inputs)
    suite = json.loads(read("data/enrollment-suite.json", inputs))
    queries = [{"prompt": q["prompt"], "count": q["expected_count"]} for q in suite
               if q["challenge_id"] in ("query-10", "query-11", "query-12")]
    groups = defaultdict(list)
    for line in read("data/unified_reference.jsonl", inputs).splitlines():
        batch = json.loads(line)
        for sample in batch["samples"]:
            numbers = fp._parse(sample["text"], sample["expected_count"])
            if numbers and sample["completion"] != "truncated":
                groups[batch["model"]["id"]].append(fp._features(numbers))
    if len(queries) != 3 or len(groups) != 84:
        raise ValueError(f"Incomplete bank: {len(groups)} models and {len(queries)} challenges")
    centroids = {model: [fp._mean(rows) for rows in zip(*features)]
                 for model, features in sorted(groups.items())}
    center = [[round(n, 8) for n in fp._mean(rows)] for rows in zip(*centroids.values())]
    models = {model: [round(n, 5) for n in fp._vector(rows, center)]
              for model, rows in centroids.items()}
    data = {"source": f"https://github.com/Ikaleio/dubias/tree/{REVISION}", "license": "MIT",
            "queries": queries, "samples": {k: len(v) for k, v in sorted(groups.items())},
            "center": center, "models": models}
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
    (HERE / "LICENSE.txt").write_bytes(license_text)
    (HERE / "dubias.json").write_bytes(encoded.encode())
    print(f"{len(models)} models, {sum(data['samples'].values())} accepted references")


def replay(inputs):
    groups = defaultdict(dict)
    for line in read("holdout/samples.jsonl", inputs).splitlines():
        row = json.loads(line)
        attempts = groups[row["model"], row["group_id"]]
        if row["status"] == "accepted":
            attempts[row["challenge_id"]] = row
    totals = Counter()
    swapped = Counter()
    hits = Counter()
    identities = sorted(fp._bank()["models"])
    for (claim, _), rows in groups.items():
        if len(rows) != 3:
            totals["incomplete"] += 1
            continue
        replies = [x["text"] for x in rows.values()]
        counts = [x["expected_count"] for x in rows.values()]
        result = fp._analyze(replies, claim, counts)
        identity = fp._identity(claim)
        if identity not in identities:
            totals["unknown"] += 1
        elif result["valid"] != 3:
            totals["invalid"] += 1
        else:
            totals[result["status"]] += 1
            candidates = [item["model"] for item in result["candidates"]]
            for k in (1, 3, 5):
                hits[k] += int(identity in candidates[:k])
            # Change only the claimed name, keeping the candidate set and replies fixed.
            other = identities[(identities.index(identity) + 1) % len(identities)]
            swapped[fp._analyze(replies, other, counts)["status"]] += 1
    print(f"{len(groups)} holdout groups: {dict(totals)}")
    print(f"Candidate hits among {sum(swapped.values())} valid groups: {dict(hits)}")
    print(f"{sum(swapped.values())} valid groups, wrong claim: {dict(swapped)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    build(args.inputs)
    if args.replay:
        replay(args.inputs)
