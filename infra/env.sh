case "$1" in a|b) ;; *) exit 1 ;; esac
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
LANE="$ROOT/$1"
NAME=rsi-smk-"$1"
export KUBECONFIG="$LANE/kubeconfig" HOME="$LANE/home" TMPDIR="$LANE/tmp"
export XDG_CACHE_HOME="$HOME/.cache" XDG_CONFIG_HOME="$HOME/.config" PYTHONDONTWRITEBYTECODE=1
export PATH="/usr/local/bin:/usr/bin:/bin:$PATH"
