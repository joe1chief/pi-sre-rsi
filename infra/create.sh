set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/env.sh" "$1"
cd "$LANE"
test ! -e "$KUBECONFIG"
if docker ps -a --format '{{.Names}}' | grep -Fx "$NAME-control-plane"; then exit 8; fi
date -Is
timeout 180 kind create cluster --name "$NAME" --config "$ROOT/kind.yaml" --kubeconfig "$KUBECONFIG" --retain --wait 110s
test "$(kubectl config current-context)" = "kind-$NAME"
docker inspect --format '{{.Id}}' "$NAME-control-plane" > container.id
kubectl get nodes -o wide
kubectl get sc
date -Is
