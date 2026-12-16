set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" "$1"
n="$NAME-control-plane"
test "$(docker inspect "$n" --format '{{.Id}}')" = "$(cat "$LANE/container.id")"
test "$(docker inspect "$n" --format '{{index .Config.Labels "io.x-k8s.kind.cluster"}}')" = "$NAME"
test "$(kubectl config current-context)" = "kind-$NAME"
test "$(kubectl --request-timeout=6s get nodes -o name)" = "node/$n"
