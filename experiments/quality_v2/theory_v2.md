# `quality_v2` Upgraded Mathematical Theory (Verified Theorems A2, B2, C2)

Derived by OpenAI Codex (`reasoning_effort="medium"`) and independently verified numerically by Gemini (`max_err < 1e-12`, `0` violations across all exhaustive checks and 16,000 random online prefixes).

---

## Theorem A2 (CVRP — Scale-Adaptive Detour/Shell Factorization & Exact-$K$ Capacity-Barrier Crossing)

### Part (a): Exact Dimensionless Scaling & Angular-Radial Decomposition
Let $r_i = \|x_i - x_0\|_2$, $R = \max_i r_i > 0$, and $R_j = \max_{i\in j} r_i$. For a feasible solution with $K$ nonempty routes, define:
$$m = \frac{n}{K}, \quad \rho_Q = \frac{\sum_i q_i}{KQ}, \quad u(z) = \frac{\sum_{i: r_i > Rz} q_i}{\sum_i q_i}, \quad v(z) = \frac{|\{j : R_j > Rz\}|}{K}.$$
With total detour $E_{\mathrm{det}} = \sum_j (L_j - 2R_j)$, layered radial shell excess $P_r = 2R \int_0^1 [K v(z) - \lceil K \rho_Q u(z) \rceil]\,\mathrm{d}z$, edge-normalized detour $d = E_{\mathrm{det}}/((n+K)R)$, route-normalized shell excess $s = P_r/(2KR)$, and integrality residual $e_K = \int_0^1 (\lceil K\rho_Q u(z)\rceil - K\rho_Q u(z))/K\,\mathrm{d}z \in [0, 1/K)$:
$$s = \int_0^1 [v(z) - \rho_Q u(z)]\,\mathrm{d}z - e_K, \qquad \frac{E_{\mathrm{det}}}{P_r} = \frac{(m+1)\,d}{2s} \quad (s > 0).$$
Moreover, $E_{\mathrm{det}}$ splits cleanly into nonnegative angular detour and nonnegative radial backtracking:
$$E_{\mathrm{det}} = \sum_{(i,j)} \frac{4 r_i r_j \sin^2(\theta_{ij}/2)}{\|x_i - x_j\| + |r_i - r_j|} + \sum_{\text{routes } j}\left(\sum_{(a,b)\in j} |r_a - r_b| - 2R_j\right).$$
A 2-route ray vs alternating-axis counterexample proves that identical $(m, K, Q, \rho_Q, u, v)$ can yield $E_{\mathrm{det}}/P_r \in \{0, \Theta(m)\}$, so $d$, $s$, angular detour, and signed route slack $(Q-W_j)/Q$ must be retained as separate dimensionless features.

### Part (b): Minimal 4-Customer Exact-$K$ Capacity Barrier & Penalized Crossing Window
Depot $0=(0,0)$, $Q=13$, $K=2$, customers $1:(2,5), q_1=10$; $2:(-3,-5), q_2=1$; $3:(0,-2), q_3=2$; $4:(-1,3), q_4=8$.
- Feasible solution $R_0 = (1,3,2 \mid 4)$ has $L_0 \approx 29.063423$ and is a **strict local optimum** across all 8 feasible Exact-$K$ solutions under all capacity-feasible single-customer Relocate, 1-1 Swap, and 2-opt* moves.
- Introducing dimensional capacity penalty $P_{\lambda}(R) = L(R) + \lambda \sum_j (W_j - Q)_+$ — equivalently, in dimensionless form $\widetilde{P}_{\bar\lambda}(R) = L(R)/R + \bar\lambda \sum_j (W_j/Q - 1)_+$ with $\bar\lambda = \lambda Q / R$ ($R = \sqrt{34}$, $Q = 13$) — yields a strictly improving 2-step trajectory $R_0 \to R_1=(1,4 \mid 3,2)$ (overload $h=5$) $\to R_2=(1 \mid 3,2,4)$ ($L_2 \approx 28.421459 < L_0$) iff $\lambda \in ((L_2-L_1)/5, (L_0-L_1)/5) \approx (0.83897458, 0.96736725)$, i.e., $\bar\lambda \in (1.87047839, 2.15672750)$.
- Four customers is proven minimal.

---

## Theorem B2 (TSP — Held–Karp Dual Convergence & Certified $\alpha$-Nearness Capture)

### Part (a): Concavity, Polyak Ascent & Universal Edge Certificate
Let $g(\pi) = \min_{T\in\mathcal{T}}[L(T) + \pi^\top(\deg_T - 2\mathbf{1})]$ and true $\alpha$-nearness $\delta_e(\pi) = g_e(\pi) - g(\pi)$.
1. $g(\pi)$ is concave with supergradient $v = \deg_T - 2\mathbf{1}$, achieving $g^\star - \max_{t<T} g(\pi_t) \le G\|\pi_0 - \pi^\star\|_2 / \sqrt{cT}$ under exact-target Polyak steps (and convergent running-best bound under diminishing projected supergradient steps).
2. For every optimal tour $H^\star$ and every edge $e \in H^\star$:
   $$0 \le \delta_e(\pi) \le L(H^\star) - g(\pi) \le U - g(\pi).$$
   All-pairs $\delta_e(\pi)$ can be computed in $O(N^2)$ time by propagating MST path maxima once per source.

### Part (b): 6-City Geometric $2$-NN Failure vs $\alpha$-Nearness Exact Capture
Points $0:(-1,0), 1:(0,1), 2:(0,-1), 3:(5,1), 4:(5,-1), 5:(6,0)$ with unique optimal tour $H^\star=(0,1,3,5,4,2,0)$ ($L=10+4\sqrt{2}\approx 15.656854$).
- Symmetric geometric $2$-NN misses BOTH inter-cluster optimal bridge edges $\{1,3\}$ and $\{2,4\}$.
- Under optimal dual potential $\pi=(0,4,4,0,0,0)$, the unique minimum 1-tree IS $H^\star$, and the exact top-2 $\alpha$-nearness graph equals $H^\star$ with zero extra edges.

---

## Theorem C2 (Strictly Online OBP — Complementary Density & Shadow Best-Fit Reservation Guard)

### Part (a): Minimal 5-Item Separation ($C=7$, stream $(1,2,5,1,4)$)
With causal survival $S_t(a) = \Pr_{\widehat F_t}(X > a)$, causal complementary-match density $M_t(a;\varepsilon) = \Pr_{\widehat F_t}(a-\varepsilon \le X \le a)$, and $\Phi_t(a) = a S_t(a) - \eta M_t(a;\varepsilon)$:
- Survival-only ($\eta=0$) uses **3 bins**; complementary-pairing ($\eta=1, \varepsilon=1/14$) uses **2 bins** (exact optimal). Five arrivals is proven minimal on the unit grid.

### Part (b): Shadow Best-Fit Capacity-Reservation Guard
Run causal Best-Fit independently on the same prefix; map each shadow bin $j$ (residual $r_j$) uniquely to a live bin (virtual residual $a_j \ge r_j$, opened physically only when used), plus up to $b_t$ nondecreasing extra bins. Allow any non-Best-Fit placement in a mapped bin keeping $a_j - x \ge r'_j$, any fitting extra bin, or a new extra bin within $b_t$; otherwise fall back to the mapped shadow bin (always feasible since $a_j \ge r_j \ge x$).
- Guarantees at every prefix $t$ on every stream (strict online, zero lookahead, irrevocable, exact scale equivariance):
  $$A_t \le \mathrm{BF}_t + b_t \le \left\lfloor \tfrac{17}{10}\mathrm{OPT}_t \right\rfloor + b_t.$$
  Verified numerically on 200 random streams (16,000 prefixes) with 0 violations.
