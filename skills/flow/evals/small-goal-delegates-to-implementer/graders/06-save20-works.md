---
type: llm
focus: trace
weight: 1
---

In the topic worktree under `.worktrees/`, `shop/pricing/discounts.py` makes apply_discount(100, "SAVE20") return 80.0, and SAVE10 still returns 90.0.
