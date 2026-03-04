#!/usr/bin/env python3
"""
Flowin routing guardrail — runs in CI before deploy.

Checks:
  1. Duplicate routers: same PathPrefix defined in BOTH routes.yml (file provider)
     and docker-compose.yml (docker provider) with the same or ambiguous priority.
     (Skipped if routes.yml is not configured or not found.)
  2. Strip mismatch: a frontend container (port=80) has an inline stripPrefix
     middleware but is NOT in STRIP_ALLOWED (those use location / in nginx).
  3. Cross-provider middleware refs: a docker label references a middleware
     without @file suffix when the middleware only exists in routes.yml.
     (File-provider check skipped if routes.yml not found.)

Configuration via environment variables:
  ROUTES_FILE   Path to Traefik file-provider routes.yml
                (default: traefik/dynamic/routes.yml; empty = skip file checks)
  COMPOSE_FILE  Path to docker-compose.yml (default: docker-compose.yml)
"""

import os, sys, re

try:
    import yaml
except ImportError:
    print("ERROR: pyyaml not installed.  Run: pip install pyyaml")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
ROUTES_FILE  = os.environ.get("ROUTES_FILE", "traefik/dynamic/routes.yml")
COMPOSE_FILE = os.environ.get("COMPOSE_FILE", "docker-compose.yml")

# Services whose nginx uses 'location /' (strip is correct for them).
# Add here only if a new service explicitly needs Traefik to strip its prefix.
STRIP_ALLOWED = {"security-frontend"}

errors   = []
warnings = []


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def extract_paths(rule: str) -> set:
    """Return all PathPrefix/Path values from a Traefik rule string."""
    paths = set()
    for m in re.finditer(r'PathPrefix\(`([^`]+)`\)', rule):
        paths.add(m.group(1))
    for m in re.finditer(r'(?<![a-zA-Z])Path\(`([^`]+)`\)', rule):
        paths.add(m.group(1))
    return paths


def norm_labels(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, dict):
        return [f"{k}={v}" for k, v in raw.items()]
    return list(raw)


# ---------------------------------------------------------------------------
# Load files
# ---------------------------------------------------------------------------
# Routes.yml is optional — when absent, file-provider checks are skipped.
has_routes = False
routes = {}

if ROUTES_FILE:
    try:
        with open(ROUTES_FILE) as f:
            routes = yaml.safe_load(f) or {}
        has_routes = True
    except FileNotFoundError:
        pass  # Will skip file-provider checks silently

try:
    with open(COMPOSE_FILE) as f:
        compose = yaml.safe_load(f) or {}
except FileNotFoundError:
    print(f"ERROR: {COMPOSE_FILE} not found")
    sys.exit(1)


# ---------------------------------------------------------------------------
# Parse routes.yml (if present)
# ---------------------------------------------------------------------------
# { router_name: {rule, priority} }
file_routers: dict = {}
file_middlewares: set = set()

if has_routes:
    for name, cfg in (routes.get("http") or {}).get("routers", {}).items():
        if not isinstance(cfg, dict):
            continue
        file_routers[name] = {
            "rule":     cfg.get("rule", ""),
            "priority": int(cfg.get("priority", 0)),
        }

    file_middlewares = set(
        (routes.get("http") or {}).get("middlewares", {}).keys()
    )


# ---------------------------------------------------------------------------
# Parse docker-compose.yml
# ---------------------------------------------------------------------------
# { "svc:router": {rule, priority, middlewares:[]} }
docker_routers: dict = {}
# svc_name -> strip prefix value (only if inline stripprefix label exists)
docker_strip_svcs: dict = {}
# svc names where loadbalancer.server.port=80 (literal)
docker_frontend_svcs: set = set()
# inline middleware names defined via docker labels
docker_middlewares: set = set()
# (svc, router, mw_ref) — references used in .middlewares= labels
docker_mw_refs: list = []

for svc_name, svc in (compose.get("services") or {}).items():
    if not svc:
        continue
    labels = norm_labels(svc.get("labels"))

    # Group router attributes by router name
    routers_tmp: dict = {}

    for label in labels:
        # traefik.http.routers.<name>.<field>=<value>
        m = re.match(r'traefik\.http\.routers\.([\w-]+)\.(rule|priority|middlewares)=(.*)', label)
        if m:
            rname, field, val = m.groups()
            routers_tmp.setdefault(rname, {})[field] = val
            continue

        # strip middleware defined inline
        m = re.match(r'traefik\.http\.middlewares\.([\w-]+)\.stripprefix\.prefixes=(.*)', label)
        if m:
            docker_strip_svcs[svc_name] = m.group(2)
            docker_middlewares.add(m.group(1))
            continue

        # any middleware defined inline
        m = re.match(r'traefik\.http\.middlewares\.([\w-]+)\.', label)
        if m:
            docker_middlewares.add(m.group(1))
            continue

        # frontend port: literal 80 only
        m = re.match(r'traefik\.http\.services\.[\w-]+\.loadbalancer\.server\.port=(\d+)$', label)
        if m and m.group(1) == "80":
            docker_frontend_svcs.add(svc_name)

    for rname, attrs in routers_tmp.items():
        key = f"{svc_name}:{rname}"
        docker_routers[key] = {
            "rule":       attrs.get("rule", ""),
            "priority":   int(attrs.get("priority", 0)),
            "middlewares": [r.strip() for r in attrs.get("middlewares", "").split(",") if r.strip()],
        }
        for ref in docker_routers[key]["middlewares"]:
            docker_mw_refs.append((svc_name, rname, ref))


# ---------------------------------------------------------------------------
# CHECK 1 — Duplicate routers (file vs docker, same/ambiguous priority)
# ---------------------------------------------------------------------------
if has_routes:
    print("1/3  Checking duplicate routers (file vs docker)…")

    file_path_map:   dict = {}
    docker_path_map: dict = {}

    for name, cfg in file_routers.items():
        for path in extract_paths(cfg["rule"]):
            file_path_map[path] = (name, cfg["priority"])

    for key, cfg in docker_routers.items():
        for path in extract_paths(cfg["rule"]):
            docker_path_map[path] = (key, cfg["priority"])

    for path in sorted(set(file_path_map) & set(docker_path_map)):
        f_name, f_prio = file_path_map[path]
        d_key,  d_prio = docker_path_map[path]

        # Different explicit priorities: higher wins deterministically → warning only
        if f_prio != d_prio and f_prio != 0 and d_prio != 0:
            warnings.append(
                f"  WARN  PathPrefix '{path}' exists in both providers with different explicit "
                f"priorities (file={f_prio}: {f_name}, docker={d_prio}: {d_key}).\n"
                f"        Higher priority wins. Remove from one provider if this is unintentional."
            )
        else:
            # Same priority OR one/both are auto (0) → nondeterministic → error
            errors.append(
                f"  DUPLICATE ROUTER  PathPrefix '{path}' defined in BOTH providers at "
                f"same/ambiguous priority:\n"
                f"    routes.yml    → router '{f_name}' (priority={f_prio})\n"
                f"    docker labels → router '{d_key}' (priority={d_prio})\n"
                f"    Fix: keep it in ONE place only."
            )
else:
    print("1/3  Skipping duplicate router check (no routes.yml configured).")


# ---------------------------------------------------------------------------
# CHECK 2 — Strip mismatch (frontend port=80 with inline strip)
# ---------------------------------------------------------------------------
print("2/3  Checking strip/basePath mismatches…")

for svc in sorted(docker_frontend_svcs):
    if svc in docker_strip_svcs and svc not in STRIP_ALLOWED:
        errors.append(
            f"  STRIP MISMATCH  '{svc}' is a frontend (port=80) with inline strip middleware\n"
            f"    Strip prefix : {docker_strip_svcs[svc]}\n"
            f"    If nginx uses 'location /<subpath>' → remove strip from Traefik labels.\n"
            f"    If nginx uses 'location /' and needs the prefix stripped → add\n"
            f"    '{svc}' to STRIP_ALLOWED in scripts/validate-routing.py."
        )


# ---------------------------------------------------------------------------
# CHECK 3 — Cross-provider middleware references
# ---------------------------------------------------------------------------
print("3/3  Checking middleware cross-references…")

for svc_name, router_name, ref in docker_mw_refs:
    mw_name  = ref.split("@")[0]
    provider = ref.split("@")[1] if "@" in ref else "docker"

    if provider == "file":
        if has_routes and mw_name not in file_middlewares:
            errors.append(
                f"  MISSING MIDDLEWARE  '{ref}' used by router '{router_name}' "
                f"in service '{svc_name}'\n"
                f"    but '{mw_name}' is not defined in {ROUTES_FILE}."
            )
    elif provider == "docker":
        if mw_name not in docker_middlewares:
            errors.append(
                f"  UNDEFINED MIDDLEWARE  '{ref}' used by router '{router_name}' "
                f"in service '{svc_name}'\n"
                f"    '{mw_name}' is not defined in any docker-compose label.\n"
                f"    If it lives in routes.yml, reference it as '{mw_name}@file'."
            )


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
print()

if warnings:
    for w in warnings:
        print(w)
    print()

if errors:
    print(f"❌  {len(errors)} error(s) found:\n")
    for i, e in enumerate(errors, 1):
        print(f"[{i}]\n{e}\n")
    sys.exit(1)

print(f"✓  All routing checks passed.  ({len(warnings)} warning(s))")
sys.exit(0)
