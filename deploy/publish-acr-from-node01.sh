#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() {
  printf 'publish-docling: %s\n' "$*" >&2
  exit 1
}

[[ $# == 2 && "$1" =~ ^[0-9a-f]{40}$ && "$2" =~ ^t-[a-zA-Z0-9]+$ ]] ||
  fail 'Expected a full main commit SHA and Cloud Assistant invocation ID'
sha=$1
invoke_id=$2
source_url=https://github.com/kyriswu/huahuo-doc-parse.git
repository=huahuoai-docker-hub-registry-vpc.cn-beijing.cr.aliyuncs.com/huahuo/huahuo-doc-parse
image=$repository:sha-$sha-$invoke_id
state_dir=/opt/huahuo-doc-parse-publish/state

mkdir -p -- "$state_dir"
exec 9>"$state_dir/publish.lock"
flock -w 120 9 || fail 'another Docling release is running on Node01'
workdir=$(mktemp -d "$state_dir/publish.XXXXXX")
log_file=$workdir/publish.log
exec 3>&1 4>&2
finish() {
  local status=$?
  trap - EXIT
  if (( status != 0 )); then
    printf 'Docling publication failed for %s. Last log output:\n' "$sha" >&4
    tail -n 25 -- "$log_file" | tail -c 3000 >&4 || true
  fi
  rm -rf -- "$workdir" || true
  exit "$status"
}
trap finish EXIT
exec >>"$log_file" 2>&1

source_dir=$workdir/source
git init -q "$source_dir"
verify_main_tip() {
  GIT_TERMINAL_PROMPT=0 timeout -k 5s 45s \
    git -C "$source_dir" fetch -q --no-tags --depth=1 "$source_url" refs/heads/main
  [[ "$(git -C "$source_dir" rev-parse --verify 'FETCH_HEAD^{commit}')" == "$sha" ]] ||
    fail 'requested revision is no longer the tip of Docling main'
}
verify_main_tip
git -C "$source_dir" archive "$sha" | tar -x -C "$source_dir"

manifest=$source_dir/model-manifest.json
prepare=$source_dir/scripts/prepare_models.py
models=$state_dir/models/$(git -C "$source_dir" hash-object "$manifest")
if ! python3 "$prepare" --verify --output "$models" --manifest "$manifest"; then
  cp -- "$manifest" "$workdir/model-manifest.json"
  python3 "$prepare" --output "$workdir/models" --manifest "$workdir/model-manifest.json"
  cmp -s "$manifest" "$workdir/model-manifest.json" || fail 'model manifest changed during download'
  mkdir -p -- "$state_dir/models"
  rm -rf -- "$models"
  mv -- "$workdir/models" "$models"
fi
cp -al -- "$models" "$source_dir/models"

build=(docker buildx build --builder huahuo-funasr --progress=plain
  --platform linux/amd64,linux/arm64 --label "org.opencontainers.image.revision=$sha")
"${build[@]}" --output type=cacheonly "$source_dir"
verify_main_tip
"${build[@]}" --provenance=mode=min --push --tag "$image" "$source_dir"

digest=$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image")
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail 'ACR did not return an image digest'
docker buildx imagetools inspect --raw "$repository@$digest" | jq -e '
  [.manifests[].platform | select(.os == "linux") | .architecture]
  | sort == ["amd64", "arm64"]
' >/dev/null || fail 'ACR image index must contain linux/amd64 and linux/arm64'
jq -nc --arg sha "$sha" --arg digest "$digest" \
  '{sha:$sha, digest:$digest, platforms:["linux/amd64","linux/arm64"]}' >&3
