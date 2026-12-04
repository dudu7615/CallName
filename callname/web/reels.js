/**
 * 多台滚轮的布局与编排。
 *
 * 台数不写死：最多 3×3 = 9 台，按容器可用宽高和最长姓名实测宽度算每台尺寸。
 * **不设最小尺寸**：窗口再小也是同样的台数，整体等比缩小（名字始终能放进格宽）。
 * 所有尺寸通过 CSS 变量下发（--cols / --rows / --item / --reel-height），
 * 滚轮内部仍然实测几何。
 *
 * 单台动画仍在 reel.js；这里只负责「什么时候让哪一台开始/停下」。
 */

import { Reel } from './reel.js';

const MAX_SLOTS = 9;
const MAX_COLS = 3;
const MAX_ROWS = 3;
const LANE_GAP = 16;
const ITEM_RATIO = 3.4;     // 视口高 = 3.4 格（与 --reel-height 一致）
const TEXT_PAD = 1.12;      // 名字两侧留一点余量
const DEFAULT_TEXT_RATIO = 4.0;
// .cell 的 font-size = calc(var(--item) * .59)，与 main.css 保持一致。
// 必须乘上：不放宽的话 3 个中文字的姓名会把所需宽度高估到约两倍，
// 1280×760 只能排 2 列，而按实际字号能排 3 列。
const TEXT_SIZE = 0.59;
// 只防「宽高为 0 / 极端尺寸」时字号退化成 0；正常窗口远大于它。
const ITEM_FLOOR = 8;

/** @typedef {{ id: number, name: string, weight: number, decoys: string[] }} Slot */
/** @typedef {{ cols: number, rows: number, item: number, slots: number }} Layout */
/**
 * @typedef {(index: number) => void} LaneHook 台位级回调，index 是建台时的顺序
 * @typedef {{
 *   onTick?: () => void,
 *   onFinish?: LaneHook,
 *   onBatchDone?: () => void,
 * }} ReelHooks
 */

/** 用 Canvas 量「最长姓名在 100px 字号下占多少宽度」，避免按字符数瞎猜。 */
function measureTextRatio(names, fontFamily) {
  if (!names.length) return DEFAULT_TEXT_RATIO;
  try {
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    if (!ctx) return DEFAULT_TEXT_RATIO;
    ctx.font = `100px ${fontFamily}`;
    let widest = 1;
    for (const name of names) {
      widest = Math.max(widest, ctx.measureText(name).width);
    }
    return widest / 100;
  } catch {
    return DEFAULT_TEXT_RATIO;
  }
}

export class ReelBoard {
  /**
   * @param {HTMLElement} container  #reels
   * @param {HTMLTemplateElement} template  #reel-template
   * @param {ReelHooks} hooks 音效回调，所有台共用
   */
  constructor(container, template, hooks) {
    this.container = container;
    this.template = template;
    this.hooks = hooks;
    /** @type {Reel[]} */
    this.reels = [];
    /** @type {Layout} */
    this.layout = { cols: 1, rows: 1, item: 0, slots: 1 };
    /** @type {string[]} */
    this.names = [];
    /** @type {number} 用户设定台数；0 = 按窗口自动（上限 9） */
    this.userSlots = 0;
    /** @type {number} 当前窗口+名单能放下的台数上限（relayout 里更新） */
    this.capacity = MAX_SLOTS;
    this.spinning = false;
    /** 开奖请求已发出、结果还没回来；此时绝不能重建台位 */
    this.starting = false;
    this.layoutDirty = false;
    /** @type {(() => void) | null} */
    this._onRebuilt = null;
    this._resizeTimer = 0;
    this._onResize = () => this._scheduleLayout();
  }

  /** 注册窗口尺寸变化；旋转中只标脏，等空闲再重排。 */
  attach() {
    window.addEventListener('resize', this._onResize);
  }

  detach() {
    window.removeEventListener('resize', this._onResize);
    window.clearTimeout(this._resizeTimer);
  }

  /** @param {string[]} names 当前启用名单，用于实测最长姓名宽度 */
  setNames(names) {
    this.names = names;
  }

  /**
   * 用户设定的台数（0 = 自动）。固定台数时装不下就用更小的 item，
   * 但不超过窗口能放下的上限；调用方负责随后 relayout()。
   * @param {number} slots
   */
  setUserSlots(slots) {
    this.userSlots = Math.max(0, Math.min(slots, MAX_SLOTS));
  }

  /**
   * 重新计算布局；尺寸没变就不重建 DOM（重建会打断动画并闪一下）。
   * @param {boolean} [force] 名单人数变化时也要重建
   * @returns {boolean} 是否发生了重建
   */
  relayout(force = false) {
    const width = this.container.clientWidth;
    const height = this.container.clientHeight;
    if (width <= 0 || height <= 0) return false;

    const style = getComputedStyle(document.body);
    // 字体还没加载好时实测值会偏，main.js 在 document.fonts.ready 后会再调一次
    const ratio = measureTextRatio(
      this.names,
      style.getPropertyValue('--font-mono') || 'monospace',
    );

    const biggest = (pick) => {
      let best = /** @type {Layout | null} */ (null);
      for (let rows = 1; rows <= MAX_ROWS; rows += 1) {
        for (let cols = 1; cols <= MAX_COLS; cols += 1) {
          if (pick && !pick(cols, rows)) continue;
          const cellW = (width - LANE_GAP * (cols - 1)) / cols;
          const cellH = (height - LANE_GAP * (rows - 1)) / rows;
          if (cellW <= 0 || cellH <= 0) continue;
          const item = Math.min(cellH / ITEM_RATIO, cellW / (ratio * TEXT_SIZE * TEXT_PAD));
          const slots = cols * rows;
          if (
            !best
            || slots > best.slots
            || (slots === best.slots && item > best.item)
          ) {
            // 至少 1px：Math.floor 在极端窄窗口下可能得到 0，那会让整台滚轮隐形
            best = { cols, rows, item: Math.max(1, Math.floor(item)), slots };
          }
        }
      }
      return best;
    };

    // 挑台数最多的组合：**不设最小尺寸**，窗口再小也是 9 台、整体等比缩小。
    let best = biggest();
    // 固定台数时按实际需要的行列单独算 item：只要 3 台却沿用 3×2 的格高
    // 会让数字偏小，反过来 6 台用 3×1 的格子则根本放不下。
    if (this.userSlots) {
      const cols = Math.min(MAX_COLS, this.userSlots);
      const rows = Math.ceil(this.userSlots / cols);
      const fitted = biggest((c, r) => c === cols && r === rows);
      if (fitted) best = fitted;
    }
    // 极端尺寸下连一台都算不出来时，给一个能用的最小值，不白屏
    if (!best) best = { cols: 1, rows: 1, item: ITEM_FLOOR, slots: 1 };

    // 台数上限：自动模式 = 9 台（不论窗口大小，等比缩小）；
    // 固定模式 = 用户设定。两者都不超过启用人数，至少 1 台。
    // 空名单按上限摆：去掉最后几个名字时布局不能跟着一跳一跳地缩。
    const rosterCap = this.names.length || MAX_SLOTS;
    this.capacity = Math.min(MAX_SLOTS, Math.max(1, rosterCap));
    const wanted = this.userSlots || MAX_SLOTS;
    const lanes = Math.min(this.capacity, wanted);
    // 实际网格要装下 lanes：最多 3 列，行数按需补。
    // 不能沿用 best 的行列——比如「2×2 只摆 3 台」再调回 6 台时，
    // 2×2 放不下，必须补成 3×2，而不是退化成一行 6 列。
    const cols = Math.min(MAX_COLS, lanes);
    const rows = Math.ceil(lanes / cols);
    // 台数变多后行列变大，best 是按「最多台」算的，所以尺寸仍适用；
    // 但 lanes 比 best.slots 少时（用户固定台数），item 已按该行列单独算过。
    const item = this._fitItem(best, cols, rows, width, height, ratio);
    const same = !force
      && cols === this.layout.cols
      && rows === this.layout.rows
      && item === this.layout.item
      && lanes === this.reels.length;
    this.layout = { cols, rows, item, slots: lanes };
    if (same) return false;

    this._rebuild(lanes);
    return true;
  }

  /**
   * @private 给定行列算单台尺寸；窗口小就让 item 小，不减少台数。
   * 名字放得进格宽是硬约束（否则会被 .clip 裁掉），高度不够时宁可让
   * 高亮带比 item 矮——reel.js 的 _restY 全部实测，不会因此错位。
   */
  _fitItem(best, cols, rows, width, height, ratio) {
    // 行列与 best 一致时直接用算好的值，省一次测量
    if (best.cols === cols && best.rows === rows) return best.item;
    const cellW = (width - LANE_GAP * (cols - 1)) / cols;
    const cellH = (height - LANE_GAP * (rows - 1)) / rows;
    if (cellW <= 0 || cellH <= 0) return Math.max(ITEM_FLOOR, best.item);
    return Math.max(
      1,
      Math.floor(Math.min(cellH / ITEM_RATIO, cellW / (ratio * TEXT_SIZE * TEXT_PAD))),
    );
  }

  /** 按布局重建台位；旧实例一律 dispose，避免残留 rAF / 探针。 */
  _rebuild(lanes) {
    for (const reel of this.reels) reel.dispose();
    this.reels = [];
    this.container.replaceChildren();
    const { cols, rows, item } = this.layout;
    this.container.style.setProperty('--cols', String(cols));
    this.container.style.setProperty('--rows', String(rows));
    this.container.style.setProperty('--item', `${item}px`);
    this.container.style.setProperty(
      '--reel-height',
      `${Math.round(item * ITEM_RATIO)}px`,
    );

    // 行数已按实际台位收紧，这里直接用布局里的 rows（2 台时不会被摊到 2 行）
    this.container.style.setProperty('--rows', String(rows));

    for (let index = 0; index < lanes; index += 1) {
      const fragment = /** @type {DocumentFragment} */ (this.template.content.cloneNode(true));
      const lane = /** @type {HTMLElement | null} */ (fragment.querySelector('.reel'));
      if (!lane) break;
      const clip = /** @type {HTMLElement} */ (lane.querySelector('.clip'));
      const strip = /** @type {HTMLElement} */ (lane.querySelector('.strip'));
      this.container.appendChild(fragment);
      // 每台包一层闭包，把台位索引带进 onFinish：撒花要落在中奖的那一台，
      // 共享同一个回调就只能知道「有台停了」，不知道是哪台。
      const hooks = this.hooks;
      this.reels.push(new Reel(clip, strip, {
        onTick: hooks.onTick,
        onFinish: hooks.onFinish ? () => hooks.onFinish?.(index) : null,
      }));
    }
    this.spinning = false;
    this.starting = false;
  }

  /**
   * @private resize 去抖；旋转中、或开奖请求还没回来时都延后。
   *
   * `starting` 也要等：`main.js` 在 draw() 之前就按旧布局取好了台数，
   * 此时重建会让返回的结果多出几台，那些中奖者只在库里有记录、界面看不到。
   */
  _scheduleLayout() {
    window.clearTimeout(this._resizeTimer);
    this._resizeTimer = window.setTimeout(() => {
      if (this.spinning || this.starting) {
        this.layoutDirty = true;
        return;
      }
      if (this.relayout() && this._onRebuilt) this._onRebuilt();
    }, 150);
  }

  /** @param {() => void} callback 重建后回调（main.js 用来重画待机条带） */
  onRebuilt(callback) {
    this._onRebuilt = callback;
  }

  /**
   * 空闲时每台显示不同假名；没有名单就清空。
   * 各台内容错开取，避免多台并排时看起来像卡住了同一帧。
   */
  paintIdle(pool) {
    if (!pool.length) {
      for (const reel of this.reels) reel.clear();
      return;
    }
    this.reels.forEach((reel, index) => {
      const name = pool[index % pool.length];
      const shifted = pool.slice(index % pool.length).concat(pool.slice(0, index % pool.length));
      this._markEmpty(index, false);
      reel.kick(shifted, { id: 0, name, weight: 1 });
    });
  }

  /**
   * 重建台位后把上一批结果摆回原位：窗口缩放不该凭空抹掉刚抽出的名字。
   * @param {string[]} winners 各台赢家，空串或越界表示空位
   * @param {string[]} pool 假名池
   */
  paintResults(winners, pool) {
    this.reels.forEach((reel, index) => {
      const name = winners[index];
      this._markEmpty(index, !name);
      if (!name) {
        reel.clear();
        return;
      }
      const shifted = pool.length
        ? pool.slice(index % pool.length).concat(pool.slice(0, index % pool.length))
        : [name];
      reel.kick(shifted, { id: 0, name, weight: 1 });
    });
  }

  /**
   * 自动模式：所有台同帧起转，随机顺序依次停下。
   * 第 i 台停下的时长 = base + 前面各台间隔（240~480ms）之和。
   * @param {Slot[]} slots
   * @param {{ base?: number }} [options]
   * @returns {Promise<void>}
   */
  async spinAll(slots, { base = 2000 } = {}) {
    this._fill(slots);
    const order = this.reels
      .map((_, index) => index)
      .filter((index) => index < slots.length);
    for (let i = order.length - 1; i > 0; i -= 1) {
      const j = Math.floor(Math.random() * (i + 1));
      [order[i], order[j]] = [order[j], order[i]];
    }
    const durations = new Array(this.reels.length).fill(base);
    let offset = 0;
    for (const index of order) {
      durations[index] = base + offset;
      offset += 240 + Math.floor(Math.random() * 241);
    }

    this.spinning = true;
    const running = [];
    this.reels.forEach((reel, index) => {
      const slot = slots[index];
      if (!slot) return;
      running.push(reel.spin(slot.decoys, slot, durations[index]));
    });
    await Promise.all(running);
    this.spinning = false;
    this._batchDone();
    this._afterIdle();
  }

  /**
   * 手动停模式：所有非空台同时持续旋转。
   * @param {Slot[]} slots
   * @returns {number} 实际转起来的台数（reduced-motion 下会直接落格）
   */
  startAll(slots) {
    this._fill(slots);
    let started = 0;
    this.reels.forEach((reel, index) => {
      const slot = slots[index];
      if (!slot) return;
      if (reel.startInfinite(slot.decoys, slot)) started += 1;
    });
    this.spinning = started > 0;
    return started;
  }

  /**
   * 手动停模式：按从左到右的顺序停下一台仍在转的台。
   * @returns {number} 还剩几台没停（0 = 全部停下）
   */
  stopNext() {
    const next = this.reels.find((reel) => reel.isSpinning());
    if (!next) {
      this.spinning = false;
      return 0;
    }
    next.stopInfinite();
    const left = this.spinningCount();
    this.spinning = left > 0;
    if (!this.spinning) {
      this._batchDone();
      this._afterIdle();
    }
    return left;
  }

  /** 兜底：一次停完所有台（页面隐藏或异常收尾）。 */
  stopAll() {
    for (const reel of this.reels) reel.stopInfinite();
    this.spinning = false;
    this._batchDone();
    this._afterIdle();
  }

  /** @returns {number} 当前仍在转的台数 */
  spinningCount() {
    return this.reels.filter((reel) => reel.isSpinning()).length;
  }

  /** @returns {string[]} 当前各台点亮的赢家（空台位为空串） */
  winners() {
    return this.reels.map((reel) => {
      const cell = reel.winnerEl;
      return cell ? cell.textContent || '' : '';
    });
  }

  /** 当前台数上限；relayout 会更新，未布局时按名单人数估算。 */
  syncCapacity() {
    this.capacity = Math.min(MAX_SLOTS, Math.max(1, this.names.length || MAX_SLOTS));
    return this.capacity;
  }

  /** @private 把本批结果按顺序填进台位；多余台位清空并变暗。 */
  _fill(slots) {
    this.reels.forEach((reel, index) => {
      const filled = Boolean(slots[index]);
      this._markEmpty(index, !filled);
      if (!filled) reel.clear();
    });
  }

  /** @private 空位压暗；非空位要显式取消，否则重建后旧标记会留下来。 */
  _markEmpty(index, empty) {
    const reel = this.reels[index];
    if (!reel) return;
    const lane = /** @type {HTMLElement | null} */ (reel.clip.closest('.reel'));
    if (lane) lane.classList.toggle('is-empty', empty);
  }

  /**
   * @private 布局脏了就在空闲时补一次重排。
   * force：旋转中 resize 也可能只是台数变了，尺寸没变也要重建。
   */
  _afterIdle() {
    if (!this.layoutDirty) return;
    this.layoutDirty = false;
    if (this.relayout(true) && this._onRebuilt) this._onRebuilt();
  }

  /**
   * @private 本批全部停稳后回调一次（掌声/欢呼只该整批响一次，
   * 9 台各响一遍会叠成噪音）。
   */
  _batchDone() {
    try {
      this.hooks.onBatchDone?.();
    } catch {
      /* 庆祝音效失败不能影响抽签收尾 */
    }
  }

  /**
   * 拿某台 .clip 的屏幕矩形，撒花按它定位。
   * @param {number} index
   * @returns {DOMRect | null}
   */
  laneRect(index) {
    const reel = this.reels[index];
    if (!reel) return null;
    return reel.clip.getBoundingClientRect();
  }

  /**
   * 拿某台 .reel 元素，用来读该台的强调色。
   * @param {number} index
   * @returns {HTMLElement | null}
   */
  laneElement(index) {
    const reel = this.reels[index];
    if (!reel) return null;
    return /** @type {HTMLElement | null} */ (reel.clip.closest('.reel'));
  }
}
