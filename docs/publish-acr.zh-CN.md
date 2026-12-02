# Node01 镜像发布

[`Docling CPU`](../.github/workflows/publish-acr.yml) 在 PR 上运行 lint、单元测试及 Dockerfile 检查，`main` 在校验通过后发布，也支持从 `main` 手动触发。

镜像仓库为 `huahuoai-docker-hub-registry-vpc.cn-beijing.cr.aliyuncs.com/huahuo/huahuo-doc-parse`，与 FunASR 共用北京 ACR 实例 `cri-mh4e8xf8s1418j8u`。同一标签 `sha-<完整提交 SHA>-<云助手执行 ID>` 下有 `linux/amd64` 和 `linux/arm64`。工作流成功后，从运行摘要复制 `仓库@sha256:…` 作为部署配置里的 `DOCLING_IMAGE`。

## 首次接入

在 FunASR 所在的阿里云账号 `1472289886746775` 中配置以下资源。

1. 在 ACR 实例 `cri-mh4e8xf8s1418j8u` 创建私有仓库 `huahuo/huahuo-doc-parse`。确认 Node01 的现有实例角色能读取云助手执行标签、获取 ACR 临时登录凭证，并对该仓库推送和读取镜像。复用 Node01 上已有的 `huahuo-funasr` Buildx builder 和阿里云 CLI。
2. 在 Node01 `i-2zeaydxol26pp3dxg1ak` 以 root 安装审核过的 [发布脚本](../deploy/publish-acr-from-node01.sh) 和 [命令入口](../deploy/node01-publish-command.sh)，权限分别为目录 `0700` 和脚本 `0700`，路径为 `/opt/huahuo-doc-parse-publish/`。模型缓存保存在该目录的 `state/models/`。首次构建需要访问锁文件和模型清单所列上游。
3. 在 `cn-beijing` 创建一个固定的 `RunShellScript` 云助手命令，启用参数并设置 4500 秒超时。命令只使用云助手内置的执行 ID 和命令 ID。提交 SHA 通过执行标签传递，由宿主脚本读取并核对 GitHub `main`。

   ```bash
   #!/bin/bash
   exec /bin/bash /opt/huahuo-doc-parse-publish/node01-publish-command.sh '{{ACS::InvokeId}}' '{{ACS::CommandId}}'
   ```

4. 为现有 `github-actions-release` 角色添加 Docling `main` 的 OIDC subject `repo:kyriswu@5120703/huahuo-doc-parse@1458152419:ref:refs/heads/main`，沿用 `github-actions` Provider 和受众 `sts.aliyuncs.com`。扩展现有策略，使其可以在 Node01 调用该 Docling 固定命令，以及获取执行结果。保留 FunASR 和 Monitor 已有配置。
5. 在 GitHub 仓库 **Settings → Secrets and variables → Actions → Variables** 设置 `DOCLING_NODE01_PUBLISH_COMMAND_ID` 为新命令的 ID，然后从 `main` 运行 `Docling CPU`。成功后核对 Actions 摘要中的多架构 digest。

修改 Node01 上的脚本时，先安装审核后的发布脚本，再更新命令入口。发布失败时使用 Actions 日志里的执行 ID 在云助手查看详情。
