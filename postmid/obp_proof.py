"""Finite verification of the guarded online bounds. Integer sizes only."""
import argparse
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path

import numpy as np
from agent_skill_loop.interface_design import obp_v2 as v


@dataclass(frozen=True)
class State:
    # Slot creation order. Zero reference load denotes an extra physical bin.
    shadow: tuple = ()
    physical: tuple = ()
    active: tuple = ()

    def counts(self):
        e = self.shadow.count(0)
        b = len(self.shadow) - e
        a = len(self.active)
        return b, a, e, self.physical.count(0)

    def check(self, q, k):
        b, a, e, u = self.counts()
        assert a == b + e - u and 0 <= e <= k
        assert -e <= b - a <= max(e - 1, 0)
        assert sum(self.physical) == sum(self.shadow)
        assert set(self.active) == {j for j, x in enumerate(self.physical) if x}
        assert all(0 <= x <= (y or q) <= q for x, y in zip(self.physical, self.shadow, strict=True))
        loads = sorted(x for x in self.shadow if x)
        assert b < 2 or sum(loads[:2]) > q
        slack = sum((self.shadow[i] or q) - self.physical[i] for i in self.active)
        assert sum(loads[:u]) <= e * q - slack
        if q % 2 == 0:
            assert (u * (q + 2) <= 2 * (e * q - slack + 1)) or u < 2

    def moves(self, w, q, k, forced=False):
        # Independent load formulation. The reference first deposits w.
        ref, phys = list(self.shadow), list(self.physical)
        j = max((i for i, y in enumerate(ref) if 0 < y <= q-w),
                key=ref.__getitem__, default=len(ref))
        if j == len(ref):
            ref.append(0)
            phys.append(0)
        ref[j] += w
        actions = [i for i in self.active if phys[i] + w <= (ref[i] or q)]
        if not actions or not forced:
            virtual = j if not phys[j] else next(
                (i for i, y in enumerate(ref) if not phys[i] and y >= w), None)
            if virtual is not None:
                actions.append(virtual)
            elif ref.count(0) < k:
                actions.append(len(ref))
        for i in actions:
            x, y = phys.copy(), ref.copy()
            if i == len(x):
                x.append(0)
                y.append(0)
            active = self.active if x[i] else self.active + (i,)
            x[i] += w
            yield j, i, State(tuple(y), tuple(x), active)


def enumerate_states(q, n, k, forced):
    level = Counter({State(): 1})
    rows = []
    for t in range(1, n+1):
        following = Counter()
        for state, paths in level.items():
            for w in range(1, q+1):
                options = list(state.moves(w, q, k, forced))
                assert options
                if forced or k == 0:
                    assert len(options) == 1 and options[0][0] == options[0][1]
                for j, i, successor in options:
                    successor.check(q, k)
                    following[successor] += paths
        level = following
        gains = [b-a for b, a, _, _ in map(State.counts, level)]
        rows.append(dict(t=t, states=len(level), paths=sum(level.values()),
                         streams=q**t, min_gain=min(gains), max_gain=max(gains)))
    return dict(q=q, n=n, k=k, forced=forced, layers=rows)


def tight_rule(*f):
    # For x<1/2 prefer a new slot, then the largest physical residual.
    # Otherwise choose the oldest feasible physical bin.
    return f[1] + 2*f[-1] if f[0][0] < .5 else -f[-1]


def family(k):
    q = 4*k-1
    prefix = ([2*k-1] + [2]*k)*(k-1)
    items = prefix + [2*k]*(2*k-1)
    assignments, m = v.run_obp_v2(iter(items), q, tight_rule, action_space=v.GUARDED_OPEN_AWARE,
                                   b0=k, eps=0, capture_merge_sequence=True)
    assert v.verify_obp_v2(items, q, assignments, action_space=v.GUARDED_OPEN_AWARE)["valid"]
    state = State()
    rows = []
    for t, w in enumerate(items):
        choices = list(state.moves(w, q, k))
        def score(move):
            i = move[1]
            if i not in state.active:
                return 2*q if 2*w < q else -1
            return q-state.physical[i] if 2*w < q else 0
        j, i, state = max(choices, key=score)
        state.check(q, k)
        b, a, e, u = state.counts()
        assert (j, i, b, k, state.active.index(i)) == (
            m["shadow_slot_trace"][t], m["placement_slot_trace"][t], m["shadow_bf_prefix"][t],
            m["allowance_prefix"][t], assignments[t])
        if t < len(prefix):
            block, offset = divmod(t, k+1)
            assert j == (0 if not block else block+k)
            assert i == (offset if offset else j)
            assert b == block+1 and u == 0 and e == (offset if not block else k)
        else:
            r = t+1-len(prefix)
            assert i == r-1 and b == k-1+r and a == 2*k-1 and u == r
        rows.append([t+1, w, j, i, b, a, e, u, len(choices)])
    assert (b, a, b-a) == (3*k-2, 2*k-1, k-1)
    return dict(q=q, k=k, b=b, a=a, stop=len(prefix), trace=rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = dict(exhaustive=[enumerate_states(q, n, k, forced)
                             for q, n in [(4, 6), (7, 6)]
                             for k, forced in [(0, False), (2, True), (1, False), (2, False)]],
                  columns="arrival size shadow actual B A e u options".split(),
                  family=[family(k) for k in [*range(2, 17), 32, 64, 100]])
    with args.output.open("x") as file:
        json.dump(result, file)
    print([(r["q"],r["k"],r["forced"],r["layers"][-1]) for r in result["exhaustive"]])


if __name__ == "__main__":
    main()
