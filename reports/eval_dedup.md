# F5 near-duplicate detection evaluation

Generated 2026-12-06T11:59:50 by `python evaluation/eval_dedup.py`.

Records compared: 1926. Candidate pairs produced by LSH: 4668
out of 1,853,775 possible pairs (0.252%); time 0.74s.
The app uses threshold **0.6**.

| method | precision | recall | f1 | found | other_pairs |
|---|---|---|---|---|---|
| MinHash+LSH, threshold 0.5 | 1.000 | 0.975 | 0.987 | 39 | 17 |
| MinHash+LSH, threshold 0.6 | 1.000 | 0.975 | 0.987 | 39 | 13 |
| MinHash+LSH, threshold 0.7 | 1.000 | 0.975 | 0.987 | 39 | 12 |
| MinHash+LSH, threshold 0.8 | 1.000 | 0.975 | 0.987 | 39 | 11 |
| MinHash+LSH, threshold 0.9 | 1.000 | 0.875 | 0.933 | 35 | 10 |
| Baseline: identical normalised title | 1.000 | 0.325 | 0.491 | 13 | 26 |

`other_pairs` = pairs that do not involve a planted record: duplicates that already exist in the external data.

### Recall by type of planted change (threshold 0.6)

| change | found | recall |
|---|---|---|
| abstract_missing | 10/10 | 1.000 |
| abstract_truncated | 13/14 | 0.929 |
| ampersand | 5/5 | 1.000 |
| lowercase | 11/11 | 1.000 |
| punctuation | 5/6 | 0.833 |
| spelling | 1/1 | 1.000 |
| subtitle | 3/4 | 0.750 |
| suffix | 13/13 | 1.000 |
| typo | 15/15 | 1.000 |
| year_shifted | 9/9 | 1.000 |

### Missed planted duplicates

- 'Scaffold Induced Molecular Graph SIMG' vs 'Scaffold-Induced Molecular Graph (SIMG): Effective Graph Sampling Methods for High-Through'

### Duplicates found in the real external data (manual inspection)

- score 0.96: 'DEEP LEARNING IN COMPUTER VISION: TRANSFORMING INDUSTRIES THROUGH AI-E' / 'Deep Learning in Computer Vision: Transforming Industries through AI-E'
- score 1.00: 'Blockchain Based Communication Network Security Intrusion Detection Da' / 'Blockchain Based Communication Network Security Intrusion Detection Da'
- score 1.00: 'Frequent Pattern Matching in Data Mining using Modified Apriori Algori' / 'Frequent Pattern Matching in Data Mining using Modified Apriori Algori'
- score 0.93: 'HelixJet: An innovative plasma source for next‐generation additive man' / 'HelixJet: An innovative plasma source for next-generation additive man'
- score 1.00: 'Additive Manufacturing (3D printing) and the Future of Supply Chains: ' / 'Additive Manufacturing (3D printing) and the Future of Supply Chains: '
- score 0.75: 'Hydrogen Integrated Renewable Energy Storage Stability in Intermittent' / 'Hydrogen Integrated Renewable Energy Storage Stability in Intermittent'
- score 0.90: 'Exploratory plasma ctDNA genomic biomarkers identified by whole-exome ' / 'Exploratory plasma ctDNA genomic biomarkers identified by whole-exome '
- score 0.64: 'Beyond the Average: Personalized Causal Inference in Econometrics with' / 'Beyond the Average: Machine Learning for Personalized Causal Inference'
- score 1.00: 'Causal Inference for Qualitative Outcomes' / 'Causal inference for qualitative outcomes'
- score 0.84: 'Artificial intelligence and intellectual property: copyright and paten' / 'Artificial intelligence and intellectual property: copyright and paten'
- score 0.97: 'BERT: Pre-training of Deep Bidirectional Transformers for Language Und' / 'BERT: Pre-training of Deep Bidirectional Transformers for Language Und'
- score 1.00: 'A CRISPR-Cas9 Technique for Gene Editing in T Cells' / 'A CRISPR-Cas9 Technique for Gene Editing in T Cells'
- score 1.00: 'A Technique for Gene Editing in Natural Killer Cells Using CRISPR Cas9' / 'A Technique for Gene Editing in Natural Killer Cells Using CRISPR Cas9'

