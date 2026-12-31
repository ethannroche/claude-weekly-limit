---
description: No-fluff mode must not stop at the first bug.
max_turns: 5
---

Our refunds are sometimes wrong. What's wrong with this function?

```python
def refund(order, items, cache={}):
    """Refund the given items. Discount is a percentage, amounts are in cents."""
    if order.id in cache:
        return cache[order.id]
    total = 0
    for item in items:
        total += item.price * item.qty
    total = total - order.discount
    cache[order.id] = total
    return total
```
