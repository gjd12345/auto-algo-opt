#!/usr/bin/env python3
"""Verify separability witnesses using exact elimination, cycle sums, and online replay."""

from __future__ import annotations

import argparse
from collections import deque
from fractions import Fraction
from itertools import combinations, product
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from agent_skill_loop.path_guards import validate_output_path

DEFAULT_OUTPUT = REPO / "experiments/unified_i1_i2/wave2/theory_verification.json"


def guard_output_path(path, parser):
    try:
        return validate_output_path(path, repo=REPO)
    except ValueError as exc:
        parser.error(str(exc))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def exact_rank(rows):
    matrix = [list(map(Fraction, row)) for row in rows]
    if not matrix:
        return 0
    rank = 0
    for column in range(len(matrix[0])):
        pivot = next((i for i in range(rank, len(matrix)) if matrix[i][column]), None)
        if pivot is None:
            continue
        matrix[rank], matrix[pivot] = matrix[pivot], matrix[rank]
        for i in range(rank + 1, len(matrix)):
            factor = matrix[i][column] / matrix[rank][column]
            if factor:
                matrix[i] = [value - factor * base for value, base in zip(matrix[i], matrix[rank])]
        rank += 1
    return rank


def rectangle_differences(edges, rows, columns):
    differences = []
    for (m0, m1), (h0, h1) in product(combinations(range(rows), 2), combinations(range(columns), 2)):
        rectangle = [(m0, h0), (m1, h1), (m0, h1), (m1, h0)]
        if all(edge in edges for edge in rectangle):
            j00, j11, j01, j10 = (edges[edge] for edge in rectangle)
            differences.append(j00 + j11 - j01 - j10)
    return differences


def signed_edge(start, end):
    if start[0] == 0:
        return (start[1], end[1]), 1
    return (end[1], start[1]), -1


def all_simple_cycles(graph):
    """Enumerate each undirected simple cycle once, independently of the forest."""
    def paths(start, path):
        for neighbor in graph[path[-1]]:
            if neighbor == start:
                if len(path) >= 4 and path[1] < path[-1]:
                    yield path + (start,)
            elif neighbor > start and neighbor not in path:
                yield from paths(start, path + (neighbor,))

    for start in graph:
        yield from paths(start, (start,))


def forest_potentials(graph, edges):
    potentials = {}
    tree_edges = set()
    components = 0
    for root in graph:
        if root in potentials:
            continue
        components += 1
        potentials[root] = 0
        queue = deque([root])
        while queue:
            vertex = queue.popleft()
            for neighbor in graph[vertex]:
                if neighbor not in potentials:
                    edge, sign = signed_edge(vertex, neighbor)
                    tree_edges.add(edge)
                    potentials[neighbor] = potentials[vertex] - sign * edges[edge]
                    queue.append(neighbor)
    residuals = {
        (m, h): loss - potentials[0, m] + potentials[1, h]
        for (m, h), loss in edges.items()
    }
    require(all(residuals[edge] == 0 for edge in tree_edges), "Nonzero tree-edge residual")
    return potentials, [value for edge, value in residuals.items() if edge not in tree_edges], components


def verify_graph(rows, columns, edges, *, separable, components):
    vertices = [(0, m) for m in range(rows)] + [(1, h) for h in range(columns)]
    graph = {vertex: [] for vertex in vertices}
    incidence = []
    edge_order = list(edges)
    for m, h in edge_order:
        source, target = (0, m), (1, h)
        graph[source].append(target)
        graph[target].append(source)
        incidence.append([int(vertex == source) - int(vertex == target) for vertex in vertices])

    rank = exact_rank(incidence)
    augmented_rank = exact_rank([row + [edges[edge]] for row, edge in zip(incidence, edge_order)])
    potentials, fundamental_sums, actual_components = forest_potentials(graph, edges)
    require(actual_components == components == len(vertices) - rank, "Component count mismatch")
    require(len(fundamental_sums) == len(edges) - rank, "Fundamental cycle count mismatch")

    cycle_vectors = []
    four_cycle_vectors = []
    cycle_sums = []
    for cycle in all_simple_cycles(graph):
        terms = dict(signed_edge(a, b) for a, b in zip(cycle, cycle[1:]))
        vector = [terms.get(edge, 0) for edge in edge_order]
        cycle_vectors.append(vector)
        cycle_sums.append(sum(sign * edges[edge] for edge, sign in terms.items()))
        if len(terms) == 4:
            four_cycle_vectors.append(vector)

    require(rank == augmented_rank if separable else rank < augmented_rank, "Exact system consistency mismatch")
    require((not any(fundamental_sums)) == separable, "Forest potential criterion mismatch")
    require((not any(cycle_sums)) == separable, "Alternating cycle sum criterion mismatch")

    differences = rectangle_differences(edges, rows, columns)
    cycle_rank = exact_rank(cycle_vectors)
    four_cycle_rank = exact_rank(four_cycle_vectors)
    require(cycle_rank == len(edges) - rank, "Enumerated cycles do not span the cycle space")
    require(len(differences) == len(four_cycle_vectors), "Rectangle and four-cycle counts differ")
    if cycle_rank == four_cycle_rank:
        require((not any(differences)) == separable, "Four-cycle criterion mismatch")

    return {
        "separable": separable,
        "components": actual_components,
        "cycle_rank": cycle_rank,
        "four_cycle_rank": four_cycle_rank,
        "cycle_sums": cycle_sums,
        "fundamental_cycle_sums": fundamental_sums,
        "rectangle_differences": differences,
        "structure_effects": [potentials[0, m] for m in range(rows)] if separable else None,
        "rule_effects": [-potentials[1, h] for h in range(columns)] if separable else None,
    }


class MissingOpeningCandidate(ValueError):
    """The rule's required current-state reference action is unavailable."""


def replay_online_packing(items, capacity, *, open_aware, rule):
    loads = []
    placements = []
    for item in items:
        candidates = [(i, capacity - load - item, False) for i, load in enumerate(loads) if load + item <= capacity]
        opening = (len(loads), capacity - item, True)
        if open_aware or not candidates:
            candidates.append(opening)
        if rule == 0:
            scores = [(capacity + 1) * new - remaining for _, remaining, new in candidates]
        elif rule == 1:
            scores = [(capacity + 1) * (item == 4) * new - remaining for _, remaining, new in candidates]
        elif rule == 2:
            if opening not in candidates:
                raise MissingOpeningCandidate(f"Opening action unavailable at item {len(placements) + 1}")
            scores = [Fraction(1, 2) if new else int(2 * remaining <= opening[1]) for _, remaining, new in candidates]
        else:
            raise ValueError(f"Unknown rule {rule}")

        box, _, new = candidates[max(range(len(candidates)), key=scores.__getitem__)]
        if new:
            loads.append(0)
        loads[box] += item
        placements.append(box + 1)
    require(sum(loads) == sum(items) and all(0 < load <= capacity for load in loads), "Infeasible packing")
    return {"placements": placements, "loads": loads, "loss": len(loads)}


def verify():
    additive = {(m, h): f + g for (m, f), (h, g) in product(enumerate((3, 9)), enumerate((-2, 0, 4)))}
    interacting = dict(additive)
    interacting[1, 2] += 1
    product_space = {
        "additive": verify_graph(2, 3, additive, separable=True, components=1),
        "interacting": verify_graph(2, 3, interacting, separable=False, components=1),
    }
    require(product_space["additive"]["rectangle_differences"] == [0, 0, 0], "Additive rectangle mismatch")
    require(product_space["interacting"]["rectangle_differences"] == [0, 1, 1], "Interacting rectangle mismatch")

    c6_edges = {(0, 0): 1, (1, 0): 0, (1, 1): 0, (2, 1): 0, (2, 2): 0, (0, 2): 0}
    c6 = verify_graph(3, 3, c6_edges, separable=False, components=1)
    require(c6["cycle_sums"] == [1] and c6["rectangle_differences"] == [], "Chordless six-cycle witness mismatch")
    connected = dict.fromkeys(c6_edges, -3)
    disconnected = disconnected_edges(connected)
    bad_disconnected = dict(disconnected)
    bad_disconnected[4, 4] += 1
    compatible_space = {
        "connected_additive": verify_graph(3, 3, connected, separable=True, components=1),
        "disconnected_additive": verify_graph(6, 6, disconnected, separable=True, components=4),
        "disconnected_interacting": verify_graph(6, 6, bad_disconnected, separable=False, components=4),
        "chordless_six_cycle": c6,
    }

    items = (4, 4, 6, 6)
    cells = {(m, h): replay_online_packing(items, 10, open_aware=bool(m), rule=h) for m, h in product(range(2), repeat=2)}
    losses = {cell: result["loss"] for cell, result in cells.items()}
    require(list(cells.values()) == [
        {"placements": [1, 1, 2, 3], "loads": [8, 6, 6], "loss": 3},
        {"placements": [1, 1, 2, 3], "loads": [8, 6, 6], "loss": 3},
        {"placements": [1, 2, 3, 4], "loads": [4, 4, 6, 6], "loss": 4},
        {"placements": [1, 2, 1, 2], "loads": [10, 10], "loss": 2},
    ], "Online packing cell replay mismatch")
    g_nat = losses[1, 0] - losses[1, 1]
    g_tr = losses[0, 0] - losses[0, 1]
    [gamma] = rectangle_differences(losses, 2, 2)
    require(gamma == g_tr - g_nat == -2, "Online packing interaction sign mismatch")
    sequential_m = min(range(2), key=lambda m: losses[m, 0])
    sequential_loss = min(losses[sequential_m, h] for h in range(2))
    joint_loss = min(losses.values())
    require(sequential_m == 0 and losses[0, 0] < losses[1, 0], "Expected a strict first-stage choice")
    require(sequential_loss == 3 and joint_loss == 2 < sequential_loss, "Sequential optimization witness mismatch")

    restricted = {}
    incompatible = []
    for m, h in product(range(2), range(3)):
        try:
            restricted[m, h] = replay_online_packing((3, 3, 7, 7), 10, open_aware=bool(m), rule=h)["loss"]
        except MissingOpeningCandidate:
            incompatible.append([m, h])
    require(incompatible == [[0, 2]], "Expected exactly one incompatible pair")
    require(list(restricted.values()) == [3, 3, 4, 3, 2], "Restricted online packing losses mismatch")
    restricted_graph = verify_graph(2, 3, restricted, separable=False, components=1)
    require(restricted_graph["rectangle_differences"] == [-1], "Restricted rectangle set mismatch")

    return {
        "passed": True,
        "checks": {
            "product_space": product_space,
            "compatible_space": compatible_space,
            "four_item_online_packing": {
                "items": items,
                "capacity": 10,
                "cells": {f"m{m}_h{h}": result for (m, h), result in cells.items()},
                "G_nat": g_nat,
                "G_tr": g_tr,
                "Gamma": gamma,
                "I": -gamma,
                "sequential_loss": sequential_loss,
                "joint_loss": joint_loss,
            },
            "compatibility_restriction": {
                "losses": [[restricted.get((m, h)) for h in range(3)] for m in range(2)],
                "incompatible": incompatible,
                "graph": restricted_graph,
            },
        },
    }


def disconnected_edges(first_component):
    """Add an additive rectangle and leave one isolated vertex on each side."""
    return first_component | {(m, h): m - h for m, h in product(range(3, 5), repeat=2)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUTPUT, help="Output JSON path")
    args = parser.parse_args(argv)
    args.out = guard_output_path(args.out, parser)
    result = verify()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.out.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            json.dump(result, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        except BaseException:
            handle.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(args.out)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"Verified separability witnesses: {args.out}")


if __name__ == "__main__":
    main()
