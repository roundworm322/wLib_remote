#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Build and publish the remote worker's image (worker/Dockerfile), for the
# release and remote-worker workflows.
#
#   worker-image.sh build <source dir> <commit> <local tag>
#   worker-image.sh publish <local tag> <release tag, e.g. v1.3.0> [newest release tag]
#
# build pulls the base image first: Docker Hub refuses pulls from shared
# runner addresses now and then (401, "too many failed login attempts"), so
# the same official image is also tried from Amazon's and Google's mirrors
# of Docker Hub, and the build uses the local copy.
#
# publish pushes ghcr.io/<owner>/wlib-worker:<x.y.z>, and for a tag without
# a suffix also :<x.y> and :latest, unless a newer release is named. It logs
# in with GH_TOKEN as GITHUB_ACTOR and reads GITHUB_REPOSITORY_OWNER.
set -euo pipefail

pull_base() {
    local dockerfile="$1" base source attempt
    base="$(awk '/^FROM / { print $2; exit }' "$dockerfile")"
    if [ -z "$base" ]; then
        echo "No FROM line in $dockerfile" >&2
        return 1
    fi
    for attempt in 1 2 3; do
        for source in "" public.ecr.aws/docker/library/ mirror.gcr.io/library/; do
            if docker pull "${source}${base}"; then
                if [ -n "$source" ]; then
                    docker tag "${source}${base}" "$base"
                    echo "::warning::Took $base from ${source%/}." >&2
                fi
                return 0
            fi
        done
        sleep $((attempt * 30))
    done
    echo "::error::Could not pull $base from Docker Hub or its mirrors." >&2
    return 1
}

build() {
    local src="$1" commit="$2" tag="$3"
    pull_base "$src/worker/Dockerfile"
    docker build -f "$src/worker/Dockerfile" \
        --build-arg WLIB_BUILD_COMMIT="$commit" \
        --label "org.opencontainers.image.source=https://github.com/${GITHUB_REPOSITORY:-}" \
        --label "org.opencontainers.image.description=wLib remote worker" \
        --label "org.opencontainers.image.licenses=GPL-3.0-or-later" \
        --label "org.opencontainers.image.revision=${commit}" \
        -t "$tag" "$src"
}

publish() {
    local local_tag="$1" release_tag="$2" newest="${3:-$2}" image version tag
    if [[ ! "$release_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then
        echo "Not a release tag: $release_tag" >&2
        return 1
    fi
    image="ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/wlib-worker"
    version="${release_tag#v}"
    local tags=("$version")
    if [[ "$version" != *-* && "$release_tag" == "$newest" ]]; then tags+=("${version%.*}" latest); fi
    printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
    for tag in "${tags[@]}"; do
        docker tag "$local_tag" "$image:$tag"
        docker push "$image:$tag"
    done
}

case "${1:-}" in
    build) shift; build "$@" ;;
    publish) shift; publish "$@" ;;
    *)
        echo "usage: $0 build <source dir> <commit> <local tag> | publish <local tag> <release tag> [newest release tag]" >&2
        exit 2
        ;;
esac
