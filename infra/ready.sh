source ./scope.sh "$1"
date -Is
sysctl fs.inotify.max_user_instances
test "$(kubectl get --raw=/readyz)" = ok
kubectl wait --for=condition=Ready --timeout=4s node/"$n"
kubectl rollout status --timeout=5s -n kube-system ds/kube-proxy
kubectl rollout status --timeout=5s -n kube-system ds/kindnet
kubectl rollout status --timeout=5s -n kube-system deploy/coredns
if test "$1" = a; then kubectl rollout status --timeout=5s -n local-path-storage deploy/local-path-provisioner; fi
kubectl get sc standard
kubectl get pods -A
docker exec "$n" crictl images | awk 'NR>1 {print $1 ":" $2}' > "$LANE/images.txt"
for i in mongo:4.4.6 deathstarbench/wrk2-client:latest jaegertracing/all-in-one:1.57; do
  grep -F "/$i" "$LANE/images.txt"
done
if [ "$1" = "a" ]; then
 for i in yinfangchen/hotelreservation:latest hashicorp/consul:latest memcached:latest; do
   grep -F "/$i" "$LANE/images.txt"
 done
else
 while read -r i; do grep -Fx "$i" "$LANE/images.txt"; done < <(awk '$2=="image:" {print $3}' "$LANE/chart-images.log")
fi
date -Is
printf 'READY %s\n' "$NAME"
