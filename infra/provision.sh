source ./scope.sh "$1"
date -Is
docker exec "$n" systemctl stop console-getty.service getty@tty3.service getty@tty4.service
if [ "$1" = "a" ]; then
  kubectl taint nodes "$n" node-role.kubernetes.io/control-plane:NoSchedule-
  docker exec "$n" cat /kind/manifests/default-cni.yaml | sed 's#{{ .PodSubnet }}#10.244.0.0/16#g' | kubectl apply -f -
  docker exec "$n" cat /kind/manifests/default-storage.yaml | kubectl apply -f -
else
  docker exec "$n" systemctl start kubelet.service
fi
kubectl get nodes -o wide
kubectl get storageclasses
date -Is
