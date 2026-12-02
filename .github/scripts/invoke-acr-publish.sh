#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '::error::%s\n' "$1" >&2
  exit 1
}

sha=${GITHUB_SHA:?}
run_id=${GITHUB_RUN_ID:?}
run_attempt=${GITHUB_RUN_ATTEMPT:?}
command_id=${DOCLING_NODE01_PUBLISH_COMMAND_ID:?}
region=cn-beijing
instance=i-2zeaydxol26pp3dxg1ak
repository=huahuoai-docker-hub-registry-vpc.cn-beijing.cr.aliyuncs.com/huahuo/huahuo-doc-parse
[[ "$sha" =~ ^[0-9a-f]{40}$ && "$run_id" =~ ^[0-9]+$ && "$run_attempt" =~ ^[0-9]+$ &&
   "$command_id" =~ ^c-[a-zA-Z0-9]+$ ]] || fail 'Invalid Node01 publish configuration'
export ALIBABA_CLOUD_IGNORE_PROFILE=TRUE
: "${ALIBABA_CLOUD_SECURITY_TOKEN:?Temporary Alibaba Cloud credentials are required}"

invoke_id=$(timeout -k 5s 30s aliyun ecs InvokeCommand --region "$region" --RegionId "$region" \
  --InstanceId.1 "$instance" --CommandId "$command_id" --Username root \
  --Tag.1.Key docling-source-sha --Tag.1.Value "$sha" \
  --ClientToken "docling-$run_id-$run_attempt" --RepeatMode Once --Timeout 4500 --retry-count 0 --yes \
  | jq -er '.InvokeId') || fail 'Could not start the fixed Node01 Docling publish command'
[[ "$invoke_id" =~ ^t-[a-zA-Z0-9]+$ ]] || fail 'Invalid Cloud Assistant invocation ID'
printf 'Cloud Assistant invocation: %s\n' "$invoke_id"

deadline=$((SECONDS + 4800))
while (( SECONDS < deadline )); do
  result=$(timeout -k 5s 30s aliyun ecs DescribeInvocationResults --region "$region" --RegionId "$region" \
    --CommandId "$command_id" --InstanceId "$instance" --InvokeId "$invoke_id" \
    --ContentEncoding PlainText --MaxResults 1 --retry-count 2 --yes) ||
    fail "Could not query Node01 invocation $invoke_id"
  item=$(jq -ce '
    (.Invocation.InvocationResults.InvocationResult // []) as $rows
    | if ($rows | length) > 1 then error("unexpected invocation result") else $rows[0] // {} end
  ' <<< "$result")
  if [[ "$item" != '{}' ]]; then
    jq -e --arg i "$instance" --arg c "$command_id" --arg t "$invoke_id" \
      '.InstanceId == $i and .CommandId == $c and .InvokeId == $t' <<< "$item" >/dev/null ||
      fail "Mismatched result for Node01 invocation $invoke_id"
    case "$(jq -er '.InvocationStatus' <<< "$item")" in
      Pending|Running|Stopping) ;;
      Success)
        digest=$(jq -er --arg sha "$sha" '
          select(.ExitCode == 0 and ((.Dropped // 0) == 0))
          | .Output | split("\n") | map(try fromjson catch empty)
          | select(length == 1) | first
          | select(.sha == $sha and .platforms == ["linux/amd64", "linux/arm64"])
          | .digest | select(type == "string" and test("^sha256:[0-9a-f]{64}$"))
        ' <<< "$item") || fail "Invalid image receipt for Node01 invocation $invoke_id"
        printf 'Published %s@%s\n' "$repository" "$digest"
        printf '### Docling CPU · linux/amd64, linux/arm64\n\nTag `sha-%s-%s`\n\n`%s@%s`\n' \
          "$sha" "$invoke_id" "$repository" "$digest" >> "${GITHUB_STEP_SUMMARY:?}"
        exit 0
        ;;
      *) fail "Node01 publish failed. See Cloud Assistant invocation $invoke_id for details." ;;
    esac
  fi
  sleep 10
done
fail "Timed out waiting for Node01 invocation $invoke_id"
