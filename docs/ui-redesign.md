# UI 重设计（双主题）

2026-12-11。只动 `web/` + 本文件，后端、交互逻辑不动，不引入构建工具或新依赖。
两套主题共用一套 CSS 变量（`html[data-theme]` 切换），不写两套样式表。

## 主题与切换

| 偏好 | 含义 | 解析 |
| --- | --- | --- |
| `system`（默认） | 跟随系统 | `matchMedia('(prefers-color-scheme: dark)')`，系统切换时自动跟变 |
| `dark` | A · Orca 深色 | 固定深色 |
| `light` | B · 浅色简洁 | 固定浅色 |

- 偏好存工作区 `.agent/ui.json` 的 `theme` 字段（`POST /api/ui`），浏览器里只留同值缓存（`localStorage`，键 `wb:<工作区>:theme`，见 `web/js/ui-cache.js`）。沿用现有设置机制，不另起一套；后端 `save_ui` 不校验取值，无需改后端。
- 解析是纯函数 `resolveThemePref(pref, systemDark)`（`ui-cache.js`，node 可测）：`dark`→`dark`、`light`→`light`、`system`/空/非法值→按系统；`applyTheme()` 据此写 `data-theme`、`theme-color` 与代码高亮样式开关。
- 切换入口三处共用同一函数 `setThemePref(pref)`（`01-core.js`）：顶栏「⋯」菜单的主题按钮（三态循环：跟随系统→浅色→深色，即 `THEME_PREFS` 的顺序）、设置页「运行与外观」的三段选择器、命令面板「切换主题」。

## Token 清单

### 颜色

| token | A Orca 深色 | B 浅色简洁 | 用途 |
| --- | --- | --- | --- |
| `--bg` | `#14161c` | `#f3f4f6` | 页面底 |
| `--panel` | `#1c1f27` | `#ffffff` | 弹窗 / 卡片 |
| `--panel2` | `#191c24` | `#f7f8fa` | 次级面 / 输入框底 |
| `--panel3` | `#262a33` | `#eef0f3` | 悬停面 |
| `--text` | `#e7e9ee` | `#1c2333` | 正文 |
| `--muted` | `#9aa3b2` | `#5b6474` | 次要文字 |
| `--border` | `#2c313c` | `#e6e8ee` | 柔和边框 |
| `--border2` | `#3a4150` | `#d0d5dd` | 控件边框 |
| `--accent` | `#8eb4e8` | `#1d4f91` | 文字链接 / 焦点环（平静蓝） |
| `--accent-strong` | `#2f5f9e` | `#1d4f91` | 实心主按钮底 |
| `--accent-strong-h` | `#3d6eaf` | `#163e73` | 实心主按钮悬停 |
| `--accent-tint` | `rgba(142,180,232,.16)` | `rgba(29,79,145,.10)` | 选中 / 焦点光晕 |
| `--danger-solid` | `#b32634` | `#c92a37` | 实心危险按钮底 |
| `--ok` / `--ok-text` | `#10b981` / `#34d399` | `#10b981` / `#0b6f52` | 成功点 / 成功文字 |
| `--err` / `--err-text` | `#f0525d` / `#f87171` | `#f0525d` / `#c92a37` | 失败点 / 失败文字 |
| `--warn` / `--warn-text` | `#f5a623` / `#fbbf24` | `#f5a623` / `#8a5300` | 警告点 / 警告文字 |
| `--code-bg` / `--code-text` | `#12152a` / `#dbe3fb` | `#f6f8fd` / `#24304d` | 代码块 |
| `--shadow-sm/md/lg` | 黑色系 `.35/.55/.65` | 蓝灰系 `.06/.14/.20` | 阴影 |
| `theme-color` | `#14161c` | `#f3f4f6` | 浏览器 chrome |

### 字号（A 紧凑小字，B 常规）

| token | A 深色 | B 浅色 | 用途 |
| --- | --- | --- | --- |
| `--fs-cap` | `11px` | `11px` | 角标 / 状态 pill |
| `--fs-xs` | `12px` | `12px` | 辅助信息 |
| `--fs-sm` | `12px` | `12.5px` | 按钮 / 输入 |
| `--fs-base` | `13px` | `13.5px` | 正文 |
| `--fs-md` | `14px` | `14.5px` | 标题 / 输入正文 |
| `--fs-lg` | `15px` | `16px` | 大标题 |

### 间距（A 收紧，B 留白多；2px 步进档）

| token | A 深色 | B 浅色 |
| --- | --- | --- |
| `--sp-2/4/6/8/10` | 同 B（`2/4/6/8/10px`） | `2/4/6/8/10px` |
| `--sp-12` | `10px` | `12px` |
| `--sp-14` | `12px` | `14px` |
| `--sp-16` | `14px` | `16px` |
| `--sp-18/20/24/32` | `16/16/20/28px` | `18/20/24/32px` |

### 圆角

| token | A 深色 | B 浅色 | 用途 |
| --- | --- | --- | --- |
| `--r-xs` | `8px` | `8px` | 小标签 / 滚动条 |
| `--r-sm` | `8px` | `8px` | 按钮 / 输入框 / 下拉 |
| `--r-md` | `10px` | `12px` | 卡片 / 任务项 |
| `--r-lg` | `14px` | `16px` | 大卡片 |
| `--r-xl` | `16px` | `20px` | 弹窗 |
| `--r-pill` | `999px` | `999px` | 状态 pill / 进度条 |

### 按钮三态（两主题同一规则，只换 token 值）

| 种类 | 底 / 边框 / 文字 | 悬停 | 用途 |
| --- | --- | --- | --- |
| `.btn.primary`（主按钮） | 实心 `--accent-strong` / 无边框 / 白字 `600` | `--accent-strong-h` | 确认、保存、开始作业、新会话 |
| `.btn.danger`（危险） | 实心 `--danger-solid` / 无边框 / 白字 `600` | `color-mix(--err 85%, #000)` | 删除、撤销等不可恢复操作 |
| `.btn.ghost`（次要） | 透明 / 无边框 / `--muted` | `--panel2/3` 底 + `--text` | 取消、拒绝、关闭、清空 |
| `.btn`（普通） | `--panel` 底 / `--border` 边框 / `--text` | `--panel2` | 非确认类次要操作 |

确认弹窗统一款式（都走 `confirmDialog`，或同款 `.btns` 结构）：取消/拒绝/关闭在左用 `.btn.ghost`，确认在右用 `.btn.primary`，删除类确认在右用 `.btn.danger`。已覆盖：删除会话/对话、编辑重发、恢复历史版本、撤销本轮（`confirmDialog`）、重命名（`promptDialog`）、执行确认（`showConfirm`）、记忆添加/编辑、设置页关闭。

## 布局：Kilo 三栏保留

左任务中心 / 中对话 / 右工具产物不变。左栏任务中心按状态分组（`10-workbench.js` 的 `wbGroupTasks`，数据源仍只有 `/api/jobs` 一处）：

| 分组 | 包含状态 | 顺序 |
| --- | --- | --- |
| 运行中 | `running`、`queued`、`stopping` | 最前，组内按时间倒序 |
| 已完成 | `done` | 其次 |
| 闲置 | 其余（`paused`、`canceled`、`failed`、`error`、`stopped`、`interrupted`、`uncertain` 等） | 最后 |

空分组不渲染标题；总数仍只显示最新 20 个（跨组截断）。状态用彩色圆点（`.wb-dot`）：运行中 `--accent`（脉冲）、已完成 `--ok`、失败 `--err`、其余 `--muted`；运行中另有文字 pill（`.wb-st-run`）与进度条。

## 约束

- `web/js/*.js` 是 CRLF，`web/app.css` / `web/index.html` 是 LF：补丁按各文件原换行写回，不得改换行。
- 换主题只换变量值，不改布局结构与交互逻辑；不引入构建工具或新依赖。
