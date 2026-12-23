# 03 Account Scorer

**Objective:** score accounts on the 100-point rubric; pass at or above `MIN_ACCOUNT_SCORE` (60).
**Code:** `agents/agent_03_scorer.py`, weights in `config.SCORE_WEIGHTS`.
**Weights:** imports denim offshore 25, volume fit 20, burned signal 20, men's jeans core 15, segment fit 10, verified contact 10.
**Rules:** any disqualifier rejects. Before a contact is verified the score is scaled to the 90-point max.
**Edge cases:** if too few accounts pass, loosen via the weekly report's suggestions, not by editing weights ad hoc. Changing weights needs a note here.
