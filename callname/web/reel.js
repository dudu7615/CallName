/**
 * 滚轮引擎：条带自下而上滚动，赢家停在正中高亮带。
 *
 * 所有几何量都从 getBoundingClientRect() 测量得到，不写死像素，
 * 否则 125% DPI 或窗口缩放时赢家会偏离高亮带中心。
 *
 * 层级（style.css 里固定）：.band(z0) -> .strip(z1) -> .fade(z3)。
 */

const ABOVE = 26;   // 赢家上方假名数量
const BELOW = 5;    // 赢家下方假名数量，保证静止时下半格不露白

// 自动模式：从「赢家下方 SPIN_TRAVEL 格」一路滚到赢家。
// 原来只滚约 10 格（H*0.6 + h*8），配合终点斜率趋零的缓动，赢家会在
// 最后一格里停 1.1 秒；改成 20 格 + 更陡的减速后，最后一格只占约 0.4 秒。
// ABOVE 必须 ≥ SPIN_TRAVEL + 半视口，否则起转时条带顶部会露白。
const SPIN_TRAVEL = 20;
// 减速曲线：前段快、末端仍然快速收敛（不是 ease-out 那种长尾巴）。
const SPIN_EASING = 'cubic-bezier(.22,.6,.38,1)';

// 手动停模式：条带是一段假名周期重复多份，靠取模实现无缝循环。
// 点「停」时只前进到最近的下一格（≤1 格），所以周期长度只要够覆盖
// 「当前偏移 + 一个视口」即可。
const MANUAL_PATTERN = 24;      // 一个周期的格数
const MANUAL_REPEATS = 4;       // 周期重复份数，要覆盖停止时可能落到的下标
const MANUAL_CELL_MS = 26;      // 匀速阶段每格耗时
const MANUAL_TICK_EVERY = 3;    // 手动停模式每跨几格响一次（约 13 次/秒）

// 假名池为空时的占位（名单剩 1 人、且要抽的就是他）。绝不能退化成赢家名字，
// 否则转动中就把结果亮出来了。用固定宽度的符号，视觉上仍是「在转」。
const EMPTY_DECOY = '···';

/** @typedef {{ id: number, name: string, weight: number }} Winner */
/** @typedef {{ onTick?: (() => void) | null, onFinish?: (() => void) | null,
 *              onCheer?: (() => void) | null }} ReelHooks */

export class Reel {
  /**
   * @param {HTMLElement} clip  .clip 容器
   * @param {HTMLElement} strip .strip 条带
   * @param {ReelHooks} [hooks] 音效回调；Reel 本身不认识音频，便于单测与替换
   */
  constructor(clip, strip, { onTick = null, onFinish = null, onCheer = null } = {}) {
    this.clip = clip;
    this.strip = strip;
    this.timer = null;
    /** @type {HTMLElement | null} */
    this.winnerEl = null;
    this.reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    /** @type {(() => void) | null} */
    this._onTick = onTick;
    /** @type {(() => void) | null} */
    this._onFinish = onFinish;
    /** @type {(() => void) | null} 手动停模式：每落一台播一次欢呼 */
    this._onCheer = onCheer;

    // 手动停模式的 rAF 循环状态
    /** @type {number} */
    this._raf = 0;
    this._offset = 0;
    this._lastTs = 0;
    this._periodPx = 0;
    this._speed = 0;
    this._cellH = 0;
    this._spinning = false;
    /** @type {string | null} 手动停模式下待揭晓的赢家名字 */
    this._pendingWinner = null;
    /** 单调累加的位移（不取模），跨格计数只能用它 */
    this._travel = 0;
    /** 已经计过数的格数（与 _travel 配套） */
    this._cellMark = 0;
    /** 攒够 MANUAL_TICK_EVERY 格才响一次 */
    this._tickAcc = 0;

    // 自动模式的跨格探针：CSS transition 期间 JS 没有逐帧机会，
    // 只能每帧读一次计算样式里的位移。strip.style.transform 在过渡中
    // 返回的是目标值，不能用。
    /** @type {number} */
    this._probeRaf = 0;
    /** @type {number} */
    this._popTimer = 0;
    /** @type {boolean} */
    this._probing = false;
    this._probeStartY = 0;
    this._probeH = 0;
    this._probeIndex = 0;
  }

  /** 空台位：取消动画并清空内容，避免空位残留上一个名字。 */
  clear() {
    this._cancelLoop();
    this.winnerEl = null;
    this._pendingWinner = null;
    this.strip.replaceChildren();
    this.strip.style.transition = 'none';
    this.strip.style.transform = 'translate3d(0, 0, 0)';
    this.clip.classList.remove('is-kicking');
  }

  /** 重建前销毁：多台布局变化时每个实例都要停掉自己的 rAF / 探针 / 定时器。 */
  dispose() {
    this._cancelLoop();
    window.clearTimeout(this._popTimer);
    this.winnerEl = null;
    this._pendingWinner = null;
    this.strip.replaceChildren();
    this._onTick = null;
    this._onFinish = null;
    this._onCheer = null;
  }

  /** 用名字数组构建条带，winIndex 位置是赢家（先不加高亮，由 reveal() 揭开）。 */
  build(names, winIndex) {
    const frag = document.createDocumentFragment();
    let winner = /** @type {HTMLElement | null} */ (null);
    names.forEach((name, index) => {
      const cell = document.createElement('div');
      cell.className = 'cell';
      cell.textContent = name;
      if (index === winIndex) winner = cell;
      frag.appendChild(cell);
    });
    this.strip.replaceChildren(frag);
    this.winnerEl = winner;
  }

  /** 给赢家格加金色高亮。滚动过程中不调用，避免提前泄露结果。 */
  reveal({ pop = true } = {}) {
    if (!this.winnerEl) return;
    this.winnerEl.classList.add('win');
    if (!pop) return;
    this.winnerEl.classList.add('pop');
    window.clearTimeout(this._popTimer);
    this._popTimer = window.setTimeout(() => {
      if (this.winnerEl) this.winnerEl.classList.remove('pop');
    }, 740);
  }

  /** @private 播结束音；音效失败也绝不能中断抽签流程。 */
  _finishFx() {
    try {
      if (this._onFinish) this._onFinish();
    } catch {
      /* 音效是锦上添花，吞掉 */
    }
  }

  /** @private 播一格 tick，同上。 */
  _tickFx() {
    try {
      if (this._onTick) this._onTick();
    } catch {
      /* 同上 */
    }
  }

  /** 静止时（无动画）把赢家格摆到高亮带中心。 */
  settle() {
    const winner = this.winnerEl;
    if (!winner) return;
    this.strip.style.transition = 'none';
    this.strip.style.transform = `translate3d(0, ${this._restY(winner)}, 0)`;
    // 强制 reflow，确保后续过渡从当前位置开始
    void this.strip.offsetHeight;
  }

  /**
   * 播放抽签动画。赢家全程不加高亮，停稳后才由 reveal() 点亮。
   * @param {string[]} decoys 假名池
   * @param {Winner} winner 赢家
   * @param {number} duration 动画时长 ms
   * @returns {Promise<void>} 动画结束（含兜底超时）
   */
  async spin(decoys, winner, duration) {
    this._cancelLoop();
    const above = this._pick(decoys, ABOVE);
    const below = this._pick(decoys, BELOW);
    const winIndex = above.length;
    this.build([...above, winner.name, ...below], winIndex);

    const winnerEl = this.winnerEl;
    if (!winnerEl) return;

    if (this.reduced) {
      this.settle();
      this.reveal();
      this._finishFx();
      return;
    }

    const h = winnerEl.getBoundingClientRect().height;
    const H = this.clip.clientHeight;
    const restY = this._restY(winnerEl, h, H);

    // 起点在下方：固定滚 SPIN_TRAVEL 格，让「自下而上」明确可读。
    // 不再用 H*0.6 + h*8：那个式子把位移绑在视口高上，格高小时滚格数太少，
    // 同样 2 秒里格子数不够，看起来反而更慢。
    const startY = restY + h * SPIN_TRAVEL;
    this.clip.classList.remove('is-kicking');
    this.strip.style.transition = 'none';
    this.strip.style.transform = `translate3d(0, ${startY}px, 0)`;
    void this.strip.offsetHeight;

    await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        this._stopProbe();
        this.strip.removeEventListener('transitionend', onEnd);
        window.clearTimeout(this.timer);
        resolve();
      };
      const onEnd = (event) => {
        if (event.target === this.strip && event.propertyName === 'transform') finish();
      };
      this.strip.addEventListener('transitionend', onEnd);
      // 窗口被遮挡时 QtWebEngine 可能丢 transitionend
      this.timer = window.setTimeout(finish, duration + 400);

      this._startProbe(startY, h);
      this.strip.style.transition = `transform ${duration}ms ${SPIN_EASING}`;
      this.strip.style.transform = `translate3d(0, ${restY}px, 0)`;
    });

    // 停稳之后才点亮赢家，滚动过程中不泄露结果
    this.reveal();
    this._finishFx();
  }

  /** 下一次抽签前的“跳变”：换内容并瞬间归位，用户看不到中间静止帧。 */
  kick(decoys, winner) {
    this._cancelLoop();
    const above = this._pick(decoys, ABOVE);
    const below = this._pick(decoys, BELOW);
    this.build([...above, winner.name, ...below], above.length);
    this.settle();
    this.reveal({ pop: false });
    this.clip.classList.add('is-kicking');
    window.setTimeout(() => this.clip.classList.remove('is-kicking'), 140);
  }

  /* ---------- 手动停模式：持续旋转 + 立即停格 ---------- */

  /**
   * 开始持续旋转。条带全部是假名，赢家名字只在点「停」的那一刻写进落点格，
   * 所以转动过程中不会提前泄露结果。
   * @param {string[]} decoys 假名池
   * @param {Winner} winner 赢家
   * @returns {boolean} false = prefers-reduced-motion，已直接停稳点亮，调用方按普通模式收尾
   */
  startInfinite(decoys, winner) {
    this._cancelLoop();
    const pool = decoys.length ? decoys : [EMPTY_DECOY];
    const total = MANUAL_PATTERN * MANUAL_REPEATS;
    const frag = document.createDocumentFragment();
    for (let index = 0; index < total; index += 1) {
      const cell = document.createElement('div');
      cell.className = 'cell';
      cell.textContent = pool[index % pool.length];
      frag.appendChild(cell);
    }
    this.strip.replaceChildren(frag);
    this._pendingWinner = winner.name;
    this.winnerEl = null;
    this._offset = 0;
    this._travel = 0;
    this._cellMark = 0;
    this._tickAcc = 0;
    this.strip.style.transition = 'none';
    this.strip.style.transform = 'translate3d(0, 0, 0)';
    void this.strip.offsetHeight;

    // 必须从 strip 里取：replaceChildren 之后 fragment 已被清空
    const first = this.strip.firstElementChild;
    const h = first instanceof HTMLElement ? first.getBoundingClientRect().height : 0;
    this._cellH = h;
    this._periodPx = MANUAL_PATTERN * h;

    if (this.reduced || h <= 0) {
      this._landNext();
      return false;
    }

    this._speed = h / MANUAL_CELL_MS;
    this._spinning = true;
    this._lastTs = 0;
    this._raf = requestAnimationFrame((ts) => this._tick(ts));
    return true;
  }

  /**
   * 立即停：不插播任何补间动画，直接落到当前偏移之后的最近一格并点亮结果。
   * 「最近的一格」= 下一个格中心与高亮带中心对齐的位置，最多前进不到一格。
   */
  stopInfinite() {
    if (!this._spinning) return;
    this._landNext();
  }

  /** 当前是否在持续旋转（手动停模式）。 */
  isSpinning() {
    return this._spinning;
  }

  /** @private 立刻停到下一格，把赢家名字写进那一格并点亮。 */
  _landNext() {
    if (this._raf) cancelAnimationFrame(this._raf);
    this._raf = 0;
    this._spinning = false;

    const h = this._cellH;
    const H = this.clip.clientHeight;
    const cells = /** @type {HTMLElement[]} */ ([...this.strip.children]);
    if (!h || cells.length === 0) return;

    // 格 i 居中时需要的偏移 = i*h + h/2 - H/2；取比当前偏移大的最小 i。
    const phase = h / 2 - H / 2;
    const raw = Math.floor((this._offset - phase) / h) + 1;
    const index = Math.max(0, Math.min(raw, cells.length - 1));

    const cell = cells[index];
    if (this._pendingWinner !== null) cell.textContent = this._pendingWinner;
    this.winnerEl = cell;
    this._settleCell(cell);
    // 落格是瞬时的，tick 停在这里就够了，最后报一个结束音
    this._tickAcc = 0;
    this.reveal();
    this._finishFx();
    this._cheerFx();
  }

  /** @private 手动停模式每停一台播一次欢呼；失败不影响抽签。 */
  _cheerFx() {
    try {
      if (this._onCheer) this._onCheer();
    } catch {
      /* 音效是锦上添花，吞掉 */
    }
  }

  /** @private 匀速阶段：每帧推进 offset，取模换行（内容周期重复所以无缝）。 */
  _tick(ts) {
    if (!this._spinning) return;
    // 窗口被遮挡时浏览器会把 rAF 降到 1Hz，夹住 dt 防止一帧跳过好几格
    const dt = this._lastTs ? Math.min(ts - this._lastTs, 64) : 16;
    this._lastTs = ts;
    const delta = this._speed * dt;
    this._offset = (this._offset + delta) % this._periodPx;
    // offset 会归零，跨格计数必须用不取模的 _travel
    this._travel += delta;
    this.strip.style.transform = `translate3d(0, ${-this._offset}px, 0)`;
    this._countTicks();
    this._raf = requestAnimationFrame((next) => this._tick(next));
  }

  /** @private 手动停模式：跨 MANUAL_TICK_EVERY 格响一次，避免 38 格/秒糊成噪声。 */
  _countTicks() {
    const h = this._cellH;
    if (!h) return;
    const crossed = Math.floor(this._travel / h) - this._cellMark;
    if (crossed <= 0) return;
    this._cellMark += crossed;
    this._tickAcc += crossed;
    while (this._tickAcc >= MANUAL_TICK_EVERY) {
      this._tickAcc -= MANUAL_TICK_EVERY;
      this._tickFx();
    }
  }

  /** @private 把指定格瞬间摆到高亮带中心（不减高亮，交给 reveal）。 */
  _settleCell(cell) {
    if (!cell) return;
    this.strip.style.transition = 'none';
    this.strip.style.transform = `translate3d(0, ${this._restY(cell)}px, 0)`;
    void this.strip.offsetHeight;
  }

  /** @private 取消 rAF 与待执行的 transition 兜底定时器。 */
  _cancelLoop() {
    if (this._raf) cancelAnimationFrame(this._raf);
    this._raf = 0;
    this._stopProbe();
    window.clearTimeout(this.timer);
    this.timer = null;
    this._spinning = false;
  }

  /**
   * @private 启动自动模式的跨格探针。
   * 读计算样式而不是 strip.style.transform：过渡中的内联样式是目标值，
   * 一帧也读不出中间位置。
   * @param {number} startY 起始位移
   * @param {number} h 单格高度
   */
  _startProbe(startY, h) {
    this._stopProbe();
    if (h <= 0) return;
    this._probeStartY = startY;
    this._probeH = h;
    this._probeIndex = 0;
    this._probing = true;
    this._probeRaf = requestAnimationFrame(() => this._probe());
  }

  /** @private 每帧比对已走过的格数；一帧跨多格也只响一记，交给 Sfx 节流。 */
  _probe() {
    if (!this._probing) return;
    try {
      // translate3d 在计算样式里可能被序列化成 matrix3d，用 DOMMatrix 统一取 m42
      const matrix = new DOMMatrix(getComputedStyle(this.strip).transform);
      const ty = matrix.m42;
      if (Number.isFinite(ty)) {
        // +1e-6 防止浮点误差把刚跨过的一格判成没跨过
        const index = Math.floor((this._probeStartY - ty) / this._probeH + 1e-6);
        if (index > this._probeIndex) {
          this._probeIndex = index;
          this._tickFx();
        }
      }
    } catch {
      // 计算样式读不出来就放弃这一帧，探针继续
    }
    this._probeRaf = requestAnimationFrame(() => this._probe());
  }

  /** @private */
  _stopProbe() {
    this._probing = false;
    if (this._probeRaf) cancelAnimationFrame(this._probeRaf);
    this._probeRaf = 0;
  }

  /** @private 空池时用占位符，避免 `pool.length === 0` 得到 undefined 格。 */
  _pick(pool, count) {
    const source = pool.length ? pool : [EMPTY_DECOY];
    const list = [];
    for (let index = 0; index < count; index += 1) {
      list.push(source[index % source.length]);
    }
    return list;
  }

  /** @private 赢家格相对条带顶部的负偏移。 */
  _restY(winnerEl, h, H) {
    const height = h ?? winnerEl.getBoundingClientRect().height;
    const clipHeight = H ?? this.clip.clientHeight;
    const index = [...this.strip.children].indexOf(winnerEl);
    return Math.round(clipHeight / 2 - height / 2 - index * height);
  }
}
