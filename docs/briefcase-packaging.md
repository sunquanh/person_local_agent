# Briefcase 打包（Windows）

> ⚠ **配置未经 Windows 实测。** 本配置在 Linux 开发机上编写，只验证了
> TOML 可解析、sources 路径存在、入口包可导入；`briefcase build/package`
> 的实际产物、安装器行为、运行时路径都需要在 Windows 上实测后才能算数。

## 与现有 PyInstaller 路径的关系

两条路并存，互不影响：

| | PyInstaller（现有，发布用） | Briefcase（本配置，备选） |
|---|---|---|
| 配置 | `local_agent.spec` + `tools/build_release.py` + release.yml | `pyproject.toml` 的 `[tool.briefcase]` |
| 产物 | 单文件 `LocalAgent.exe`（约 25MB） | 安装器（MSI）+ 自带 Python 运行时目录 |
| 入口 | `start.py` | `localagent/__main__.py` 转调 `app.main()` |
| 办公依赖 | hiddenimports 内置 | `requires` 随包安装 |
| 状态 | 已发布 v1.0 | **未实测** |

Briefcase 的潜在好处：自带完整运行时（用户机器不用装 Python、不用
担心解释器版本命中问题），安装/卸载走系统安装器；代价是产物体积
更大、构建链更重。在 Windows 实测通过前，发布仍走 PyInstaller。

## Windows 上构建

前置：Windows 10/11、Python 3.11+、联网（首次构建要下载 Briefcase
的 Python 支持包与五个办公依赖；离线机无法首次构建）。

```powershell
py -m pip install briefcase
cd person_local_agent
briefcase create windows
briefcase build windows
briefcase run windows        # 先本地跑起来验证
briefcase package windows    # 出安装器
```

产物位置（Briefcase 约定，未实测）：

- 构建目录：`build\localagent\windows\app\`
- 安装器：`dist\` 下的 `.msi`（文件名含版本号）

## 已知限制 / 实测时要核对的点

1. **console_app**：本程序靠控制台横幅沟通，配置里设了
   `console_app = true`（需 briefcase >= 0.3.19）。若所装版本不认
   这个键，构建会报错或出无窗口 app——先升级 briefcase。
2. **sources 里的单文件**（`app.py`、`start.py`、`encrypt_key.py`、
   `config.example.json`）：Briefcase 官方推荐 sources 放包目录；
   单文件能否原样拷进 `app_packages` 未实测。若构建报错或运行时
   `import app` 失败，把这几个文件挪进 `localagent/` 包内并改
   `__main__.py` 的导入路径。
3. **数据目录可写性**：`app.py` 的 `BASE_DIR` 是其所在目录，Briefcase
   下即安装目录内的 `app_packages`。每用户安装（%LocalAppData%）
   可写；若装到 Program Files，config/指针/vendor 写入会失败。
   实测时确认安装范围，或在设置页把工作区切到自己的文件夹
   （已支持热切换）；`vendor/` 一键安装在打包形态下会被拒绝
   （无 pip），办公依赖已随包内置，不受影响。
4. **LICENSE**：仓库暂无 LICENSE 文件，配置里用内联文本占位；
   正式分发前补 LICENSE 并改回 `license = { file = "LICENSE" }`。
5. **cryptography 不打包**：加密凭证走标准库兜底算法；想要
   AES-256-GCM 需在 `requires` 里加 `cryptography` 后重打包，
   见 docs/credentials.md。
6. 版本号在 `pyproject.toml` 与 `.release-please-manifest.json`
   各有一份（当前都是 1.0.0），发版时两处一起改。
