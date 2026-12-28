# False-alarm study (measurement only)

Run on 28 Dec 2026 with `python scripts/false_alarm_study.py --shuffles 30` (raw numbers:
`docs/false_alarm_study.json`). **No production rule was changed**: each option is applied inside the
study process only.

## How it was measured

- **Normal traffic.** For each of the 3 generated answer sets (seeds 1-3, the Volt support persona),
  30 different orders of its 400 normal answers: the first 300 are the bot's history, the next 100
  are normal traffic, one a minute. That is 90 test bots, each at about 1 day and about 7 days of
  history (the same spacing as the scorecard). Any incident after the bot is ready is a false one.
- **Real changes.** The scorecard's change scenarios (3 seeds x 2 history lengths): the answer at
  which the incident opened, or not found within 100 answers.
- Every answer goes through `shiftlens.engine.pipeline` on SQLite with a simulated clock, as the
  scorecard does. No AI calls.

**Limits.** The 90 test bots are reshuffles of only 3 generated answer sets for one bot persona,
so they are not independent; read the counts as a strong signal, not a precise rate. More truly
different test bots need new answer sets: each one costs a day of the Groq free-tier token budget
(the same budget investigations use), or real traffic from bots other than Volt. Reshuffles cost only
CPU time (about a minute per option for 90 bots).

## Why seed 2 raised a false incident in the scorecard

The distance drift alarm ("answers drifting from normal"). Seed 2 became ready with the smallest
baseline (40 answers). Its normal traffic then brought three answers in a row to a kind of question it
had never seen ("What are your support hours for washing machine / microwave issues?"): distances
0.39-0.41 against a usual 0.28 (z = 2.3 to 3.1), so the alarm's running sum passed its limit (5) at
answer 7. Seeds 1 and 3 also got unseen questions, but similar answers existed in their history.

**The root cause shown by this study:** the drift alarm learns what a normal distance is from the
baseline answers measured against each other. Bots repeat questions, so those distances are small;
an ordinary answer to a question the baseline does not contain is farther away, and normal traffic
alone pushes the alarm up. That is why more than half of the reshuffled test bots raised one.

## Results

Detection columns: the answer at which the incident opened (worst case of 6 runs, or found count and
median). "·" separates about 1 day and about 7 days of history.

| option | what it changes | test bots with a false incident, of 90 (1 · 7 days) | false incidents per 1,000 normal answers (1 · 7) | prompt change with version: latest | model swap: latest | no version label, 1 day | no version label, 7 days | topic shift, median (1 · 7) | slow drift, median (1 · 7) |
|---|---|---|---|---|---|---|---|---|---|
| current rules | production today | 53 · 49 | 3.8 · 4.1 | 10 | 30 | 1 of 3, median 41 | 3 of 3, median 10 | 5 · 3 | 25 · 15 |
| drift threshold 7 | distance CUSUM decision limit h 5 -> 7 | 29 · 24 | 1.4 · 1.7 | 10 | 30 | 1 of 3, median 68 | 3 of 3, median 13 | 5 · 4 | 25 · 25 |
| drift threshold 10 | distance CUSUM decision limit h 5 -> 10 | 11 · 10 | 0.6 · 0.4 | 10 | 30 | 1 of 3, median 75 | 3 of 3, median 19 | 9 · 5 | 25 · 25 |
| drift needs 3 flagged | a drift alarm opens an incident only with >= 3 flagged answers in 30 min | 20 · 13 | 0.8 · 0.4 | 10 | 30 | 0 of 3, median - | 1 of 3, median 50 | 7 · 7 | 25 · 25 |
| drift needs 5 flagged | a drift alarm opens an incident only with >= 5 flagged answers in 30 min | 6 · 5 | 0.2 · 0.2 | 10 | 30 | 0 of 3, median - | 1 of 3, median 72 | 9 · 9 | 25 · 25 |
| learn 60 answers | ready needs >= 60 answers (the starting anchor is bigger) | 44 · 47 | 2.8 · 2.5 | 10 | 30 | 2 of 3, median 59 | 3 of 3, median 10 | 4 · 3 | 25 · 15 |
| learn 100 answers | ready needs >= 100 answers (the starting anchor is bigger) | 28 · 39 | 1.4 · 2.1 | 10 | 30 | 2 of 3, median 20 | 3 of 3, median 9 | 4 · 3 | 25 · 15 |
| delay 6 h | newer answers join the baseline after 6 h instead of 24 h | 50 · 53 | 3.8 · 4.4 | 10 | 30 | 3 of 3, median 10 | 3 of 3, median 9 | 4 · 3 | 16 · 15 |
| delay 1 h | newer answers join the baseline after 1 h instead of 24 h | 55 · 55 | 3.8 · 4.5 | 10 | 30 | 3 of 3, median 9 | 3 of 3, median 8 | 3 · 3 | 15 · 15 |
| delay 6 h + drift needs 3 | both | 14 · 15 | 0.6 · 0.5 | 10 | 30 | 1 of 3, median 28 | 2 of 3, median 55 | 7 · 5 | 25 · 25 |
| delay 6 h + drift threshold 7 | both | 28 · 21 | 1.5 · 1.6 | 10 | 30 | 3 of 3, median 14 | 3 of 3, median 11 | 4 · 4 | 25 · 25 |
| delay 6 h + drift threshold 10 | both | 11 · 10 | 0.5 · 0.4 | 10 | 30 | 3 of 3, median 19 | 3 of 3, median 17 | 5 · 4 | 25 · 25 |
| drift calibrated on unseen answers | drift's normal distance: every 3rd baseline answer vs the rest | 17 · 15 | 0.8 · 0.9 | 10 | 30 | 0 of 3, median - | 3 of 3, median 26 | 6 · 4 | 15 · 25 |
| unseen calibration + delay 6 h | both | 14 · 11 | 0.6 · 0.7 | 10 | 30 | 3 of 3, median 26 | 3 of 3, median 27 | 4 · 4 | 25 · 15 |
