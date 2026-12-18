import math
import numpy as np
def sample(seed=9350702,count=48):



    hard=False
    suite_id='joint'
    instances=[]
    for i,child_seed in enumerate(np.random.SeedSequence(seed).spawn(count)):
        n=[60,90,120,150,180,210][(i//4)%6]
        rng = np.random.Generator(np.random.PCG64(child_seed))
        style = "clustered_eccentric_tight" if hard else (
            "uniform", "clustered", "eccentric", "tight_capacity",
        )[i % 4]
        clustered = hard or style in {"clustered", "tight_capacity"}
        eccentric = hard or style == "eccentric"
        tight = hard or style == "tight_capacity"
        if clustered:
            centers = rng.uniform(12, 88, size=(int(rng.integers(4, 9)), 2))
            order = np.resize(rng.permutation(len(centers)), n)
            rng.shuffle(order)
            points = np.clip(centers[order] + rng.normal(0, rng.uniform(2, 6), size=(n, 2)), 0, 100)
        else:
            points = rng.uniform(0, 100, size=(n, 2))
        depot = [-25.0, float(rng.uniform(-15, 15))] if eccentric else [50.0, 50.0]
        fleet = max(2, math.ceil(n / int(rng.integers(9, 24))))
        capacity = 100
        weights = np.empty(n, dtype=int)
        load = int(rng.integers(85, 97) if tight else rng.integers(65, 85))
        for group in np.array_split(rng.permutation(n), fleet):
            probabilities = rng.dirichlet(np.full(len(group), 4.0))
            weights[group] = 1 + rng.multinomial(load - len(group), probabilities)
        instances.append({
            "instance_id": f"{suite_id}_{i + 1:02d}", "size": int(n), "spatial": style,
            "depot_style": "eccentric" if eccentric else "centre", "depot": depot,
            "customer_coordinates": np.round(points, 8).tolist(), "demands": weights.tolist(),
            "capacity": capacity, "k_vehicles": fleet, "fleet_rho_q": load / capacity,
            "reference_kind": None, "reference_objective": None,
        })

    return instances


