set -eu
set -o pipefail
revision=c47d28d62d4e1b0a96826e987c8fd857d81acecb
if ! test -d "$1/.git"; then
    git clone https://github.com/jonathanmuller/NoModem.git "$1"
fi
git -C "$1" rev-parse --verify "$revision^{commit}" >/dev/null
git -C "$1" archive "$revision" apps components third_party LICENSE | tar -x -C "$2"
