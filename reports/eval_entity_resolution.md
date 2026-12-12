# F5 author entity resolution evaluation

Generated 2026-12-06T11:59:51 by `python evaluation/eval_entity_resolution.py`.

Mentions evaluated: 150 author mentions on 40 duplicate papers.
`changed` = the name was rewritten (the hard case); `unchanged` = written exactly as in the original.

| method | mentions | correct | wrong | unlinked | precision | recall |
|---|---|---|---|---|---|---|
| model | changed | 116 | 0 | 5 | 1.000 | 0.959 |
| model | unchanged | 29 | 0 | 0 | 1.000 | 1.000 |
| baseline | changed | 17 | 0 | 104 | 1.000 | 0.140 |
| baseline | unchanged | 28 | 0 | 1 | 1.000 | 0.966 |

* **model**: blocking on surname keys -> name compatibility (initials, reversed order, missing middle
  names, split surnames) + co-author overlap + topic overlap; links only confident, unambiguous matches.
* **baseline**: link only when the normalised full name matches exactly one known author.

Precision = correct / linked. Recall = correct / all mentions. Leaving a mention unlinked is preferred
over a wrong link.

### Examples of resolved variants

- `J. Spiess` -> Jann Spiess (score 0.95)
- `L. Ashton` -> Lorna Ashton (score 0.95)
- `Ihtesham Rehman` -> Ihtesham Ur Rehman (score 0.95)
- `Z. Zhang` -> Zhixia Zhang (score 0.95)
- `Cao, Yang` -> Yang Cao (score 1.00)
- `Z Cui` -> Zhihua Cui (score 0.95)
- `W. Zhang` -> Wensheng Zhang (score 0.95)
- `Chen, Jinjun` -> Jinjun Chen (score 1.00)
- `S. M. Musa` -> Sarhan M. Musa (score 0.95)
- `C Akujuobi` -> Cajetan M. Akujuobi (score 0.95)
- `Jiang, Xue` -> Xue Feng Jiang (score 0.95)
- `W. Wang` -> Weiren Wang (score 0.95)

### Wrong links

None

