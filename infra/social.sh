source ./scope.sh b
date -Is
docker save deathstarbench/social-network-microservices:latest aiopslab-social-init:local memcached:1.6.7 redis:6.2.4 yg397/media-frontend:xenial yg397/openresty-thrift:xenial | docker exec -i "$n" ctr -n k8s.io images import --platform linux/amd64 -
docker exec "$n" crictl images | grep -E 'social-network|social-init|memcached|redis|media-frontend|openresty-thrift'
date -Is
