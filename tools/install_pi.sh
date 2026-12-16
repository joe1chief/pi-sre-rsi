#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."
test "$(uname -sm)" = "Linux x86_64"
test "$(cat .node-version)" = 26.7.0
cd .offline/pi
sha256sum -c - <<'HASHES'
982aa24dd8be4c889c6a8ab337ddff3b0896645b20f4239356e80552c16277ee  cache/node-v26.7.0-linux-x64.tar.xz
cd00b9516d4cc24862c2e73f9436eb2cd3ab222609d47db01db7348b17926033  cache/pi-linux-x64.tar.gz
HASHES
scratch=$(mktemp -d "$PWD/install.XXXXXXXX")
trap 'find "$scratch" -xdev -depth -delete' EXIT
mkdir "$scratch/home"
if [ ! -e bin/node ] || [ ! -e app ]; then
    test ! -e bin && test ! -e app && test ! -e LICENSE || exit 2
    tar -C "$scratch" -xJf cache/node-v26.7.0-linux-x64.tar.xz --strip-components=1 node-v26.7.0-linux-x64/bin/node node-v26.7.0-linux-x64/LICENSE
    tar -C "$scratch" -xzf cache/pi-linux-x64.tar.gz
    ln -s ../app/node_modules/.bin/pi "$scratch/bin/pi"
    mv "$scratch/bin" "$scratch/app" "$scratch/LICENSE" .
fi
echo '888799c512299817ceee74b16e91e2ec2af9ae203b53c29007afa7e67691bb45  app/package-lock.json' | sha256sum -c -
test "$(bin/node --version)" = v26.7.0
test "$(env -i HOME="$scratch/home" PATH="$PWD/bin:/usr/bin:/bin" PI_OFFLINE=1 bin/pi --offline --version)" = 1.5.0
printf 'Node 26.7.0 and pi 1.5.0 verified at %s/bin\n' "$PWD"
