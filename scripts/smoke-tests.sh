#!/usr/bin/env bash
# ============================================================
# Flowin post-deploy smoke tests
# Runs on the server (via SSH after deploy).
# Usage: bash /var/www/flowin-infra/scripts/smoke-tests.sh [domain]
# ============================================================
set -euo pipefail

DOMAIN="${1:-flowin.penwin.cloud}"
TRAEFIK_API="http://127.0.0.1:8080"
TIMEOUT=15
ERRORS=0
PASS=0

# ---- helpers -------------------------------------------------------

check() {
    local name="$1" url="$2" expected="${3:-200}"
    local actual
    actual=$(curl -sk -o /dev/null -w "%{http_code}" \
        --max-time "$TIMEOUT" --retry 2 --retry-delay 3 "$url" 2>/dev/null \
        || echo "000")
    if [[ "$actual" == "$expected" ]]; then
        printf "  \033[32m✓\033[0m  %-38s [%s]\n" "$name" "$actual"
        PASS=$((PASS + 1))
    else
        printf "  \033[31m✗\033[0m  %-38s expected=%s  got=%s\n" "$name" "$expected" "$actual"
        printf "      %s\n" "$url"
        ERRORS=$((ERRORS + 1))
    fi
}

# ============================================================
echo "========================================"
echo "  Flowin Smoke Tests"
echo "  Domain : $DOMAIN"
echo "  Date   : $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "========================================"
echo ""

# ---- Frontends (SPA — expect 200 with HTML) --------------------
echo "--- Frontends ---"
check "admin  /"            "https://$DOMAIN/"
check "booking /booking"    "https://$DOMAIN/booking"
check "cms /cms"            "https://$DOMAIN/cms"
check "voip /voip"          "https://$DOMAIN/voip"
check "dns /dns"            "https://$DOMAIN/dns"
check "security /security"  "https://$DOMAIN/security"
echo ""

# ---- API health endpoints --------------------------------------
echo "--- APIs ---"
check "booking  /api/booking/health"  "https://$DOMAIN/api/booking/health"
echo ""

# ---- Signage ---------------------------------------------------
echo "--- Signage ---"
check "signage.penwin.cloud"   "https://signage.penwin.cloud"
echo ""

# ---- Redirects (301) -------------------------------------------
echo "--- Redirects ---"
check "HTTP -> HTTPS /booking"          "http://$DOMAIN/booking"          "301"
check "booking.penwin.cloud -> /booking" "https://booking.penwin.cloud"   "301"
echo ""

# ---- Traefik API: router status --------------------------------
echo "--- Traefik router status ---"
if ! curl -sf --max-time 5 "${TRAEFIK_API}/api/http/routers" \
        -o /tmp/flowin-traefik-routers.json 2>/dev/null; then
    printf "  \033[31m✗\033[0m  Cannot reach Traefik API at %s\n" "$TRAEFIK_API"
    ERRORS=$((ERRORS + 1))
else
    ROUTER_CHECK=$(python3 - <<'PYEOF'
import json, sys

with open('/tmp/flowin-traefik-routers.json') as f:
    routers = json.load(f)

total = len(routers)
bad   = [(r.get('name','?'), r.get('status','?'), r.get('err',''))
         for r in routers if r.get('status') != 'enabled']

if bad:
    print(f"FAIL:{len(bad)}")
    for name, status, err in bad:
        msg = f" ({err})" if err else ""
        print(f"  ! {name} [{status}]{msg}")
else:
    print(f"OK:{total}")
PYEOF
    )

    first_line="${ROUTER_CHECK%%$'\n'*}"
    if [[ "$first_line" == OK:* ]]; then
        TOTAL="${first_line#OK:}"
        printf "  \033[32m✓\033[0m  All %s routers enabled\n" "$TOTAL"
        PASS=$((PASS + 1))
    else
        COUNT="${first_line#FAIL:}"
        printf "  \033[31m✗\033[0m  %s router(s) not enabled:\n" "$COUNT"
        echo "${ROUTER_CHECK#*$'\n'}"
        ERRORS=$((ERRORS + 1))
    fi
fi
rm -f /tmp/flowin-traefik-routers.json

# ---- Traefik API: service health --------------------------------
echo ""
echo "--- Traefik service health ---"
if curl -sf --max-time 5 "${TRAEFIK_API}/api/http/services" \
        -o /tmp/flowin-traefik-services.json 2>/dev/null; then
    python3 - <<'PYEOF'
import json, sys

with open('/tmp/flowin-traefik-services.json') as f:
    services = json.load(f)

bad = [(s.get('name','?'), s.get('serverStatus',{}))
       for s in services
       if s.get('type') == 'loadbalancer'
       and not all(v == 'UP' for v in (s.get('serverStatus') or {}).values())]

if bad:
    for name, status in bad:
        print(f"  ! {name} backend not UP: {status}")
else:
    ok = [s for s in services if s.get('type') == 'loadbalancer']
    print(f"  ✓  {len(ok)} loadbalancer service(s) — backends UP")
PYEOF
fi
rm -f /tmp/flowin-traefik-services.json

# ---- Summary ----------------------------------------------------
echo ""
echo "========================================"
printf "  PASSED : %s\n" "$PASS"
printf "  FAILED : %s\n" "$ERRORS"
echo "========================================"

[[ "$ERRORS" -eq 0 ]] && exit 0 || exit 1
