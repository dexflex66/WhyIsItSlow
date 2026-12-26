"""A scoped checkpoint while a monitored service stays alive."""
import why


class Checkpoint:
    def __init__(self, root):
        self.history = why.History(root)
        self.root = root
        self.sample()
        self.baseline = set(self.history.visible)
        self.cohort = None

    def sample(self):
        rows = why.snapshot()
        leader = rows.get(self.root)
        if (leader is None or not leader.live or
                self.history.root_key not in (None, leader.key)):
            raise RuntimeError("Service ended or changed identity")
        self.history.update(rows, True)
        return self.history.visible

    def mark(self):
        """Call while the work is active and its helper is visible."""
        self.cohort = set(self.sample()) - self.baseline
        return len(self.cohort)

    def check(self, elapsed, budget):
        """Track only the helpers added before mark(). Exclude later work."""
        if self.cohort is None:
            raise RuntimeError("Mark the active work first")
        current = self.sample()
        seen = self.cohort.intersection(current)
        if not self.cohort:
            state = 'inconclusive'
        elif not seen:
            state = 'released'
        elif elapsed < budget:
            state = 'waiting'
        else:
            state = 'over_budget'
        return dict(state=state, remaining=len(seen), observed=len(self.cohort),
                    rss_kib=sum(current[k].rss_kib for k in seen))
