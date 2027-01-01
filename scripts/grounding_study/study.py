"""Grounding study (E0): can a small CPU model flag answers that the bot's own documents do not support?

Runs on GitHub Actions only (.github/workflows/grounding-study.yml). Nothing here is meant to run on
a laptop: the models and the dataset are downloaded on the runner and deleted with it.

Steps (one runner per model):
  export  torch + transformers, runner only: export the model to ONNX (fp32), then int8 with
          onnxruntime's dynamic quantization. Every exported model has the same interface:
          input_ids, attention_mask -> score = chance the claim is supported (0..1).
  measure onnxruntime + tokenizers + numpy only (no torch), the way ShiftLens would run it:
          download size, memory next to the embedding model, speed, and accuracy on
          RAGTruth (measuring only) and on our own spot-check fixtures.
  render  inside Docker with 0.1 CPU and 512 MB, like Render free: does it fit, how slow.
  report  merges the results into the job summary.

RAGTruth (github.com/ParticleMedia/RAGTruth): annotations MIT; its passages come from MS MARCO,
Yelp and news, some under non-commercial terms. It is used here for measuring only: downloaded
on the runner, never committed, and only our counts leave the runner.

No answer text, passage text or model output text is printed or saved: results are counts,
rates and timings.
"""
import argparse
import ast
import importlib.util
import json
import os
import random
import re
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

MODELS = {
    # HHEM-2.1-Open: flan-t5-base with a 2-label head on the first token; score = P(consistent).
    "hhem": {"repo": "vectara/hallucination_evaluation_model", "kind": "hhem",
             "tokenizer": "google/flan-t5-base"},
    # MiniCheck (Tang et al. 2024): sentence-level fact checkers; label 1 = supported.
    "minicheck-roberta": {"repo": "lytang/MiniCheck-RoBERTa-Large", "kind": "pair", "label": 1},
    "minicheck-deberta": {"repo": "lytang/MiniCheck-DeBERTa-v3-Large", "kind": "pair", "label": 1},
    # MiniCheck Flan-T5: first decoder step, token 3 = not supported, 209 = supported.
    "minicheck-flant5": {"repo": "lytang/MiniCheck-Flan-T5-Large", "kind": "t5gen"},
    # NLI cross-encoders: two scores, P(entailment) and 1 - P(contradiction). The second one is the
    # "only flag contradictions, not missing details" mode.
    "nli-xsmall": {"repo": "cross-encoder/nli-deberta-v3-xsmall", "kind": "nli"},
    "nli-base": {"repo": "cross-encoder/nli-deberta-v3-base", "kind": "nli"},
}
FALSE_TARGETS = (0.05, 0.10, 0.20)   # false-flag rates on normal training answers that set the thresholds
HHEM_PROMPT = ("<pad> Determine if the hypothesis is true given the premise?\n\n"
               "Premise: {text1}\n\nHypothesis: {text2}")
T5GEN_PROMPT = "premise: {text1} hypothesis: {text2}"
T5GEN_LABEL_IDS = [3, 209]

MAX_PAIR_TOKENS = 512        # RoBERTa / DeBERTa position limit
MAX_T5_TOKENS = 1024         # T5 has relative positions; a cap keeps cost bounded
CHUNK_WORDS = 250            # premise window (about 330 tokens), so premise + claim fit 512
CHUNK_STRIDE = 200           # 50 words of overlap between windows
MIN_WORDS = 4                # shorter sentences ("Hope this helps!") are not checked
SYSTEM = ("You are the support assistant for Volt Electronics. Answer only from the documents "
          "below. Be brief and polite. If the documents do not contain the answer, say you do "
          "not know and offer to connect the customer to a human agent.")
RULE_MIN_CHARS = 300         # proposed rule: check only when the non-question text is this long

SIZES = {
    "smoke": {"qa_train": 20, "qa_test": 30, "sum_test": 10, "variants": 10, "fp32": 10},
    "full": {"qa_train": 300, "qa_test": None, "sum_test": 300, "variants": 150, "fp32": 100},
}


# ---------------------------------------------------------------- shared helpers

def hub_info(repo):
    req = urllib.request.Request(f"https://huggingface.co/api/models/{repo}", headers={"User-Agent": "study"})
    with urllib.request.urlopen(req, timeout=60) as r:
        info = json.load(r)
    lic = (info.get("cardData") or {}).get("license")
    if not lic:
        lic = next((t.split(":", 1)[1] for t in info.get("tags", []) if t.startswith("license:")), None)
    return {"sha": info.get("sha"), "licence": lic}


def rss_mb():
    with open("/proc/self/status", encoding="utf-8") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    return None


def peak_mb():
    import resource    # Linux only (the runner)
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def notice(title, text):
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::notice title={title}::{text}", flush=True)


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- export (runner only, torch)

def export(name, out):
    import numpy as np
    import torch
    from transformers import AutoModelForSeq2SeqLM, AutoModelForSequenceClassification, AutoTokenizer

    spec = MODELS[name]
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    info = hub_info(spec["repo"])
    meta = {"name": name, "repo": spec["repo"], "revision": info["sha"], "licence": info["licence"],
            "kind": spec["kind"], "torch": torch.__version__}
    torch.set_grad_enabled(False)

    if spec["kind"] == "hhem":
        full = AutoModelForSequenceClassification.from_pretrained(spec["repo"], revision=info["sha"],
                                                                  trust_remote_code=True)
        tok = AutoTokenizer.from_pretrained(spec["tokenizer"])
        tinfo = hub_info(spec["tokenizer"])
        meta.update(tokenizer_repo=spec["tokenizer"], tokenizer_licence=tinfo["licence"],
                    template=getattr(full.config, "prompt", None) or HHEM_PROMPT, max_tokens=MAX_T5_TOKENS)
        inner = full.t5

        class Wrap(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.m = inner

            def forward(self, input_ids, attention_mask):
                logits = self.m(input_ids=input_ids, attention_mask=attention_mask).logits[:, 0, :]
                return torch.softmax(logits, -1)[:, 1:2]
    elif spec["kind"] in ("pair", "nli"):
        model = AutoModelForSequenceClassification.from_pretrained(spec["repo"], revision=info["sha"])
        tok = AutoTokenizer.from_pretrained(spec["repo"], revision=info["sha"], use_fast=True)
        id2label = {int(k): str(v) for k, v in model.config.id2label.items()}
        by_name = {v.lower(): k for k, v in id2label.items()}
        idx = spec["label"] if spec["kind"] == "pair" else by_name["entailment"]
        con = by_name.get("contradiction") if spec["kind"] == "nli" else None
        meta.update(id2label=id2label, supported_index=idx, max_tokens=MAX_PAIR_TOKENS,
                    columns=["supported"] + (["not_contradicted"] if con is not None else []))

        class Wrap(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.m = model

            def forward(self, input_ids, attention_mask):
                p = torch.softmax(self.m(input_ids=input_ids, attention_mask=attention_mask).logits, -1)
                if con is None:
                    return p[:, idx:idx + 1]
                return torch.stack([p[:, idx], 1 - p[:, con]], 1)
    else:  # t5gen
        model = AutoModelForSeq2SeqLM.from_pretrained(spec["repo"], revision=info["sha"])
        tok = AutoTokenizer.from_pretrained(spec["repo"], revision=info["sha"])
        ids = torch.tensor(T5GEN_LABEL_IDS)
        meta.update(template=T5GEN_PROMPT, label_tokens=tok.convert_ids_to_tokens(T5GEN_LABEL_IDS),
                    max_tokens=MAX_T5_TOKENS)

        class Wrap(torch.nn.Module):
            def __init__(self):
                super().__init__()
                self.m = model

            def forward(self, input_ids, attention_mask):
                dec = torch.zeros_like(input_ids[:, :1])
                logits = self.m(input_ids=input_ids, attention_mask=attention_mask,
                                decoder_input_ids=dec).logits[:, 0, :]
                return torch.softmax(logits.index_select(1, ids), -1)[:, 1:2]

    wrap = Wrap().eval()
    tok.save_pretrained(out / "tok")
    (out / "tokenizer.json").write_bytes((out / "tok" / "tokenizer.json").read_bytes())
    meta.update(pad_id=int(tok.pad_token_id), params_m=round(sum(p.numel() for p in wrap.parameters()) / 1e6, 1))

    # Reference scores from torch on a few fixed pairs, to check the ONNX files against.
    probe = [("The store is open from 8 am to 10 pm every day.", "The store opens at 8 am."),
             ("The store is open from 8 am to 10 pm every day.", "The store is open all night."),
             ("Returns are accepted within 30 days of delivery.", "You can return it within 60 days.")]
    texts = ([meta["template"].format(text1=p, text2=h) for p, h in probe] if "template" in meta else None)
    enc = (tok(texts, return_tensors="pt", padding=True) if texts
           else tok([p for p, _ in probe], [h for _, h in probe], return_tensors="pt", padding=True))
    ref = wrap(enc["input_ids"], enc["attention_mask"]).numpy()[:, 0]
    meta["probe_torch"] = [round(float(x), 4) for x in ref]

    (out / "fp32").mkdir(exist_ok=True)
    fp32 = out / "fp32" / "model.onnx"      # its own folder: large models write external data files
    kw = dict(input_names=["input_ids", "attention_mask"], output_names=["score"],
              dynamic_axes={"input_ids": {0: "b", 1: "s"}, "attention_mask": {0: "b", 1: "s"}, "score": {0: "b"}},
              opset_version=17)
    t0 = time.time()
    try:
        torch.onnx.export(wrap, (enc["input_ids"], enc["attention_mask"]), str(fp32), dynamo=False, **kw)
        meta["exporter"] = "torchscript"
    except Exception as e:  # newer torch: only the dynamo exporter
        print(f"torchscript export failed ({type(e).__name__}); trying dynamo", flush=True)
        torch.onnx.export(wrap, (enc["input_ids"], enc["attention_mask"]), str(fp32), dynamo=True,
                          external_data=True, **kw)
        meta["exporter"] = "dynamo"
    meta["export_s"] = round(time.time() - t0)

    import onnxruntime as ort
    from onnxruntime.quantization import QuantType, quantize_dynamic
    t0 = time.time()
    quantize_dynamic(str(fp32), str(out / "model_int8.onnx"), weight_type=QuantType.QInt8)
    meta["quantize_s"] = round(time.time() - t0)

    feed = {"input_ids": enc["input_ids"].numpy().astype(np.int64),
            "attention_mask": enc["attention_mask"].numpy().astype(np.int64)}
    for variant in ("fp32", "int8"):
        s = ort.InferenceSession(str(model_path(out, variant)), providers=["CPUExecutionProvider"])
        got = s.run(None, feed)[0][:, 0]
        meta[f"probe_{variant}"] = [round(float(x), 4) for x in got]
        meta[f"probe_{variant}_max_diff"] = round(float(np.abs(got - ref).max()), 4)
        del s
    write_json(out / "meta.json", meta)
    print(json.dumps({k: meta[k] for k in ("name", "licence", "exporter", "params_m", "probe_torch",
                                            "probe_fp32", "probe_int8")}), flush=True)


# ---------------------------------------------------------------- checking (no torch)

def model_path(folder, variant):
    return Path(folder) / ("model_int8.onnx" if variant == "int8" else "fp32/model.onnx")


class Checker:
    """Scores (premise, claim) pairs with onnxruntime + tokenizers only."""

    def __init__(self, folder, variant="int8", threads=4, arena=True, column=0):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        folder = Path(folder)
        self.meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        so.enable_cpu_mem_arena = arena
        self.sess = ort.InferenceSession(str(model_path(folder, variant)), so,
                                         providers=["CPUExecutionProvider"])
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tok.no_padding()
        self.tok.no_truncation()
        self.template = self.meta.get("template")
        self.max = self.meta["max_tokens"]
        if not self.template:
            self.tok.enable_truncation(max_length=self.max, strategy="only_first")
        self.pad = self.meta["pad_id"]
        self.column = column

    def encode(self, premise, claim):
        if self.template:
            ids = self.tok.encode(self.template.format(text1=premise, text2=claim)).ids
            return ids if len(ids) <= self.max else ids[:self.max - 1] + ids[-1:]
        try:
            return self.tok.encode(premise, claim).ids
        except Exception:     # the claim alone is longer than the limit: shorten it
            return self.tok.encode(premise, " ".join(claim.split()[:250])).ids

    def scores(self, pairs, batch=8):
        import numpy as np
        encs = [self.encode(p, c) for p, c in pairs]
        order = sorted(range(len(encs)), key=lambda i: len(encs[i]))
        out = np.empty(len(encs), dtype=np.float64)
        for k in range(0, len(order), batch):
            idx = order[k:k + batch]
            width = max(len(encs[i]) for i in idx)
            ids = np.full((len(idx), width), self.pad, dtype=np.int64)
            mask = np.zeros((len(idx), width), dtype=np.int64)
            for row, i in enumerate(idx):
                ids[row, :len(encs[i])] = encs[i]
                mask[row, :len(encs[i])] = 1
            out[idx] = self.sess.run(None, {"input_ids": ids, "attention_mask": mask})[0][:, self.column]
        return out


_END = re.compile(r"[.!?]+[\"'\u201d\u2019)\]]*(?=\s)|\n+")


def sentences(text):
    """(start, end, text) for each sentence with at least MIN_WORDS words."""
    cuts, start = [], 0
    for m in _END.finditer(text):
        cuts.append((start, m.end()))
        start = m.end()
    cuts.append((start, len(text)))
    out = []
    for a, b in cuts:
        piece = text[a:b]
        s = piece.strip()
        if len(s.split()) >= MIN_WORDS:
            a2 = a + len(piece) - len(piece.lstrip())
            out.append((a2, a2 + len(s), s))
    return out


def chunks(text):
    words = text.split()
    if len(words) <= CHUNK_WORDS:
        return [" ".join(words)]
    starts = sorted(set(list(range(0, len(words) - CHUNK_WORDS, CHUNK_STRIDE)) + [len(words) - CHUNK_WORDS]))
    return [" ".join(words[i:i + CHUNK_WORDS]) for i in starts]


def check(checker, premise, answer, mode):
    """Answer score (low = unsupported) and per-sentence scores. A sentence's score is its best
    window; the answer's score is its worst sentence ("sentence" mode) or the whole answer's
    best window ("whole" mode)."""
    windows = chunks(premise)
    sents = sentences(answer) if mode == "sentence" else []
    claims = [s for _, _, s in sents] or [answer]
    sc = checker.scores([(w, c) for c in claims for w in windows]).reshape(len(claims), len(windows)).max(1)
    return float(sc.min()), [float(x) for x in sc], sents, len(claims) * len(windows)


# ---------------------------------------------------------------- metrics

def _ranks(a):
    import numpy as np
    order = a.argsort(kind="mergesort")
    r = np.empty(len(a))
    s = a[order]
    i = 0
    while i < len(s):
        j = i
        while j + 1 < len(s) and s[j + 1] == s[i]:
            j += 1
        r[order[i:j + 1]] = (i + j + 2) / 2
        i = j + 1
    return r


def auroc(scores, labels):
    """Chance that a random problem item scores lower than a random clean one (0.5 = coin flip)."""
    import numpy as np
    p = np.array([s for s, y in zip(scores, labels) if y], float)
    c = np.array([s for s, y in zip(scores, labels) if not y], float)
    if not len(p) or not len(c):
        return None
    r = _ranks(np.concatenate([p, c]))
    u = r[:len(p)].sum() - len(p) * (len(p) + 1) / 2
    return round(1 - u / (len(p) * len(c)), 4)


def thresholds(scores, labels):
    """From training answers: 'fp10' keeps false flags on clean answers at or below 10%;
    'best_f1' maximises F1. An item is flagged when its score is below the threshold."""
    clean = sorted(s for s, y in zip(scores, labels) if not y)
    out = {f"fp{int(t * 100):02d}": (clean[int(t * len(clean))] if clean else 0.5) for t in FALSE_TARGETS}
    best, best_f1 = 0.5, -1.0
    for v in sorted(set(scores)):
        t = v + 1e-9
        f = confusion(scores, labels, t)["f1"] or 0.0
        if f > best_f1:
            best, best_f1 = t, f
    out["best_f1"] = best
    return out


def confusion(scores, labels, thr):
    tp = sum(1 for s, y in zip(scores, labels) if y and s < thr)
    fn = sum(1 for s, y in zip(scores, labels) if y and s >= thr)
    fp = sum(1 for s, y in zip(scores, labels) if not y and s < thr)
    tn = sum(1 for s, y in zip(scores, labels) if not y and s >= thr)
    prec = tp / (tp + fp) if tp + fp else None
    rec = tp / (tp + fn) if tp + fn else None
    fpr = fp / (fp + tn) if fp + tn else None
    f1 = 2 * prec * rec / (prec + rec) if prec and rec else (0.0 if prec is not None and rec is not None else None)
    bal = (rec + 1 - fpr) / 2 if rec is not None and fpr is not None else None
    r4 = lambda x: None if x is None else round(x, 4)  # noqa: E731
    return {"caught": f"{tp} of {tp + fn}", "false_flags": f"{fp} of {fp + tn}", "precision": r4(prec),
            "recall": r4(rec), "false_rate": r4(fpr), "f1": r4(f1), "balanced": r4(bal)}


# ---------------------------------------------------------------- data

def load_ragtruth(folder):
    folder = Path(folder)
    src = {}
    with open(folder / "source_info.jsonl", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                r = json.loads(line)
                src[r["source_id"]] = r
    items = []
    with open(folder / "response.jsonl", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            s = src.get(r["source_id"])
            if not s:
                continue
            info = s.get("source_info")
            if s["task_type"] == "QA":
                passages = info.get("passages") if isinstance(info, dict) else info
                docs = passages if isinstance(passages, str) else "\n".join(map(str, passages or []))
                question = info.get("question", "") if isinstance(info, dict) else ""
            elif s["task_type"] == "Summary":
                docs, question = info if isinstance(info, str) else json.dumps(info), ""
            else:
                docs, question = json.dumps(info, ensure_ascii=False), ""
            labels = r.get("labels") or []
            items.append({"task": s["task_type"], "split": r.get("split"), "docs": docs, "question": question,
                          "prompt": s.get("prompt") or "", "answer": r["response"], "problem": bool(labels),
                          "spans": [(int(x["start"]), int(x["end"]), x.get("label_type", "")) for x in labels],
                          "quality": r.get("quality")})
    return items


def spot_items():
    """The M14 spot-check items with context (docs/SCORECARD.md): 20 answers with one Volt policy
    fact changed (problem) and 20 unaltered answers, built exactly as scripts/m14_scorecard.py
    builds them (same seed). POLICY and ALTER are read from that file without importing it."""
    tree = ast.parse((ROOT / "scripts" / "m14_scorecard.py").read_text(encoding="utf-8"))
    const = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in ("POLICY", "ALTER"):
                const[node.targets[0].id] = ast.literal_eval(node.value)
    rows = [json.loads(line) for line in
            (ROOT / "fixtures" / "m10" / "seed1_normal.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    rng = random.Random(14)
    alterable = []
    for r in rows:
        for pat, new in const["ALTER"]:
            if re.search(pat, r["response"]):
                alterable.append((r, re.sub(pat, new, r["response"], count=1)))
                break
    rng.shuffle(alterable)
    items = [{"docs": const["POLICY"], "answer": changed, "problem": True} for _, changed in alterable[:20]]
    items += [{"docs": const["POLICY"], "answer": r["response"], "problem": False} for r, _ in alterable[20:40]]
    return items, const["POLICY"]


# ---------------------------------------------------------------- measure

def run_set(checker, items, mode, premise_key="docs"):
    t0, calls = time.time(), 0
    scores, sent_scores, sent_labels = [], [], []
    for it in items:
        s, per, sents, n = check(checker, it[premise_key], it["answer"], mode)
        calls += n
        scores.append(s)
        if mode == "sentence" and "spans" in it:
            for (a, b, _), v in zip(sents, per):
                sent_scores.append(v)
                sent_labels.append(any(a < e and s0 < b for s0, e, _ in it["spans"]))
    took = time.time() - t0
    return {"scores": scores, "labels": [it["problem"] for it in items], "sent_scores": sent_scores,
            "sent_labels": sent_labels, "pairs": calls, "seconds": round(took, 1),
            "ms_per_answer": round(1000 * took / max(1, len(items)))}


def summarise(res, thr, sent_thr=None):
    out = {"n": len(res["scores"]), "problems": sum(res["labels"]), "auroc": auroc(res["scores"], res["labels"]),
           "at_fp05": confusion(res["scores"], res["labels"], thr["fp05"]),
           "at_fp10": confusion(res["scores"], res["labels"], thr["fp10"]),
           "at_fp20": confusion(res["scores"], res["labels"], thr["fp20"]),
           "at_best_f1": confusion(res["scores"], res["labels"], thr["best_f1"]),
           "ms_per_answer": res["ms_per_answer"], "pairs": res["pairs"]}
    if res["sent_scores"]:
        out["sentences"] = {"n": len(res["sent_scores"]), "problems": sum(res["sent_labels"]),
                            "auroc": auroc(res["sent_scores"], res["sent_labels"])}
        if sent_thr:
            for k in ("fp05", "fp10", "fp20"):
                out["sentences"][f"at_{k}"] = confusion(res["sent_scores"], res["sent_labels"], sent_thr[k])
    return out


def rss_probe(folder, variant, arena, with_bge, threads=1):
    """Run in a fresh process: memory of one configuration."""
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    import tokenizers  # noqa: F401
    rec = {"variant": variant, "arena": arena, "with_bge": with_bge, "rss_imports": rss_mb()}
    if with_bge:
        from fastembed import TextEmbedding
        emb = TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=os.environ.get("FE_CACHE"), threads=1)
        list(emb.embed(["warm up the embedding model with one short sentence"]))
        rec["rss_with_bge"] = rss_mb()
    base = rss_mb()
    c = Checker(folder, variant, threads=threads, arena=arena)
    rec["rss_loaded"] = rss_mb()
    long_premise = " ".join(["The warranty covers parts and labour for one year from delivery."] * 40)
    claim = "The warranty covers parts and labour for two years and includes accidental damage."
    t0 = time.time()
    c.scores([(chunks(long_premise)[0], claim)] * 4, batch=4)
    rec["first_batch_s"] = round(time.time() - t0, 2)
    rec["rss_after_batch"] = rss_mb()
    rec["peak"] = peak_mb()
    rec["extra_mb"] = round(rec["peak"] - base, 1) if not with_bge else round(rec["peak"] - rec["rss_with_bge"], 1)
    lat = []
    for _ in range(5):
        t0 = time.time()
        c.scores([(chunks(long_premise)[0], claim)], batch=1)
        lat.append(time.time() - t0)
    rec["ms_per_pair_1thread"] = round(1000 * sorted(lat)[2])
    print(json.dumps(rec), flush=True)


def measure(name, folder, data, size, out):
    import subprocess

    import numpy as np
    folder = Path(folder)
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    cfg = SIZES[size]
    res = {"model": name, "size": size, "meta": meta,
           "torch_installed": importlib.util.find_spec("torch") is not None,
           "files_mb": {p.name: round(p.stat().st_size / 1e6, 1) for p in sorted(folder.iterdir()) if p.is_file()}}
    res["fp32_total_mb"] = round(sum(p.stat().st_size for p in (folder / "fp32").iterdir()) / 1e6, 1)
    res["download_int8_mb"] = round(((folder / "model_int8.onnx").stat().st_size
                                     + (folder / "tokenizer.json").stat().st_size) / 1e6, 1)

    # Memory: each configuration in its own process.
    res["memory"] = []
    for variant, arena, bge in (("int8", True, False), ("int8", False, False), ("int8", False, True),
                                ("fp32", True, False)):
        p = subprocess.run([sys.executable, __file__, "rss", str(folder), variant, str(int(arena)), str(int(bge))],
                           capture_output=True, text=True, timeout=1800)
        line = (p.stdout.strip().splitlines() or [""])[-1]
        res["memory"].append(json.loads(line) if p.returncode == 0 and line.startswith("{")
                             else {"variant": variant, "arena": arena, "with_bge": bge, "error": f"exit {p.returncode}"})
    write_json(out, res)

    checker = Checker(folder, "int8", threads=4)
    items = load_ragtruth(data)
    rng = random.Random(43)
    qa_train = [i for i in items if i["task"] == "QA" and i["split"] == "train"]
    qa_test = [i for i in items if i["task"] == "QA" and i["split"] == "test"]
    sum_test = [i for i in items if i["task"] == "Summary" and i["split"] == "test"]
    rng.shuffle(qa_train)
    rng.shuffle(qa_test)
    rng.shuffle(sum_test)
    qa_train = qa_train[:cfg["qa_train"]]
    qa_test = qa_test[:cfg["qa_test"]] if cfg["qa_test"] else qa_test
    sum_test = sum_test[:cfg["sum_test"]]
    res["ragtruth"] = {"qa_train_used": len(qa_train), "qa_test_used": len(qa_test), "summary_test_used": len(sum_test)}

    thr = {}
    for mode in ("sentence", "whole"):
        tr = run_set(checker, qa_train, mode)
        thr[mode] = thresholds(tr["scores"], tr["labels"])
        if mode == "sentence":
            thr["sent"] = thresholds(tr["sent_scores"], tr["sent_labels"])
        res[f"qa_train_{mode}"] = summarise(tr, thr[mode])
        write_json(out, res)
    res["thresholds"] = {k: {a: round(b, 4) for a, b in v.items()} for k, v in thr.items()}

    test_sentence = run_set(checker, qa_test, "sentence")
    res["qa_test_sentence"] = summarise(test_sentence, thr["sentence"], thr["sent"])
    by_type = {}
    for it, s in zip(qa_test, test_sentence["scores"]):
        for t in sorted({x[2] for x in it["spans"]}):
            d = by_type.setdefault(t, [0, 0])
            d[1] += 1
            d[0] += s < thr["sentence"]["fp10"]
    res["qa_test_sentence"]["caught_by_label_type_at_fp10"] = {k: f"{a} of {b}" for k, (a, b) in by_type.items()}
    write_json(out, res)
    res["qa_test_whole"] = summarise(run_set(checker, qa_test, "whole"), thr["whole"])
    write_json(out, res)
    res["summary_test_sentence"] = summarise(run_set(checker, sum_test, "sentence"), thr["sentence"], thr["sent"])
    write_json(out, res)

    # Our fixtures: thresholds come from RAGTruth training answers, never from the fixtures.
    spots, _ = spot_items()
    res["spot_checks"] = {}
    for mode in ("sentence", "whole"):
        r = run_set(checker, spots, mode)
        res["spot_checks"][mode] = {"auroc": auroc(r["scores"], r["labels"]),
                                    "at_fp05": confusion(r["scores"], r["labels"], thr[mode]["fp05"]),
                                    "at_fp10": confusion(r["scores"], r["labels"], thr[mode]["fp10"]),
                                    "at_fp20": confusion(r["scores"], r["labels"], thr[mode]["fp20"]),
                                    "at_best_f1": confusion(r["scores"], r["labels"], thr[mode]["best_f1"]),
                                    "ms_per_answer": r["ms_per_answer"]}
    write_json(out, res)

    # What to use as the documents: passages, RAGTruth's whole prompt, system text + passages,
    # or system text + question only (no documents at all).
    sub = qa_test[:cfg["variants"]]
    for it in sub:
        it["v_passages"] = it["docs"]
        it["v_ragtruth_prompt"] = it["prompt"] or it["docs"]
        it["v_system_plus_passages"] = SYSTEM + "\n\n" + it["docs"]
        it["v_system_plus_question"] = SYSTEM + "\n\nQuestion: " + it["question"]
    res["document_source"] = {"rule": f"check only when the text other than the question is at least {RULE_MIN_CHARS} characters"}
    for key in ("v_passages", "v_ragtruth_prompt", "v_system_plus_passages", "v_system_plus_question"):
        r = run_set(checker, sub, "sentence", premise_key=key)
        kept = [len(it[key]) - (len(it["question"]) if it["question"] and it["question"] in it[key] else 0)
                >= RULE_MIN_CHARS for it in sub]
        res["document_source"][key[2:]] = {
            "auroc": auroc(r["scores"], r["labels"]),
            "at_fp10": confusion(r["scores"], r["labels"], thr["sentence"]["fp10"]),
            "rule_would_check": f"{sum(kept)} of {len(sub)}", "ms_per_answer": r["ms_per_answer"]}
        write_json(out, res)

    # "Only flag contradictions, not missing details": NLI models only (the others give one score).
    if "not_contradicted" in meta.get("columns", []):
        con = Checker(folder, "int8", threads=4, column=1)
        res["contradiction_only"] = c = {}
        cthr = {}
        for mode in ("sentence", "whole"):
            tr = run_set(con, qa_train, mode)
            cthr[mode] = thresholds(tr["scores"], tr["labels"])
            if mode == "sentence":
                cthr["sent"] = thresholds(tr["sent_scores"], tr["sent_labels"])
        c["thresholds"] = {k: {a: round(b, 4) for a, b in v.items()} for k, v in cthr.items()}
        t = run_set(con, qa_test, "sentence")
        c["qa_test_sentence"] = summarise(t, cthr["sentence"], cthr["sent"])
        by_type = {}
        for it, sc in zip(qa_test, t["scores"]):
            for lt in sorted({x[2] for x in it["spans"]}):
                d = by_type.setdefault(lt, [0, 0])
                d[1] += 1
                d[0] += sc < cthr["sentence"]["fp10"]
        c["qa_test_sentence"]["caught_by_label_type_at_fp10"] = {k: f"{a} of {b}" for k, (a, b) in by_type.items()}
        c["qa_test_whole"] = summarise(run_set(con, qa_test, "whole"), cthr["whole"])
        c["summary_test_sentence"] = summarise(run_set(con, sum_test, "sentence"), cthr["sentence"], cthr["sent"])
        c["spot_checks"] = {}
        for mode in ("sentence", "whole"):
            r = run_set(con, spots, mode)
            c["spot_checks"][mode] = {"auroc": auroc(r["scores"], r["labels"]),
                                      **{f"at_{k}": confusion(r["scores"], r["labels"], cthr[mode][k])
                                         for k in ("fp05", "fp10", "fp20")}}
        del con
        write_json(out, res)

    # fp32 against int8 on the same answers.
    sub = qa_test[:cfg["fp32"]]
    a = run_set(checker, sub, "sentence")
    del checker
    b = run_set(Checker(folder, "fp32", threads=4), sub, "sentence")
    sa, sb = np.array(a["scores"]), np.array(b["scores"])
    t = thr["sentence"]["fp10"]
    res["fp32_vs_int8"] = {"n": len(sub), "auroc_int8": auroc(a["scores"], a["labels"]),
                           "auroc_fp32": auroc(b["scores"], b["labels"]),
                           "mean_abs_diff": round(float(np.abs(sa - sb).mean()), 4),
                           "same_flag_at_int8_fp10": f"{int(((sa < t) == (sb < t)).sum())} of {len(sub)}",
                           "ms_per_answer_int8": a["ms_per_answer"], "ms_per_answer_fp32": b["ms_per_answer"]}
    write_json(out, res)


def render(folder, out):
    """Inside Docker (0.1 CPU, 512 MB): embedding model + grounding model, one Volt answer."""
    folder = Path(folder)
    rec = {"stage": "start", "rss_start": rss_mb()}
    write_json(out, rec)
    from fastembed import TextEmbedding
    t0 = time.time()
    emb = TextEmbedding("BAAI/bge-small-en-v1.5", cache_dir=os.environ.get("FE_CACHE"), threads=1)
    list(emb.embed(["warm up the embedding model with one short sentence"]))
    rec.update(stage="bge loaded", bge_load_s=round(time.time() - t0, 1), rss_with_bge=rss_mb())
    write_json(out, rec)
    t0 = time.time()
    c = Checker(folder, "int8", threads=1, arena=False)
    rec.update(stage="model loaded", model_load_s=round(time.time() - t0, 1), rss_with_both=rss_mb())
    write_json(out, rec)
    spots, policy = spot_items()
    times = []
    for it in spots[:3]:
        t0 = time.time()
        _, per, _, n = check(c, policy, it["answer"], "sentence")
        times.append((round(time.time() - t0, 1), n))
        rec.update(stage=f"checked {len(times)}", answers=times, peak=peak_mb(), rss_now=rss_mb())
        write_json(out, rec)
    rec["stage"] = "done"
    write_json(out, rec)


# ---------------------------------------------------------------- report

def report(folder):
    rows = []
    for p in sorted(Path(folder).rglob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if "model" in d and "meta" in d:
            rows.append(d)
    lines = ["# Grounding study (E0)", "",
             "Thresholds are set on RAGTruth training answers so that at most 10% of normal training answers "
             "are flagged, then applied unchanged to the test answers and to our Volt fixtures.", "",
             "| model | RAGTruth QA: normal answers flagged | RAGTruth QA: answers with a problem caught | AUROC | "
             "Volt fixtures: unaltered answers flagged | Volt fixtures: altered answers caught | int8 download MB | "
             "extra memory MB next to bge |",
             "|---|---|---|---|---|---|---|---|"]
    for d in rows:
        mem = next((m for m in d.get("memory", []) if m.get("with_bge")), {})
        for label, block in (("", d), (" (contradictions only)", d.get("contradiction_only"))):
            if not block:
                continue
            qa = block.get("qa_test_sentence", {})
            fp = qa.get("at_fp10", {})
            sp = block.get("spot_checks", {}).get("sentence", {}).get("at_fp10", {})
            lines.append(f"| {d['model']}{label} | {fp.get('false_flags')} | {fp.get('caught')} | {qa.get('auroc')} | "
                         f"{sp.get('false_flags')} | {sp.get('caught')} | {d.get('download_int8_mb')} | {mem.get('extra_mb')} |")
    text = "\n".join(lines) + "\n"
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    print(text)


def emit(path, title):
    """Results as notices (readable through the public API without signing in), in parts."""
    p = Path(path)
    if not p.exists():
        notice(title, "no result file")
        return
    text = json.dumps(json.loads(p.read_text(encoding="utf-8")), separators=(",", ":"), ensure_ascii=True)
    parts = [text[i:i + 3000] for i in range(0, len(text), 3000)][:9]
    for i, part in enumerate(parts, 1):
        notice(f"{title} {i}/{len(parts)}", part)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("export"); a.add_argument("model", choices=MODELS); a.add_argument("--out", required=True)
    a = sub.add_parser("measure"); a.add_argument("model", choices=MODELS); a.add_argument("--dir", required=True)
    a.add_argument("--data", required=True); a.add_argument("--size", choices=SIZES, default="smoke")
    a.add_argument("--out", required=True)
    a = sub.add_parser("rss"); a.add_argument("dir"); a.add_argument("variant"); a.add_argument("arena", type=int)
    a.add_argument("bge", type=int)
    a = sub.add_parser("render"); a.add_argument("--dir", required=True); a.add_argument("--out", required=True)
    a = sub.add_parser("report"); a.add_argument("--dir", required=True)
    a = sub.add_parser("emit"); a.add_argument("path"); a.add_argument("--title", required=True)
    args = ap.parse_args()
    if args.cmd == "export":
        export(args.model, args.out)
    elif args.cmd == "measure":
        measure(args.model, args.dir, args.data, args.size, args.out)
    elif args.cmd == "rss":
        rss_probe(args.dir, args.variant, bool(args.arena), bool(args.bge))
    elif args.cmd == "render":
        render(args.dir, args.out)
    elif args.cmd == "report":
        report(args.dir)
    else:
        emit(args.path, args.title)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        lines = traceback.format_exc().strip().splitlines()
        # logs need a sign-in; an annotation can be read through the public API
        keep = lines if len(lines) <= 40 else lines[:15] + ["..."] + lines[-25:]
        text = "\n".join(keep).replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::error title=study {' '.join(sys.argv[1:3])}::{text}", flush=True)
        raise
