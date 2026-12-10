"""Bounded expression grammar for both configured CVRP scoring hooks."""

from __future__ import annotations

import ast


def normalize_cvrp_program(source, signatures):
    """Validate exact hook arguments and canonicalize the two loop-free functions."""
    from tools.run_quality_evolution import SAFE_BUILTINS, _check_expression

    if not source.strip() or len(source.encode("utf-8")) > 16_000:
        raise ValueError("invalid_cvrp_program_size")
    tree = ast.parse(source)
    if sum(1 for _ in ast.walk(tree)) > 600:
        raise ValueError("cvrp_program_too_complex")

    statements = tree.body[1:] if ast.get_docstring(tree, clean=False) is not None else tree.body
    safe_imports = {("numpy", None), ("numpy", "np"), ("math", None)}
    validated_functions = []
    seen = set()
    for function in statements:
        if not validated_functions and isinstance(function, ast.Import):
            if len(function.names) != 1 or (function.names[0].name, function.names[0].asname) not in safe_imports:
                raise ValueError("unsafe_cvrp_import")
            continue
        if (not isinstance(function, ast.FunctionDef) or function.name not in signatures
                or function.name in seen):
            raise ValueError("expected_only_cvrp_scoring_hooks")
        signature = signatures[function.name]
        args = function.args
        if (tuple(arg.arg for arg in args.args) != signature or any(arg.annotation for arg in args.args)
                or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
                or function.returns or function.decorator_list or getattr(function, "type_params", [])):
            raise ValueError(f"invalid_cvrp_hook_signature:{function.name}")

        body = function.body[1:] if ast.get_docstring(function, clean=False) is not None else function.body
        if not body or not isinstance(body[-1], ast.Return) or body[-1].value is None:
            raise ValueError(f"expected_final_cvrp_return:{function.name}")
        defined = set(signature)
        reserved = defined | {"np", "numpy", "math"} | SAFE_BUILTINS.keys()
        for statement in body[:-1]:
            if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                raise ValueError("expected_local_assignment")
            target = statement.targets[0]
            if not isinstance(target, ast.Name) or target.id.startswith("_") or target.id in reserved:
                raise ValueError("unsafe_assignment_target")
            _check_expression(statement.value, defined)
            defined.add(target.id)
        _check_expression(body[-1].value, defined)
        function.body = body
        validated_functions.append(function)
        seen.add(function.name)

    if seen != signatures.keys():
        raise ValueError("missing_cvrp_scoring_hook")
    return ast.unparse(ast.Module(body=validated_functions, type_ignores=[])) + "\n"
