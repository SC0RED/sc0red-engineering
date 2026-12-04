#!/usr/bin/env bash
# A launchd job's PATH, before the system directories: the directory of each
# tool as this shell resolves it, in the order given, each once.
#
#   job_path.sh <tool>...
#
# The order is the job's: the first directory that holds a program wins it.
# A tool missing from this shell fails. cargo, when named, must be rustup's
# (the only cargo that honours rust-toolchain.toml).
set -euo pipefail

for tool in "$@"; do
    command -v "$tool" >/dev/null || { echo "job_path: no $tool on PATH" >&2; exit 1; }
done
case " $* " in
    *" cargo "*)
        test -x "$(dirname "$(command -v cargo)")/rustup" \
            || { echo "job_path: $(command -v cargo) is not rustup's cargo; put ~/.cargo/bin first on PATH" >&2; exit 1; } ;;
esac
for tool in "$@"; do dirname "$(command -v "$tool")"; done | awk '!seen[$0]++' | paste -sd: -
