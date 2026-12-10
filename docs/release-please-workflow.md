# release-please 接入说明

用 [release-please](https://github.com/googleapis/release-please) 按
Conventional Commits（`feat:` / `fix:` 等，本仓库提交信息已是这个格式）
自动维护版本号、CHANGELOG 和 GitHub Release：平时只管正常提交，
它会开一个「release PR」汇总待发布变更，你合并那个 PR 时自动打 tag、
发 Release、更新 CHANGELOG.md。

仓库里已备好两个配置文件（随 A+B 批一起提交）：

- `release-please-config.json`：`release-type: simple`（本仓库没有
  pyproject/setup.py 里的版本号可改，版本只记在 manifest + tag 里），
  `include-component-in-tag: false` 让 tag 保持 `v1.2.3` 形态，
  与现有 `v1.0` tag 一致；CHANGELOG 章节按 feat/fix/perf/refactor 分组，
  docs/test/chore 隐藏。
- `.release-please-manifest.json`：当前版本 `1.0.0`，对齐现有 tag `v1.0`
  （仓库代码里没有版本常量，这是唯一的版本标识）。

还差一个 workflow 文件，需要你在 GitHub 网页上手动创建（本批按约定
不直接往 `.github/workflows/` 里写文件）。

## 操作步骤（网页粘贴，约 2 分钟）

1. 打开仓库页面 → **Actions** 标签 → **New workflow** →
   **set up a workflow yourself**。
2. 文件名改成 `release-please.yml`（路径即
   `.github/workflows/release-please.yml`）。
3. 把编辑器内容全部替换为下面这段 YAML：

```yaml
name: release-please

on:
  push:
    branches:
      - main

permissions:
  contents: write
  pull-requests: write

jobs:
  release-please:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@v4
        with:
          config-file: release-please-config.json
          manifest-file: .release-please-manifest.json
```

4. 点 **Commit changes** 提交到 main。
5. 仓库 **Settings → Actions → General → Workflow permissions** 确认
   选了 **Read and write permissions**，并勾选
   **Allow GitHub Actions to create and approve pull requests**
   （release PR 靠这个权限开；不开的话 workflow 会报错）。

## 之后怎么用

- 正常往 main 推 `feat:` / `fix:` 提交后，release-please 会自动开/更新
  一个标题形如 `chore(main): release 1.1.0` 的 PR，里面是版本号提升 +
  CHANGELOG 更新。**不合并就不发布**，可以攒一批再发。
- 合并该 PR 后自动：打 tag `v1.1.0`、创建 GitHub Release、
  更新 `.release-please-manifest.json`。
- 版本号规则：`feat:` 升 minor，`fix:` 升 patch，
  `feat!:` 或提交正文带 `BREAKING CHANGE:` 升 major。
- 与现有 `release.yml`（打包 LocalAgent.exe）的关系：两者独立。
  若想让打 tag 后自动打包，把 `release.yml` 的触发条件对齐到
  `on: push: tags: ['v*']` 即可（注意：用默认 GITHUB_TOKEN 打的 tag
  默认不会再触发其它 workflow，这是 GitHub 的防递归规则；需要串联时
  要给 release-please-action 配一个 PAT token，或把打包 job 直接并进
  上面的 workflow、用 `if: ${{ steps...outputs.release_created }}` 守卫。
  这一步等你确认要不要再做，本批不动现有 release.yml。）

## 回退

删掉 `.github/workflows/release-please.yml` 即停用；
`release-please-config.json`、`.release-please-manifest.json`、
`CHANGELOG.md` 留着无害，删掉也不影响程序运行。
