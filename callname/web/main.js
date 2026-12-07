/**
 * 主窗口逻辑：按钮、HUD、⚙、状态轮询，以及 --auto 自测入口。
 *
 * 与 Python 的契约见 callname/schemas.py：
 *   status() -> ApiResponse<StatusResult>
 *   draw(count) -> ApiResponse<DrawBatchResult>
 *   reset()  -> ApiResponse<StatusResult>
 *   open_manage() -> ApiResponse<LaunchResult>
 *   get_settings() -> ApiResponse<SettingsResult>
 *   set_draw_mode(mode) -> ApiResponse<SettingsResult>
 *   set_sound_enabled(enabled) -> ApiResponse<SettingsResult>
 *   set_draw_slots(slots) -> ApiResponse<SettingsResult>
 */

import { ReelBoard } from './reels.js';
import { Sfx } from './sfx.js';
import { Confetti, laneColors } from './confetti.js';

// 单台自动旋转时长。原来 3000ms 配合 10 格位移，最后一格要停 1.1 秒；
// 改成 2000ms + 20 格后末段明显更干脆（详细测算见 reel.js 的 SPIN_TRAVEL）。
const SPIN_MS = 2000;
const POLL_MS = 1500;
const IDLE_DECOY_POOL = ['点名', '准备开始', '点击开始'];

/**
 * @typedef {{ status: any, busy: boolean, rosterVersion: number, idle: boolean,
 *             manual: boolean, spinning: boolean, starting: boolean,
 *             pendingStops: number, drawSlots: number }} State
 */

/** @type {State} */
const state = {
  status: null,
  busy: false,
  rosterVersion: -1,
  idle: true,
  manual: false,
  spinning: false,
  starting: false,
  pendingStops: 0,
  /** 台数上限：0 = 按窗口自动，1~9 = 固定；存 meta，重启保持 */
  drawSlots: 0,
  /** @type {string[]} 最近一批结果，布局重建后按原位摆回 */
  lastWinners: [],
  /** @type {'dark' | 'light'} 已保存的主题；首帧由 URL fragment 决定 */
  theme: 'dark',
};

const sfx = new Sfx();
const confetti = new Confetti(document.body);

/** --auto 自测用：回调次数与真正发声次数分开计数。
 *  两者之差就是 Sfx 的节流效果，无手势时前者有值、后者为 0。 */
let tickTotal = 0;
let finishTotal = 0;
let tickPlayed = 0;
let finishPlayed = 0;
let confettiBursts = 0;
/** 自动模式：整批停完后播一次欢呼 */
let celebrates = 0;
let celebratesPlayed = 0;
/** 手动停模式：每停一台播一次 */
let manualCheers = 0;
let manualCheersPlayed = 0;

/** 撒花：给某一台放纸屑。手动/自动都走这里，保证每台中奖都看得到。 */
function burstConfetti(index) {
  const rect = board.laneRect(index);
  const lane = board.laneElement(index);
  if (!rect || !lane) return;
  confetti.burst(rect, laneColors(lane));
  confettiBursts += 1;
}

const board = new ReelBoard(
  /** @type {HTMLElement} */ (document.getElementById('reels')),
  /** @type {HTMLTemplateElement} */ (document.getElementById('reel-template')),
  {
    onTick: () => { tickTotal += 1; if (sfx.tick()) tickPlayed += 1; },
    // 每台停稳：撒花只落在这一台上
    onFinish: (index) => {
      finishTotal += 1;
      if (sfx.finish()) finishPlayed += 1;
      burstConfetti(index);
    },
    // 手动停模式：每停一台播一次欢呼
    onCheer: () => {
      manualCheers += 1;
      if (sfx.cheer()) manualCheersPlayed += 1;
    },
  },
);
// 布局重建后：有上一批结果就按原位摆回，否则画待机；
// 同时刷新按钮——重建可能发生在旋转结束后的补重排，台数变了要更新读数
board.onRebuilt(() => {
  paintResults();
  syncButton();
});

const startBtn = /** @type {HTMLButtonElement} */ (document.getElementById('start'));
const startLabel = /** @type {HTMLElement} */ (document.getElementById('start-label'));
const modeBtn = /** @type {HTMLButtonElement} */ (document.getElementById('mode'));
const themeBtn = /** @type {HTMLButtonElement} */ (document.getElementById('theme'));
const themeDarkIcon = /** @type {SVGElement} */ (document.getElementById('theme-dark'));
const themeLightIcon = /** @type {SVGElement} */ (document.getElementById('theme-light'));
const soundBtn = /** @type {HTMLButtonElement} */ (document.getElementById('sound'));
const soundOnIcon = /** @type {SVGElement} */ (document.getElementById('sound-on'));
const soundOffIcon = /** @type {SVGElement} */ (document.getElementById('sound-off'));
const resetBtn = /** @type {HTMLButtonElement} */ (document.getElementById('reset'));
const manageBtn = /** @type {HTMLButtonElement} */ (document.getElementById('manage'));
const slotsMinus = /** @type {HTMLButtonElement} */ (document.getElementById('slots-minus'));
const slotsPlus = /** @type {HTMLButtonElement} */ (document.getElementById('slots-plus'));
const slotsValue = /** @type {HTMLElement} */ (document.getElementById('slots-value'));
const hudCycle = /** @type {HTMLElement} */ (document.getElementById('hud-cycle'));
const hudRemaining = /** @type {HTMLElement} */ (document.getElementById('hud-remaining'));
const hudDrawn = /** @type {HTMLElement} */ (document.getElementById('hud-drawn'));
const hudFill = /** @type {HTMLElement} */ (document.getElementById('hud-fill'));
const hudTrack = /** @type {HTMLElement} */ (document.getElementById('hud-track'));
const toast = /** @type {HTMLElement} */ (document.getElementById('toast'));

let toastTimer = 0;
/** 手动停模式下「抽完自动进下一轮」的提示延后到停稳再弹，避免干扰转动。 */
/** @type {number | null} */
let pendingAutoReset = null;

/** @param {string} message @param {number} [ms] @param {boolean} [isError] */
function showToast(message, ms = 2600, isError = false) {
  toast.textContent = message;
  toast.classList.toggle('is-error', isError);
  toast.classList.add('show');
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toast.classList.remove('show'), ms);
}

/** 后端统一信封。 */
class ApiFailure extends Error {
  /** @param {{code: string, message: string}} error */
  constructor(error) {
    super(error.message);
    this.code = error.code;
  }
}

/** @param {Promise<any>} promise */
async function unwrap(promise) {
  const response = await promise;
  if (!response || response.ok !== true) {
    throw new ApiFailure((response && response.error) || { code: 'UNKNOWN', message: '未知错误' });
  }
  return response.data;
}

/**
 * 主按钮的文案与禁用状态都从这里出：手动停模式下它同时是「开始」和「停」。
 * 旋转期间不能禁用「停」，否则第二个点击落空。
 */
function syncButton() {
  // 手动停模式下只要名单非空就保持可点：旋转中必须先能点「停」，
  // 名单被管理窗口清空时也要能停住转盘。
  const empty = state.status ? state.status.active === 0 : false;
  const stopLabel = state.manual && (state.spinning || state.starting);
  let label = state.manual ? '开始' : '开始点名';
  if (stopLabel) {
    // 多台时点一次只停一台，按钮上直接显示还剩几台
    label = state.spinning && state.pendingStops > 0
      ? `停 (剩 ${state.pendingStops})`
      : '停';
  }
  startLabel.textContent = label;
  startBtn.classList.toggle('is-stop', stopLabel);
  // starting 期间按钮短暂禁用：draw() 还没回来，此时点「停」没有可停的动画
  startBtn.disabled = state.busy || state.starting
    || (empty && !(state.manual && state.spinning));
  resetBtn.disabled = state.busy || state.spinning || state.starting || empty;
  modeBtn.disabled = state.busy || state.spinning || state.starting;
  syncSoundButton();
  syncSlotStepper();
}

/**
 * 台数步进器读数与边界。
 * 自动模式抽签期间 busy=true 会整体置灰；手动停模式旋转中仍可点，
 * 改动只记脏（board.layoutDirty），停稳后由 applyPendingLayout 生效。
 */
function syncSlotStepper() {
  const max = maxSlotCount();
  const fixed = state.drawSlots;
  slotsValue.textContent = fixed === 0 ? '自动' : String(fixed);
  slotsValue.classList.toggle('is-auto', fixed === 0);
  // 自动 = 已经排满上限：「−」落到当前台数再少一台，「+」无意义。
  // 固定到上限后「+」回到自动，这样不用改窗口也能切回自动。
  slotsMinus.disabled = state.busy
    || (fixed === 0 ? board.layout.slots <= 1 : fixed <= 1);
  slotsPlus.disabled = state.busy || fixed === 0;
  slotsValue.title = fixed === 0
    ? `自动：按窗口排最多 ${max} 台`
    : fixed >= max
      ? `固定 ${fixed} 台；再点 + 可回到自动`
      : `固定 ${fixed} 台`;
}

/** 台数上限：9 台与启用人数取小（窗口大小不再影响台数）。 */
function maxSlotCount() {
  return Math.max(1, Math.min(9, board.capacity));
}

/** 音效按钮的图标与按下态；静音时换成带斜杠的喇叭。 */
function syncSoundButton() {
  const on = sfx.enabled;
  soundBtn.setAttribute('aria-pressed', String(on));
  soundBtn.title = on ? '音效：开（点击静音）' : '音效：关（点击开启）';
  soundBtn.classList.toggle('is-off', !on);
  soundOnIcon.style.display = on ? '' : 'none';
  soundOffIcon.style.display = on ? 'none' : '';
}

/**
 * 切换主题。页面首帧用的是 URL fragment 里的主题（见 theme-boot.js），
 * 这里负责点击后的实际切换；图标显示「点一下会切到哪」而不是当前状态。
 * @param {'dark' | 'light'} theme
 */
function applyTheme(theme) {
  const light = theme === 'light';
  document.documentElement.dataset.theme = light ? 'light' : 'dark';
  themeBtn.setAttribute('aria-pressed', String(light));
  themeBtn.title = light ? '主题：亮色（点击切换深色）' : '主题：深色（点击切换亮色）';
  // 显示的是「切换目标」：当前亮色时给月亮（点它回深色）
  themeDarkIcon.style.display = light ? '' : 'none';
  themeLightIcon.style.display = light ? 'none' : '';
}

/** 切换模式开关的视觉与状态；调用方负责持久化。 */
function applyMode(manual) {
  state.manual = manual;
  // 标签固定写设置名，开/关只看 aria-pressed 的点亮位置
  modeBtn.setAttribute('aria-pressed', String(manual));
  syncButton();
}

/**
 * @param {import('./main.js').StatusResult} status
 */
function renderStatus(status) {
  state.status = status;
  hudCycle.textContent = String(status.cycle);
  hudRemaining.textContent = String(status.remaining);
  hudDrawn.textContent = `${status.drawn} / ${status.active}`;
  const ratio = status.active > 0 ? status.drawn / status.active : 0;
  hudFill.style.width = `${Math.round(ratio * 100)}%`;
  hudTrack.setAttribute('aria-valuemax', String(status.active));
  hudTrack.setAttribute('aria-valuenow', String(status.drawn));
  // 台数跟着启用人数走：名单 2 人就摆 2 台，空台位不再占地方
  board.setNames(status.names);
  board.syncCapacity();
  syncButton();
  if (status.active === 0) {
    showToast('名单为空，点击右侧齿轮添加名字', 4000);
  }
}

/** 静止时展示的假名池。 */
function idlePool() {
  const names = state.status && state.status.names.length ? state.status.names : IDLE_DECOY_POOL;
  return names;
}

function paintIdle() {
  state.lastWinners = [];
  board.paintIdle(idlePool());
  state.idle = true;
}

/** 重建台位后把上一批结果按原位摆回去（窗口缩放时不要凭空抹掉结果）。 */
function paintResults() {
  const names = state.lastWinners;
  if (!names.length) {
    paintIdle();
    return;
  }
  board.paintResults(names, idlePool());
  state.idle = false;
}

async function refreshStatus({ force = false, keepResult = false } = {}) {
  if (state.busy) return;
  const status = await unwrap(window.pywebview.api.status());
  const first = state.rosterVersion === -1;
  const changed = status.roster_version !== state.rosterVersion;
  renderStatus(status);
  if (changed || force) state.rosterVersion = status.roster_version;

  // 旋转中绝不能重排/重画：重建会打断 rAF，paintIdle 会抹掉正在转的内容。
  if (state.spinning || state.starting) {
    if (changed) board.layoutDirty = true;
    return;
  }
  const rebuilt = board.relayout(changed && !first);
  if (rebuilt) {
    if (!keepResult) paintIdle();
  } else if (!keepResult && (first || changed)) {
    paintIdle();
  }
}

/** 自动停模式：点一次 → 一次抽满布局台数（不跨轮），所有台同时起转、依次停。 */
async function doDraw() {
  if (state.busy) return;
  state.busy = true;
  syncButton();
  let settled = false;
  board.starting = true;   // await 期间禁止 resize 重建台位
  try {
    const count = board.layout.slots;
    const result = await unwrap(window.pywebview.api.draw(count));
    state.idle = false;
    state.lastWinners = result.slots.map((slot) => slot.name);
    await board.spinAll(result.slots, { base: SPIN_MS });
    settled = true;
    // 自动模式：整批停完播一次欢呼（手动模式由每台的 onCheer 负责）
    celebrates += 1;
    if (sfx.cheer()) celebratesPlayed += 1;
    if (result.auto_reset) {
      showToast(`本轮已抽完，已自动进入第 ${result.cycle} 轮`);
    }
    state.busy = false;
    board.starting = false;
    syncButton();
    await refreshStatus({ keepResult: true });
  } catch (error) {
    state.busy = false;
    board.starting = false;
    syncButton();
    if (error instanceof ApiFailure && error.code === 'EMPTY_ROSTER') {
      showToast(error.message, 4000, true);
    } else if (settled) {
      // 抽签本身成功了，只是收尾的状态刷新失败：别把已经点亮的名字抹掉
      showToast(`状态刷新失败：${error instanceof Error ? error.message : String(error)}`, 4000, true);
    } else {
      showToast(`出错了：${error instanceof Error ? error.message : String(error)}`, 4000, true);
    }
    await refreshStatus({ force: true, keepResult: true }).catch(() => {});
  }
}

/** 手动停模式第一步：抽签（先落库）并让所有台持续旋转。 */
async function startManual() {
  if (state.starting || state.spinning) return;
  state.starting = true;   // 同步置位，防双击；busy 保持 false，轮询继续
  board.starting = true;   // await 期间禁止 resize 重建台位
  pendingAutoReset = null;
  syncButton();
  try {
    const count = board.layout.slots;
    const result = await unwrap(window.pywebview.api.draw(count));
    state.idle = false;
    state.lastWinners = result.slots.map((slot) => slot.name);
    if (result.auto_reset) pendingAutoReset = result.cycle;
    board.starting = false;
    const started = board.startAll(result.slots);
    if (started === 0) {
      // prefers-reduced-motion / 没有可转的台：直接收尾
      state.starting = false;
      state.pendingStops = 0;
      state.idle = result.slots.length === 0;
      showPendingAutoReset();
      syncButton();
      await refreshStatus({ force: true, keepResult: true });
      return;
    }
    state.starting = false;
    state.spinning = true;
    state.pendingStops = started;
    syncButton();
    await refreshStatus({ force: true, keepResult: true }).catch(() => {});   // 立刻刷新 HUD
  } catch (error) {
    state.starting = false;
    board.starting = false;
    state.spinning = false;
    state.pendingStops = 0;
    pendingAutoReset = null;
    syncButton();
    if (error instanceof ApiFailure && error.code === 'EMPTY_ROSTER') {
      showToast(error.message, 4000, true);
    } else {
      showToast(`出错了：${error instanceof Error ? error.message : String(error)}`, 4000, true);
    }
    await refreshStatus({ force: true }).catch(() => {});
  }
}

/** 手动停模式第二步：点一次停下一台（从左到右），全部停完才算结束。 */
async function stopManual() {
  if (!state.spinning || state.starting) return;
  // 同步落位：stopInfinite 内部取消 rAF 并一次性摆好，不 await 任何动画
  const left = board.stopNext();
  state.pendingStops = left;
  state.spinning = left > 0;
  if (!state.spinning) showPendingAutoReset();
  syncButton();
  await refreshStatus({ force: true, keepResult: true }).catch(() => {});
}

/** 手动停模式下「本轮已抽完」的提示延后到停稳再弹，免得干扰转动。 */
function showPendingAutoReset() {
  if (pendingAutoReset === null) return;
  showToast(`本轮已抽完，已自动进入第 ${pendingAutoReset} 轮`);
  pendingAutoReset = null;
}

/** 主按钮（以及空格/回车）的唯一入口，按模式分流。 */
async function doPrimary() {
  // AudioContext 必须在用户手势的同步调用栈里解锁；等 await draw() 回来就晚了
  void sfx.unlock();
  const action = nextAction();
  if (action === 'start') await startManual();
  else if (action === 'stop') await stopManual();
  else if (action === 'draw') await doDraw();
}

/** @returns {'draw' | 'start' | 'stop' | null} */
function nextAction() {
  if (state.busy || state.starting) return null;
  if (!state.manual) return 'draw';
  return state.spinning ? 'stop' : 'start';
}

async function doReset() {
  if (state.busy || state.spinning || state.starting) return;
  state.busy = true;
  syncButton();
  try {
    const status = await unwrap(window.pywebview.api.reset());
    state.busy = false;
    state.idle = true;
    state.pendingStops = 0;
    renderStatus(status);
    state.rosterVersion = status.roster_version;
    paintIdle();
    showToast('已重新开始一轮（累计次数保持不变）');
  } catch (error) {
    state.busy = false;
    syncButton();
    showToast(`出错了：${error instanceof Error ? error.message : String(error)}`, 4000, true);
    await refreshStatus({ force: true }).catch(() => {});
  }
}

async function doToggleMode() {
  if (state.busy || state.spinning || state.starting) return;
  const next = !state.manual;
  applyMode(next);   // 乐观切换
  try {
    await unwrap(window.pywebview.api.set_draw_mode(next ? 'manual' : 'auto'));
  } catch (error) {
    applyMode(!next);
    showToast(`无法保存模式设置：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
}

async function doToggleSound() {
  const next = !sfx.enabled;
  sfx.setEnabled(next);   // 乐观切换
  syncSoundButton();
  try {
    await unwrap(window.pywebview.api.set_sound_enabled(next));
  } catch (error) {
    sfx.setEnabled(!next);
    syncSoundButton();
    showToast(`无法保存音效设置：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
}

async function doToggleTheme() {
  const next = state.theme === 'light' ? 'dark' : 'light';
  const previous = state.theme;
  state.theme = next;
  applyTheme(next);   // 乐观切换
  try {
    await unwrap(window.pywebview.api.set_theme(next));
  } catch (error) {
    state.theme = previous;
    applyTheme(previous);
    showToast(`无法保存主题设置：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
}

/** 串行保存队列：上一次保存（无论成败）结束后才发下一次。 */
let slotSaveChain = Promise.resolve();

/**
 * 台数步进：本地状态与 board 先同步（读数和布局立即响应），
 * 保存失败才回滚。自动模式抽签期间 busy 已禁用按钮，走到这里的只有手动停。
 */
function setDrawSlots(next) {
  const wanted = Math.max(0, Math.min(next, 9));
  const previous = state.drawSlots;
  if (wanted === previous) return;
  state.drawSlots = wanted;
  board.setUserSlots(wanted);
  if (state.spinning || state.starting) {
    board.layoutDirty = true;   // 旋转中不重建：停稳后补
  } else {
    applyPendingLayout();
  }
  // 重排之后再刷新读数：禁用态依赖重排后的 board.layout
  syncSlotStepper();
  // 连续点击会并发发请求，后发的可能先落库；串行化保证库里的值是最后一次选择。
  slotSaveChain = slotSaveChain
    .then(() => saveDrawSlots(wanted, previous))
    .catch(() => {});
}

/**
 * 保存一次台数。失败时只有「这个值仍是当前选择」才回滚——用户已经又点了
 * 几下的话，回滚会把更新的选择一起抹掉，反而和界面不一致。
 */
async function saveDrawSlots(wanted, previous) {
  try {
    await unwrap(window.pywebview.api.set_draw_slots(wanted));
  } catch (error) {
    if (state.drawSlots === wanted) {
      state.drawSlots = previous;
      board.setUserSlots(previous);
      if (state.spinning || state.starting) {
        board.layoutDirty = true;   // 正在转：别为了回滚停掉动画
      } else {
        applyPendingLayout();
      }
      syncSlotStepper();
    }
    showToast(`无法保存台数设置：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
}

/** 按当前台数设置重排，并把上一批结果摆回原位。 */
function applyPendingLayout() {
  if (!board.relayout(true)) return;
  paintResults();
}

/** 步进器读数对应的下一个值；自动 = 上限（9 或名单人数）。 */
function nextSlotValue(delta) {
  if (state.drawSlots === 0) {
    // 自动已是排满，「−」落到当前实际台数再少一台
    return delta > 0 ? 0 : Math.max(1, board.layout.slots - 1);
  }
  // 固定到上限后再「+」= 放开上限，回到自动
  if (delta > 0 && state.drawSlots >= maxSlotCount()) return 0;
  return state.drawSlots + delta;
}

async function doOpenManage() {
  try {
    await unwrap(window.pywebview.api.open_manage());
  } catch (error) {
    showToast(`无法打开名单管理：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
}

function bindEvents() {
  startBtn.addEventListener('click', () => { void doPrimary(); });
  modeBtn.addEventListener('click', () => { void doToggleMode(); });
  soundBtn.addEventListener('click', () => { void doToggleSound(); });
  themeBtn.addEventListener('click', () => { void doToggleTheme(); });
  resetBtn.addEventListener('click', () => { void doReset(); });
  manageBtn.addEventListener('click', () => { void doOpenManage(); });
  slotsMinus.addEventListener('click', () => { void setDrawSlots(nextSlotValue(-1)); });
  slotsPlus.addEventListener('click', () => { void setDrawSlots(nextSlotValue(1)); });
  document.addEventListener('keydown', (event) => {
    if (event.repeat) return;
    if (event.code === 'Space' || event.code === 'Enter') {
      event.preventDefault();
      void doPrimary();
    }
  });
  window.setInterval(() => {
    void refreshStatus().catch(() => {});
  }, POLL_MS);
}

async function boot() {
  bindEvents();
  try {
    await refreshStatus({ force: true });
  } catch (error) {
    showToast(`初始化失败：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
  try {
    const settings = await unwrap(window.pywebview.api.get_settings());
    applyMode(settings.draw_mode === 'manual');
    sfx.setEnabled(settings.sound_enabled !== false);
    syncSoundButton();
    // 首帧主题来自 URL fragment；这里以库里的值为准（例如用户手工改库后重启）
    state.theme = settings.theme === 'light' ? 'light' : 'dark';
    applyTheme(state.theme);
    // 台数要在首次布局之前生效，否则会先按自动排一遍再闪一下
    state.drawSlots = Number.isInteger(settings.draw_slots) ? settings.draw_slots : 0;
    board.setUserSlots(state.drawSlots);
    syncSlotStepper();
  } catch (error) {
    applyMode(false);
    showToast(`读取设置失败：${error instanceof Error ? error.message : String(error)}`, 4000, true);
  }
  // 字体加载完成后字宽实测才准，再排一次版
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => {
      if (state.spinning || state.starting) {
        board.layoutDirty = true;
        return;
      }
      if (board.relayout()) paintResults();
    }).catch(() => {});
  }
  board.attach();
}

// --auto 自测钩子（main.py --auto N 通过 evaluate_js 调用）
window.clickStart = () => { void doPrimary(); };
window.clickStop = () => {
  if (state.manual && state.spinning) void stopManual();
};
// 字段与 Python 侧 schemas.AutoState 一一对应；--auto 用 model_validate 校验，
// 少字段或多写错字会直接报错，所以增删字段时两边一起改。
window.__state = () => ({
  busy: state.busy,
  idle: state.idle,
  manual: state.manual,
  starting: state.starting,
  spinning: state.spinning,
  sound: sfx.enabled,
  theme: state.theme,
  sound_ready: sfx.ready,
  sound_error: sfx.failed,
  ticks: tickTotal,
  finishes: finishTotal,
  ticks_played: tickPlayed,
  finishes_played: finishPlayed,
  confetti_bursts: confettiBursts,
  celebrates: celebrates,
  celebrates_played: celebratesPlayed,
  manual_cheers: manualCheers,
  manual_cheers_played: manualCheersPlayed,
  cycle: state.status ? state.status.cycle : null,
  remaining: state.status ? state.status.remaining : null,
  active: state.status ? state.status.active : null,
  // 多台布局与本次结果，--auto 验收用
  slots: board.layout.slots,
  draw_slots: state.drawSlots,
  capacity: board.capacity,
  spinning_count: board.spinningCount(),
  pending_stops: state.pendingStops,
  layout: {
    cols: board.layout.cols,
    rows: board.layout.rows,
    item: board.layout.item,
  },
  winners: board.winners(),
  lanes: board.reels.length,
  layout_dirty: board.layoutDirty,
});

window.addEventListener('pywebviewready', () => { void boot(); });
// 页面关闭时停掉 confetti 的 rAF 与 resize 监听
window.addEventListener('beforeunload', () => confetti.dispose());
