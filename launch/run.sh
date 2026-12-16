set -eu
umask 077
cd "$(dirname "$0")/.."
exec /usr/bin/env -i LANG=C.UTF-8 PATH="$PWD/.offline/pi/bin:$PWD/.venv/bin:/usr/local/bin:/usr/bin:/bin" "$PWD/../hmz-env/bin/python" -I -B launch/launch.py "$@" </dev/null
