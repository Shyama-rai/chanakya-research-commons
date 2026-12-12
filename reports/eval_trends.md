# F7 trend and spike detection

Generated 2026-12-06T12:00:54 by `python evaluation/eval_trends.py`.

Planted spikes: fintech (06 Jul), crispr (17 Aug), ai-regulation (12 Oct).
Tuning period 15 May - 31 Jul (fintech); test period 1 Aug onwards (crispr, ai-regulation).
Daily activity = capped activity units per topic (at most 3 per member per day).

## Spike detectors (each tuned on the tuning period only)
| method | smooth_days | threshold | min_count | tune_recall | tune_unplanted | test_recall | test_precision | test_unplanted | test_delay_days |
|---|---|---|---|---|---|---|---|---|---|
| static | 1 | 5 | 10 | 1.000 | 0 | 1.000 | 0.222 | 7 | 0.000 |
| zscore | 3 | 8 | 10 | 1.000 | 0 | 1.000 | 0.667 | 1 | 0.000 |
| ewma | 3 | 6 | 20 | 1.000 | 0 | 1.000 | 0.667 | 1 | 0.000 |
| robust (app) | 3 | 10 | 20 | 1.000 | 0 | 1.000 | 0.667 | 1 | 0.500 |

`static` = day count compared with the topic's overall average (a naive baseline that also looks into the
future). `zscore` = mean/standard deviation of the previous 28 days. `ewma` = exponentially weighted mean
and variance. `robust` = median/MAD of the previous 28 days (the app).

## App settings over the whole period
Settings: robust, smoothing 3 days, threshold 10.0,
minimum 20 units. Recall 1.00, 4 alerts,
1 unplanted, mean delay 0.6666666666666666 days.
Unplanted alerts: natural-language-processing 10 Oct.

## Ablation (test period, app settings)
| variant | recall | alerts | unplanted | precision |
|---|---|---|---|---|
| app: cap 3/member/day, spam excluded | 1.000 | 3 | 1 | 0.667 |
| no per-member cap | 1.000 | 4 | 2 | 0.500 |
| spam accounts included, no cap | 1.000 | 17 | 15 | 0.118 |
| spam accounts included, with cap | 1.000 | 3 | 1 | 0.667 |

## Trending topics during the planted spikes (7-day window)
| spike | day_of_spike | trending_rank | top3 |
|---|---|---|---|
| fintech | 3 | 1 | fintech, crispr, supply-chain |
| fintech | 6 | 1 | fintech, robotics, cybersecurity |
| crispr | 3 | 1 | crispr, computer-vision, recommender-systems |
| crispr | 6 | 1 | crispr, drug-discovery, ai-regulation |
| ai-regulation | 3 | 1 | ai-regulation, natural-language-processing, recommender-systems |
| ai-regulation | 6 | 1 | ai-regulation, recommender-systems, machine-learning |

## Trending searches: stream sketches vs exact counting
Stream: 3181 searches, 1361 distinct normalised queries.

| structure | counters | mean_abs_error | max_error | bound_e/w*N | never_under |
|---|---|---|---|---|---|
| Count-Min 68x5 | 340 | 30.649 | 68 | 127.100 | True |
| Count-Min 136x5 | 680 | 12.018 | 29 | 63.600 | True |
| Count-Min 272x5 | 1360 | 4.334 | 16 | 31.800 | True |
| Count-Min 544x5 | 2720 | 1.212 | 10 | 15.900 | True |

| structure | counters | top10_recall_own_counts | top10_recall_ranked_by_count_min (app) |
|---|---|---|---|
| Space-Saving k=50 | 50 | 0.200 | 0.500 |
| Space-Saving k=100 | 100 | 0.200 | 0.800 |
| Space-Saving k=200 | 200 | 0.900 | 0.700 |
| Space-Saving k=400 | 400 | 1.000 | 0.700 |

The app keeps k=200 Space-Saving candidates and a 272x5 Count-Min Sketch. On this small stream the memory saving is
modest (1,560 counters vs 1361 distinct queries); the benefit grows with the stream, because
the summaries stay the same size however many searches arrive.

