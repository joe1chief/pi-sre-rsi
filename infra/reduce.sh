source ./scope.sh "$1"
date -Is
if test "$1" = b; then
  kubectl --request-timeout=15s -n local-path-storage scale deployments/local-path-provisioner --replicas=0
fi
kubectl --request-timeout=15s -n kube-system scale deployments/coredns --replicas=1
kubectl --request-timeout=10s get nodes
date -Is
