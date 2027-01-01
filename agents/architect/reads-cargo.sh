#!/usr/bin/env bash
# Whether a diff holds anything cargo reads: a file it compiles, or one its tests load.
#
# A task filed `data-only` needs the project's checks and no build. cloud-verify.sh asks
# this before every run of one, so a rework that adds Rust gets the whole build, and a
# retry that adds none never does.
#
# Usage:  reads-cargo.sh <base> <head>     (in a checkout that has both)
# Exit:   0  it does, or that cannot be told: build it
#         1  it does not: the checks that need no cargo are the whole verify
set -uo pipefail

base="${1:?base}"; head="${2:?head}"
# What cargo compiles, the shipped data and schemas the crate's tests load, and the
# tables that list them.
PATHS='(\.rs$|(^|/)Cargo\.(toml|lock)$|(^|/)build\.rs$|^rust-toolchain|^clippy\.toml$|^\.cargo/|^pixi\.(toml|lock)$|^assets/(packs|engine|locales|schemas|shaders)/)'

changed="$(git diff --name-only --no-renames "$base" "$head" 2>/dev/null)" || exit 0
[ -n "$changed" ] || exit 0
! grep -qE "$PATHS" <<< "$changed" || exit 0
# A test can read any file by its path, a guard script included: a string literal that
# ends in it. A comment that only mentions the file is no read.
git grep -q -I -F -f <(sed 's/$/"/' <<< "$changed") "$head" -- '*.rs' 2>/dev/null
[ $? -eq 1 ] || exit 0
exit 1
