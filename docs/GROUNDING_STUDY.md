# Grounding study: a small model to flag answers the documents don't support

**Result (1 Jan 2027): not good enough to ship, so it is not in ShiftLens.** On our own demo bot's
answers, every model that caught anything also flagged most of the normal answers, even at its
strictest setting. Nothing we tried fixed that (below). ShiftLens keeps the sampled spot-check it
already has (an LLM judge, see [SCORECARD.md](SCORECARD.md#spot-checks-per-model)).

What we wanted: a small model that runs on the CPU next to the embedding model (hosted, or on your
own computer in local mode) and flags an answer when the documents your bot retrieved don't
support it. Every number below was measured on GitHub Actions runners, one runner per model, with
the code in `scripts/grounding_study/` and `.github/workflows/grounding-study.yml`
(run of commit 4d72934).

## How it was measured

- **Models** (only licences that allow commercial use): HHEM-2.1-Open (Apache 2.0),
  MiniCheck RoBERTa-Large, DeBERTa-v3-Large and Flan-T5-Large (MIT), and two NLI cross-encoders,
  nli-deberta-v3-xsmall and -base (Apache 2.0). Each was exported to ONNX and quantised to int8 on
  the runner, then measured with onnxruntime, tokenizers and numpy only, the way ShiftLens would run
  it (no torch or transformers).
- **RAGTruth** question answering: thresholds set on 300 training answers, results on 900 held-out
  answers (740 normal, 160 with a problem marked by RAGTruth's annotators). Also 300 RAGTruth
  summaries (238 normal, 62 with a problem).
- **Our own bot**: the Volt support bot's spot-check fixtures, 20 unchanged answers and 20 with
  one policy fact changed (for example 30-day returns became 60-day), checked against Volt's policy
  text.
- **Three strictness settings**, fixed on RAGTruth training answers before looking at any test
  answer: the threshold at which about 5%, 10% or 20% of normal training answers are flagged.
- Each answer was checked both whole and sentence by sentence (an answer is flagged when its
  worst sentence is).
- **Ranking score** (AUROC): how often a problem answer scores as riskier than a normal one.
  0.5 is guessing, 1.0 is perfect.

## Results: false flags on normal answers first

RAGTruth question answering, held-out answers, sentence by sentence:

| model | 5% setting: normal flagged | 5% setting: problems caught | 10% setting: normal flagged | 10% setting: problems caught | ranking score |
|---|---|---|---|---|---|
| HHEM | 41 of 740 (6%) | 70 of 160 (44%) | 67 of 740 (9%) | 87 of 160 (54%) | 0.82 |
| MiniCheck-RoBERTa | 27 of 740 (4%) | 72 of 160 (45%) | 47 of 740 (6%) | 85 of 160 (53%) | 0.86 |
| MiniCheck-DeBERTa | 44 of 740 (6%) | 52 of 160 (32%) | 95 of 740 (13%) | 71 of 160 (44%) | 0.77 |
| MiniCheck-Flan-T5 | 31 of 740 (4%) | 51 of 160 (32%) | 82 of 740 (11%) | 82 of 160 (51%) | 0.81 |
| NLI xsmall | 22 of 740 (3%) | 8 of 160 (5%) | 60 of 740 (8%) | 20 of 160 (12%) | 0.62 |
| NLI base | 14 of 740 (2%) | 2 of 160 (1%) | 25 of 740 (3%) | 4 of 160 (2%) | 0.52 |

On RAGTruth, the best two catch about half the problem answers while flagging 4-9% of normal ones.

Our own bot (Volt), strictest setting (5%), whole answers:

| model | normal answers flagged | changed answers caught | ranking score |
|---|---|---|---|
| HHEM | **14 of 20** | 18 of 20 | 0.75 |
| MiniCheck-RoBERTa | **17 of 20** | 20 of 20 | 0.60 |
| MiniCheck-DeBERTa | **10 of 20** | 15 of 20 | 0.66 |
| MiniCheck-Flan-T5 | **9 of 20** | 16 of 20 | 0.69 |
| NLI xsmall | 4 of 20 | 7 of 20 | 0.70 |
| NLI base | 3 of 20 | 5 of 20 | 0.72 |

Sentence by sentence, the same setting: HHEM 15 of 20 normal flagged (18 caught), RoBERTa 15 of 20
(20 caught), DeBERTa 17 of 20 (18), Flan-T5 9 of 20 (11), NLI xsmall 2 of 20 (4), NLI base 0 of 20
(0). The four models that catch the changed answers flag half or more of the normal ones; the two
that flag few normal answers also catch few changed ones. The best ranking score on Volt is 0.75:
about one time in four a normal answer looks riskier than a changed one.

RAGTruth summaries, sentence by sentence, 5% setting (normal flagged, then problems caught): HHEM
32 of 238 (13%) and 26 of 62; RoBERTa 13 of 238 (5%) and 19 of 62; DeBERTa 7 of 238 (3%) and 13 of
62; Flan-T5 4 of 238 (2%) and 8 of 62; NLI xsmall 5 of 238 (2%) and 0 of 62; NLI base 109 of 238
(46%) and 23 of 62.

## What we tried to fix it

| fix | result |
|---|---|
| Check sentence by sentence instead of the whole answer | Not a fix. On Volt it ranks worse for HHEM (0.62 against 0.75 whole); on RAGTruth slightly better (54% caught against 49%, both at about 10% false flags). |
| A stricter threshold | Not a fix. The strictest setting measured still flags 14 of 20 (HHEM) and 17 of 20 (RoBERTa) normal Volt answers. |
| Flag only what the documents contradict, not what they leave out (NLI models) | False flags drop (1 of 20 on Volt for xsmall), but so does everything else: Volt 0 to 4 of 20 caught, RAGTruth 6% caught at 5% false flags. |
| Which text counts as the documents | Must be the retrieved passages. With only the system prompt and the question, HHEM flags 119 of 127 normal RAGTruth answers, so a check could only run when real documents are present (at least 300 characters besides the question). |

What kind of problem the models catch (RAGTruth, 10% setting, HHEM): 69 of 109 clear unsupported
additions, 26 of 40 subtle ones, but only **2 of 26 answers that contradict their documents**. The
other models caught 1 to 6 of those 26. These models mostly notice extra claims, not wrong ones.

## Size, memory and speed

| model | int8 download | extra memory next to the embedding model | 0.1 CPU / 512 MB container (like Render free) |
|---|---|---|---|
| HHEM | 113 MB | +256 MB | ran: peak 444 MB, about 1.7 s per answer |
| NLI xsmall | 96 MB | +387 MB | finished, but peaked at 558 MB, above the 512 MB limit |
| NLI base | 253 MB | +662 MB | out of memory |
| MiniCheck-RoBERTa | 361 MB | +685 MB | out of memory |
| MiniCheck-DeBERTa | 650 MB | +1,529 MB | out of memory |
| MiniCheck-Flan-T5 | 788 MB | +1,323 MB | out of memory |

Even HHEM would not fit on the hosted service: the running app already uses about 335 MB.
Quantising to int8 costs some accuracy: on 100 RAGTruth answers HHEM's ranking score was 0.97 in
full precision and 0.92 in int8 (the same flag on 90 of 100).

## Limits

- **Volt is only 20 + 20 answers.** 14 of 20 normal answers flagged could be anywhere from about
  48% to 85% with more answers (95% interval); even the low end is far too many for an alert.
- **Some "normal" Volt answers do add details the policy text doesn't state** (for example "refund
  in 7-10 business days"). A strict checker is not wrong to notice them, so part of the false flags
  comes from the test's labels. But a real bot's answers look like this too, and a check that flags
  most of them is noise.
- The thresholds come from RAGTruth, not from each bot. Setting a threshold from each bot's own
  normal answers is untested; it may be measured later, as a separate study, before any product
  code.
- One run per model. Timings are from shared runners.

## Data and licences

- **RAGTruth** (github.com/ParticleMedia/RAGTruth): the annotations are under the MIT licence
  (checked 1 Jan 2027). Its passages come from MS MARCO, Yelp and news sites, some under
  non-commercial terms. We used it for measuring only: downloaded on the runner, never committed
  to this repository, and only our counts left the runner. No answer or passage text is printed
  or stored.
- **Volt fixtures**: our own, in this repository (`scripts/m14_scorecard.py`).
- **Models**: downloaded on the runners only, at pinned revisions: HHEM de9a5e6ba9 (tokenizer
  google/flan-t5-base, Apache 2.0), MiniCheck RoBERTa 74c8919647, DeBERTa 2f2d01a54f,
  Flan-T5 96eafd01ce, NLI xsmall a150876415, NLI base 6c749ce342.
