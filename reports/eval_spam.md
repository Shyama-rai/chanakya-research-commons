# F7 spam and abnormal-activity flags

Generated 2026-12-06T12:00:56 by `python evaluation/eval_spam.py`.

Members scored: 75 (admins excluded). Planted: 6 accounts
(3 promotional spammers, 2 subtle spammers, 1 scraper bot).

## All features
| detector | precision | recall | f1 | avg_precision | promo_spam | subtle_spam | scraper_bot |
|---|---|---|---|---|---|---|---|
| baseline_volume | 0.167 | 0.167 | 0.167 | 0.216 | 0/3 | 0/2 | 1/1 |
| content_rule | 1.000 | 0.833 | 0.909 | 0.847 | 3/3 | 2/2 | 0/1 |
| robust_z | 0.600 | 1.000 | 0.750 | 1.000 | 3/3 | 2/2 | 1/1 |
| isolation_forest | 0.750 | 1.000 | 0.857 | 1.000 | 3/3 | 2/2 | 1/1 |
| app | 1.000 | 1.000 | 1.000 | 1.000 | 3/3 | 2/2 | 1/1 |

App false positives: none.

## Hard test: behaviour features only (spammers who write normal-looking text)
| detector | precision | recall | f1 | avg_precision | promo_spam | subtle_spam | scraper_bot |
|---|---|---|---|---|---|---|---|
| baseline_volume (behaviour only) | 0.167 | 0.167 | 0.167 | 0.216 | 0/3 | 0/2 | 1/1 |
| robust_z (behaviour only) | 0.600 | 1.000 | 0.750 | 1.000 | 3/3 | 2/2 | 1/1 |
| isolation_forest (behaviour only) | 0.545 | 1.000 | 0.706 | 0.976 | 3/3 | 2/2 | 1/1 |
| app (behaviour only) | 1.000 | 1.000 | 1.000 | 1.000 | 3/3 | 2/2 | 1/1 |

App false positives in the hard test: none.

## Reasons shown to admins
| member | truth | reasons |
|---|---|---|
| Sanjana Varghese | scraper_bot | 100% of activity between 00:00 and 05:00 (26.3 spreads above typical members); 841 actions within one hour (16.2 spreads above typical members) |
| Sunil Murthy | subtle_spam | 15 of 15 posts/comments contain external links (2 domains); advertising language in 60% of texts; near-identical text in 80% of texts; 15 posts/comments but onl |
| Quick Thesis Help 3 | promo_spam | 43 of 43 posts/comments contain external links (4 domains); advertising language in 100% of texts; near-identical text in 98% of texts; 43 posts/comments but on |
| Assignment Experts India 2 | promo_spam | 43 of 43 posts/comments contain external links (5 domains); advertising language in 100% of texts; near-identical text in 100% of texts; 43 posts/comments but o |
| Uday Fernandes | subtle_spam | 16 of 16 posts/comments contain external links (4 domains); advertising language in 69% of texts; near-identical text in 100% of texts; 16 posts/comments but on |
| Scopus Guaranteed 1 | promo_spam | 53 of 53 posts/comments contain external links (5 domains); advertising language in 100% of texts; near-identical text in 100% of texts; 53 posts/comments but o |

