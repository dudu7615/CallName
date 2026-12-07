# CLAUDE.md

## 项目

随机点名器（中文课堂用）。pywebview 桌面壳 + 原生 HTML/CSS/JS 前端 + SQLite（SQLModel）。
Python 3.14，依赖用 uv 管理。

## 硬性规则（每次都严格执行）

1. **依赖与运行一律用 `uv`**：`uv add` / `uv sync` / `uv run ...`。
2. **禁止 `pip` 和 `uv pip install`**。要加依赖就用 `uv add`（它会同时写 `pyproject.toml` 和 `uv.lock`）。
3. **日志只用 `loguru`，且用默认输出格式**：`from loguru import logger`。
   **禁止 `print()` 和 `logging` 模块**；**禁止自定义 `format=`**。
   - 应用入口配置一次：`logger.remove(); logger.add(sys.stderr, level="INFO")` —— 不传 `format`，
     保持 loguru 默认格式（`时间 | 级别 | 位置 | 消息`）。
   - 需要落文件时同样不传 `format`：`logger.add("callname.log", rotation="1 MB", retention=3)`。
   - 库代码只 `logger.debug/info/warning/error/exception(...)`，不做全局配置。
   - 用户可见的错误信息由 API 信封返回给前端，日志只做诊断，不要把日志当 UI。
4. **类型检查必须全绿**：`uv run mypy . --explicit-package-bases`（strict 模式）。
   - 所有函数签名、返回值都要有注解；`disallow_untyped_defs` 等 strict 项不得关。
   - **非必要不用 `Any`**。需要表达「任意 JSON」时用 pydantic 模型或
     `dict[str, object]` / `list[object]`，实在绕不开才 `Any` 并写注释说明原因。
   - `pyproject.toml` 里配好 `[tool.mypy] strict = true` 与
     `explicit_package_bases` / `mypy_path`，确保 `uv run mypy . --explicit-package-bases` 直接可跑。
   - 第三方库缺 stub 时用 `[[tool.mypy.overrides]]` 的 `ignore_missing_imports` 局部豁免，
     不要全局关掉 strict。
5. **所有类型结构必须用 `pydantic`**：配置、消息、API 请求/响应、抽签结果、导入预览、
   列表项、状态快照、错误信封——**所有**跨函数/跨模块/跨 pywebview 桥传递的结构都必须是
   `BaseModel`（或 SQLModel，它本身即 pydantic 模型）。
   - **不要用 `TypedDict`**，不要用 `NamedTuple`，不要在模块间传裸 `dict` / `tuple`。
   - 只有在函数内部临时用一下的局部变量可以是普通结构，但一旦要返回值或传参就建模。
   - 枚举用 `StrEnum`，可选值用 `Literal`，字段加 `Field(description=...)`。
   - 跨 pywebview 桥返回前 `model_dump(mode="json")`，保证可 `json.dumps`。
   - 前端 JS 侧的 `JSDoc` 注释应与这些模型的字段保持一致。
6. **每完成一件事提交一次 commit**：一个独立可验证的改动 = 一个 commit，
   `-m` 写清「做了什么 + 为什么」，不要 `update`、`fix` 这种空话。
   提交前必须 `uv run pytest -q` 和 `uv run mypy . --explicit-package-bases` 都通过。

## 常用命令

```bash
uv sync
uv run main.py            # 主窗口（抽签）
uv run main.py --manage   # 名单管理窗口（需管理员密码）
uv run main.py --auto 3   # 自测：自动连抽 3 次（配合 xwd 截图验收）
uv run pytest -q
uv run mypy . --explicit-package-bases
uv sync --group build && uv run pyinstaller packaging/main.spec   # 打包（仅 Windows）
```

## 架构要点（改代码前必读）

- **API 方法必须是普通 `def`**：pywebview 的 js_api 在独立线程执行并 `json.dumps` 返回值。
  `async def` 会直接报错；返回值必须先转成 pydantic 模型再 `model_dump(mode="json")`。
- **SQLAlchemy `Session` 不是线程安全的**：每次调用用 `with db.session() as s:` 新建。
  engine 设 `connect_args={"check_same_thread": False}`，PRAGMA 用
  `event.listens_for(engine, "connect")` 挂到每条新连接上。
- **`draw_count` 只能原子自增**：`update(Person).values(draw_count=Person.draw_count + 1)`。
  ORM 读-改-写会静默丢更新（并发实测只记到 133/800）。
- **SQLModel 时间戳必须 timezone-aware**：用 `datetime.now(timezone.utc)`，
  否则 `commit()` 抛 `ValueError: Datetime values must have timezone information`。
- **权重 = 优先级**（Plackett–Luce 无放回抽样）。不要改成频率加权——那会破坏
  「每人每轮恰好一次」。UI 文案必须写清这一点。
- **多台布局在 `web/reels.js`**（`ReelBoard`）：最多 3×3 = 9 台，**台数不随窗口缩小**，
  按容器实测宽高和 Canvas 实测的最长姓名宽度算单台尺寸，窗口小就整体等比缩小。
  所有尺寸通过 `--cols/--rows/--item/--reel-height` 下发。**`.reels` 不能加 `min(1180px, 94vw)`
  这类宽度上限**，否则宽窗口永远排不到 3 列（实测 1910px 窗口只出到 4 台）。
  姓名字宽只能用 Canvas 量：DOM 里 `.cell` 的 `font-size` 是 `calc(var(--item)*.59)`，
  而布局阶段 `--item` 还没定，DOM 实测会进入循环依赖。
  `ITEM_FLOOR = 8` 不是「最小可用尺寸」，只是防宽高为 0 时字号退化；正常窗口远大于它。
  布局重建会 `dispose()` 所有旧 `Reel` 并重建 DOM，所以**旋转中绝不重建**：
  resize / 字体就绪只置 `layoutDirty`，停稳后由 `_afterIdle()` 补一次。
- **多台编排也在 `ReelBoard`**：自动模式 `spinAll()` 同帧起转、台位索引洗牌后
  第 i 台 `duration = base + 累计 random(240..480)`（`main.js` 的 `SPIN_MS = 2000`）；
  手动模式 `startAll()` 全部持续转、
  `stopNext()` 每次按从左到右停一台，`main.js` 用 `state.pendingStops` 同步按钮上的
  「停 (剩 N)」。`onTick` 所有台共用一个回调，`onFinish(index)` 由 `_rebuild` 逐台
  包闭包带出台位号（撒花要落在中奖那一台），`onCheer(index)` 同理；
  `finish` 的 250ms 节流会让停得极近时少响。
- **自动模式的位移与缓动**（`reel.js`）：`SPIN_TRAVEL = 20` 格，缓动
  `cubic-bezier(.22,.6,.38,1)`。**不要改回 `H*0.6 + h*8` 配 `.08,.82,.06,1`**：
  那条曲线终点斜率趋零，赢家会在最后一格里停 1.1 秒（「停在最后一个名字处太久」
  就是这么来的）。`ABOVE = 26` 必须 ≥ `SPIN_TRAVEL + 半视口`，否则起转时条带顶部露白。
- **台数上限**（`meta.draw_slots`，0 = 自动）：`board.userSlots` 为固定台数，
  `lanes = min(9, userSlots || 9, 名单人数)`——窗口大小不参与，只有名单人数会压台数。
  固定台数时按该台数所需行列单独算 `item`（`biggest(pick)`）。
  网格列数固定 `min(3, lanes)`，行数 `ceil(lanes/cols)`——**不能沿用最大布局的行列**，
  否则「2×2 只摆 3 台」恢复成 6 台时会退化成一行 6 列。
  旋转中改动只置 `layoutDirty`，`_afterIdle()` 用 `relayout(true)` 强制重建；
  `onRebuilt` 里要 `syncButton()`，否则台数读数停在旧值。
- **批量抽签不变量**（`draw.py` 的 `draw_many`）：同一批结果按**姓名**去重（库里允许同名，
  但一屏并排出现两个同名像抽重了），本批中奖者从所有台的假名池里排除（否则另一台转动中
  会闪出本批结果）。余量不够时少抽、不跨轮；`_pick_many` 每步 `remove` 以保持权重=优先级。
  **整批落库必须是一个事务**（`db.record_draws`）：逐条提交时中途失败会留下
  「记了次数但界面上没展示」的人，他们下一批还能被抽到。假名池空时返回 `[]`，
  前端用 `···` 占位——**任何情况下都不能把赢家名字放回假名**，那就是转动中剧透。
- **手动停模式**（`draw_mode=manual`，存 `meta`）：主按钮第一下抽签并启动 rAF
  匀速循环，之后**每点一次停一台**（`board.stopNext()`，从左到右），全部停完才收尾。
  落格是**瞬时**的——不播补间动画、不 await，变量是 `spinning`。
  条带是假名池循环填充 `MANUAL_PATTERN * MANUAL_REPEATS` 格，赢家名字**不在条带里**，
  只在点停时写进落点格（否则转动中会泄露结果）。落点 = 严格大于当前偏移的
  最小居中位置，最多前进 1 格，所以「点停→出结果」在同一帧完成。
  改这块时注意：`strip.replaceChildren(frag)` 会清空 fragment，量格高必须从
  `strip.firstElementChild` 取，否则格高为 0、转盘根本不动（踩过一次）。
  几何仍由 `_restY()` 实测，不要写死像素。
- **音效挂在 Reel 的 `onTick` / `onFinish` 回调上**（`web/sfx.js`，Web Audio）。
  自动模式是**一次 CSS transition，没有逐帧代码**，跨格靠 `spin()` 里另起的 rAF
  探针：每帧读 `getComputedStyle(strip).transform` 的 `m42`。过渡期间
  `strip.style.transform` 返回的是**目标值**，拿它算格数只会得到「一次跨完」。
  手动模式 `_offset` 会对 `_periodPx` 取模归零，跨格计数必须用不取模的 `_travel`。
  手动模式约 38 格/秒，按 `MANUAL_TICK_EVERY = 3` 抽稀，逐格播会糊成噪声。
  `--auto` 的 `evaluate_js` 点击不是可信手势，**音频必然静默**，这是预期；
  核对回调是否跑到请看 `__state()` 的 `ticks` / `finishes`（原始次数）与
  `ticks_played` / `finishes_played`（真正发声次数）。
- **本轮已抽集合只在内存里**（`DrawSession._drawn`），不持久化；`draw_count` 才持久化。
  这是两个不同概念，文案不要混。
- **设置窗口的锁是后端强制的**：`ManageApi` 未解锁时所有业务方法都返回 `LOCKED`。
  新增业务方法必须走 `self._call(...)`（默认 guard），不要自己写 try/except；
  `list_people` / `stats` / `pick_import_file` 曾经就是漏网的。密码只存 Argon2id
  哈希（`meta.admin_password`），解锁态是本进程内存，窗口关闭即失效。
  **密码写入必须走 `db.replace_admin_password(expected, new)`**：先读后写会让
  两个管理窗口互相静默覆盖；条件写失败要回 `ALREADY_CONFIGURED` /
  `PASSWORD_CONFLICT`。校验前先过 `auth._within_limits()`，因为 Argon2 会按
  哈希串里写的参数分配内存，手工改库塞进极端参数会吃光内存。
  **程序不提供重置密码入口**：只有手工删掉 `meta` 里 `admin_password` 行，
  窗口才会回到「设置密码」。这是刻意的，别为了「方便」加回 `--reset-password`。
  这是课堂防误触，不是安全边界——别在文档里把它说成权限系统。
- **滚轮几何全部测量得出**（`getBoundingClientRect`），不要写死像素，否则 125% DPI 会偏。
  层级顺序：`.band`(z-index:0) → `.strip`(z-index:1) → `.fade`(z-index:3)，不能换。
- **Linux 钉死 `gui="qt"`**：pywebview 在 Linux 会先试 GTK，装了 PyGObject 就会悄悄换后端。
- **依赖标记**：`pyside6` / `qtpy` 仅 `sys_platform == 'linux'`。Windows 走 WebView2，
  打包时不应出现任何 Qt 包。
- **`web/` 必须平铺**：pywebview 的 HTTP 根 = 传入 HTML 的所在目录，嵌套子目录会 404。
- **冻结后路径分两套**：`paths.BUNDLE`（资源，=`_internal/`）与 `paths.APP_DIR`
  （exe 所在目录，可写，`callname.db` / `callname.log` 落这里）。spec 里前端必须
  打到 `callname/web`，对不上是白屏而不是构建失败。
- **`pywebview` 在 Windows 运行期才 import `platforms.winforms`**，spec 里必须显式
  `hiddenimports`；`webview.platforms.qt` 不能列，Windows 产物里不该有 Qt。
- **字体随包分发**：`web/MapleMono-NF-CN-Regular.ttf`（OFL 1.1，许可证 `web/OFL.txt`）。
- **音效随包分发**：`web/tick.ogg` / `web/finish.ogg` 来自 Kenney Interface Sounds 1.0
  （CC0 1.0，出处与 sha256 见 `web/Kenney-Audio-LICENSE.txt`）。静音开关存
  `meta.sound_enabled`，缺省为开；它只是课堂便利，不是权限系统。
  欢呼 `web/cheer.mp3` 来自 BigSoundBank（CC0 1.0，见 `web/CC0-Celebration-LICENSE.txt`），
  用 `Promise.allSettled` 加载——**缺这个文件只能少欢呼，不能让 tick/finish 一起失效**。
  播法：自动模式整批停完一次（`doDraw` 里 `await board.spinAll` 之后）；
  手动停模式**每停一台一次**（`Reel._landNext` 的 `_cheerFx` → `onCheer(index)`）。
- **逐台配色在 `web/theme.css`**：`.reel:nth-child(9n+k)` 只声明 `--lane-hue`，
  `.reel` 再按主题派生 `--lane/--lane-bright/--lane-soft/--lane-line/...`。
  用纯 CSS 而不是 JS 逐个设变量：重建台位（缩放、改台数）时不会错位。
  深色下文字用 `--lane-bright`（62% 亮度的紫色对比度只有 4.0），亮色下整套
  压到 32%/26% 亮度。**不要在 `.reel` 上加 padding/border**（滚轮几何全靠实测）。
- **亮暗主题**：令牌集中在 `style.css` 的 `:root`，亮色只在
  `:root[data-theme="light"]` 覆写，组件规则不要写死颜色。主题存 `meta.theme`，
  首帧靠 `app.py` 的 `_page_url()`（URL fragment `#theme=`）+ `web/theme-boot.js`
  同步脚本，**两者缺一都会在启动时闪一下另一种底色**。管理窗口是独立进程，
  已打开的窗口不会实时跟随。金色文字统一用 `--gold-text`（`--gold` 是按钮底色，
  在浅底上直接当文字用会看不清）。
- **撒花在 `web/confetti.js`**：canvas 粒子，按屏幕坐标画，与台位 DOM 不绑定；
  颜色读 `--lane` 系列所以跟着主题走。**canvas 必须真的 `appendChild` 进 DOM**
  （曾经只建了节点没挂载，计数在涨但一个像素都看不到）。`.confetti-layer` 的
  z-index 必须低于 `.controls`（按钮已提到 z-index:5），否则粒子会盖住按钮。
- **字体只有 Regular 一个字重**：`font-weight: 700` 不会真的加粗——强调用颜色、
  `text-shadow` 或 `-webkit-text-stroke`。改 `--item` 时不要给 `.cell` 加 padding/border：
  `reel.js` 的 `_restY` 按单元格实测高度定位，高度被撑开会让赢家偏离高亮带。

## 数据

- `callname.db` 在程序目录旁，已被 `.gitignore` 忽略，不要提交。
- 表：`person`（权重 / 累计次数 / 启用）、`draw_log`（审计）、
  `meta`（`roster_version` / `cycle` / `admin_password` / `draw_mode` / `sound_enabled` /
  `draw_slots` / `theme`）。
- 迁移：`PRAGMA user_version` + `MIGRATIONS` 列表；加迁移时追加函数并递增版本号。

## 测试与验收

- 单测覆盖数据层、抽样语义、导入解析、API 信封。
- 端到端：`uv run main.py --auto N` + `xdotool search --name 点名` + `xwd` / `ffmpeg` 截图。
  **不要用 `xdotool click`** —— 合成鼠标事件落不到 QtWebEngine 页面里（实测无效）。

## 提交习惯

一个独立改动一个 commit（chore → db → draw → ui → manage → docs），
每个 commit 前跑 `uv run pytest -q` 与 `uv run mypy . --explicit-package-bases`。
