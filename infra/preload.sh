source ./scope.sh "$1"
date -Is
docker save yinfangchen/hotelreservation:latest hashicorp/consul:latest jaegertracing/all-in-one:1.57 memcached:latest mongo:4.4.6 deathstarbench/wrk2-client:latest busybox:latest | docker exec -i "$n" ctr -n k8s.io images import --platform linux/amd64 -
docker exec "$n" crictl images | grep -E 'hotelreservation|consul|jaegertracing|memcached|mongo|wrk2|busybox'
date -Is
