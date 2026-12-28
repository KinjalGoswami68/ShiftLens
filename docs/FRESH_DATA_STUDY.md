# Fresh-data check of the false-alarm candidates (measurement only)

Run on 28 Dec 2026 with `python scripts/fresh_data_study.py --shuffles 15` (raw numbers:
`docs/fresh_data_study.json`). No production rule was changed. The three candidates were fixed before
this data was used: (a) today's rules, (b) 6-hour delay + drift threshold 10, (c) the drift alarm
measured on unseen answers + 6-hour delay.

**Data.** The Bitext customer-support dataset, "Bitext Sample Customer Support Training Dataset (27K
responses), v11", (c) Bitext Innovations, 2024: https://huggingface.co/datasets/bitext/Bitext-customer-support-llm-chatbot-training-dataset
Licence: CDLA-Sharing-1.0 (https://cdla.dev/sharing-1-0/). The script downloads it into `external/`
(in .gitignore, never committed) and checks its SHA-256. Only measurements are published here; the
licence puts no conditions on publishing results (section 3.5). Republishing the data itself would
have to be under CDLA-Sharing-1.0 with Bitext's credit (section 3.1), which this repo does not do. 26,872 generated,
linguist-curated question/answer pairs. Six test bots by topic: accounts; orders; refunds +
cancellations; invoices + payments; delivery + shipping; contact + feedback + subscriptions.
Normal traffic: 15 orders of each bot's 400 normal answers, 90 runs per history length (about 1 and
about 7 days). Changes (fixed texts, written down before the first run): a sale sentence appended to
every answer (prompt change with and without a version label), another bot's topic (topic shift), a
fixed deflecting answer rising 0 -> 100% over 100 answers (fast drift), and the sale sentence rising
0 -> 100% over 12 hours at one answer every 5 minutes, no version label (slow change over hours).
No model swap (it would need an AI call). Detection: the answer at which the incident opened, of 6 bots.

**Limits.** Generated, templated text (placeholders such as `{{Order Number}}`, similar phrasing
within a topic), not real traffic; the changes were made by us; reshuffles of one bot's answers are
not independent. A second check, independent of the Volt fixtures, not proof.

| candidate | test runs with a false incident, of 90 (1 · 7 days) | false incidents per 1,000 normal answers (1 · 7) | prompt change with version: latest | no version label (1 · 7) | topic shift, median (1 · 7) | fast drift, median (1 · 7) | slow change over 12 h (1 · 7) |
|---|---|---|---|---|---|---|---|
| a. current rules | 46 · 64 | 3.2 · 4.9 | 10 | 5 of 6, median 19 · 6 of 6, median 5.5 | 3 · 2 | 24 · 22 | 6 of 6, median 93 answers (~7.8 h) · 6 of 6, median 43 answers (~3.6 h) |
| b. 6-hour delay + drift threshold 10 | 12 · 15 | 0.5 · 0.5 | 10 | 6 of 6, median 13 · 6 of 6, median 11 | 3.5 · 3 | 25 · 25 | 6 of 6, median 91 answers (~7.6 h) · 6 of 6, median 84 answers (~7.0 h) |
| c. unseen calibration + 6-hour delay | 34 · 32 | 1.6 · 2.1 | 10 | 6 of 6, median 8.5 · 6 of 6, median 7.5 | 2 · 2 | 25 · 22 | 5 of 6, median 94 answers (~7.8 h) · 6 of 6, median 84 answers (~7.0 h) |
