source ./scope.sh "$1"
date -Is
kubectl -n kube-system get ds kube-proxy -o jsonpath='{.spec.template.spec.containers[0].command}' > "$LANE/proxy-command.before"
kubectl -n kube-system get cm kube-proxy -o jsonpath='{.data.config\.conf}' | grep -E '^(mode|clusterCIDR):|^  (kubeconfig|maxPerCore|minSyncPeriod):'
test "$(kubectl -n kube-system get cm kube-proxy -o jsonpath='{.data.config\.conf}' | awk '$1=="clusterCIDR:" {print $2}')" = 10.244.0.0/16
kubectl -n kube-system patch daemonset kube-proxy --type=json -p='[{"op":"test","path":"/spec/template/spec/containers/0/command/1","value":"--config=/var/lib/kube-proxy/config.conf"},{"op":"replace","path":"/spec/template/spec/containers/0/command","value":["/usr/local/bin/kube-proxy","--kubeconfig=/var/lib/kube-proxy/kubeconfig.conf","--proxy-mode=iptables","--cluster-cidr=10.244.0.0/16","--conntrack-max-per-core=0","--iptables-min-sync-period=1s","--hostname-override=$(NODE_NAME)"]}]'
kubectl -n kube-system rollout status daemonset/kube-proxy --timeout=75s
kubectl get node
date -Is
