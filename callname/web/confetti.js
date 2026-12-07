/**
 * 中奖撒花：给某台滚轮（.clip 所在矩形）放一小簇彩色纸屑。
 *
 * 用 canvas 粒子而不是往 DOM 里塞 emoji/元素：
 * 1) 项目字体只有 Maple Mono 一个字重，系统 emoji 字形不可控；
 * 2) 9 台同时中奖时，几十个 DOM 节点 + transform 动画会让 WebEngine 掉帧。
 *
 * 粒子坐标就是屏幕坐标，与台位 DOM 不绑定：台位重建（resize、改台数）
 * 时不会留下悬空引用，正在飞的纸屑也能自然落完。
 */

/** 一粒纸屑的寿命；短一点才像「一炸」，拖太长会糊住整个看板。 */
const LIFE_MS = 1150;
/** 每次爆发的粒子数。9 台最多约 630 个，canvas 能轻松扛住。 */
const COUNT = 70;
/** 重力（px/ms²）。纸屑要飘，不能像石头一样直落。 */
const GRAVITY = 0.0011;
/** 起跳速度范围（px/ms）。 */
const SPEED_MIN = 0.12;
const SPEED_MAX = 0.42;

/** @typedef {{ x: number, y: number, vx: number, vy: number, size: number, rot: number, spin: number, color: string, born: number }} Particle */

export class Confetti {
  /** @param {HTMLElement} host 挂在 body 上，覆盖整个窗口 */
  constructor(host) {
    this.host = host;
    this.canvas = document.createElement('canvas');
    this.canvas.className = 'confetti-layer';
    // 不吃鼠标事件：撒花期间按钮仍然可点
    this.canvas.setAttribute('aria-hidden', 'true');
    this.ctx = this.canvas.getContext('2d');
    /** @type {Particle[]} */
    this.particles = [];
    /** @type {number} */
    this.raf = 0;
    this.reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    this._onResize = () => this._resize();
    window.addEventListener('resize', this._onResize);
    // 必须真的挂进 DOM：只建 canvas、不 appendChild 时它不在渲染树里，
    // 粒子画得再多也一个像素都看不到。
    host.appendChild(this.canvas);
    this._resize();
  }

  /** 窗口尺寸变化时按 DPR 重设像素尺寸；粒子坐标是 CSS 像素，不用换算。 */
  _resize() {
    const dpr = window.devicePixelRatio || 1;
    this.canvas.width = Math.round(window.innerWidth * dpr);
    this.canvas.height = Math.round(window.innerHeight * dpr);
    this.canvas.style.width = `${window.innerWidth}px`;
    this.canvas.style.height = `${window.innerHeight}px`;
    if (this.ctx) this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  /**
   * 在某台滚轮上方炸开一簇纸屑。
   * @param {DOMRect} rect 该台 .clip 的屏幕矩形
   * @param {string[]} colors 该台的强调色（从 CSS 变量读，跟随主题）
   */
  burst(rect, colors) {
    if (this.reduced) return;
    const palette = colors.length ? colors : ['#ffc24b', '#ffffff'];
    const cx = rect.left + rect.width / 2;
    // 从中奖名字那一行（高亮带）向上炸，而不是从整台的顶部
    const cy = rect.top + rect.height / 2;
    const now = performance.now();
    for (let index = 0; index < COUNT; index += 1) {
      // 向上扇形：角度在 -160°..-20°（屏幕坐标 y 轴向下）
      const angle = (-160 + Math.random() * 140) * (Math.PI / 180);
      const speed = SPEED_MIN + Math.random() * (SPEED_MAX - SPEED_MIN);
      this.particles.push({
        x: cx + (Math.random() - 0.5) * rect.width * 0.55,
        y: cy + (Math.random() - 0.5) * rect.height * 0.2,
        vx: Math.cos(angle) * speed,
        vy: Math.sin(angle) * speed,
        size: 4 + Math.random() * 5,
        rot: Math.random() * Math.PI,
        spin: (Math.random() - 0.5) * 0.012,
        color: palette[index % palette.length],
        born: now,
      });
    }
    this._ensureLoop();
  }

  _ensureLoop() {
    if (this.raf) return;
    let last = 0;
    const step = (ts) => {
      const dt = last ? Math.min(ts - last, 48) : 16;
      last = ts;
      this._draw(dt, ts);
      if (this.particles.length) {
        this.raf = requestAnimationFrame(step);
      } else {
        this.raf = 0;
        this._clear();
      }
    };
    this.raf = requestAnimationFrame(step);
  }

  /** @param {number} dt @param {number} now */
  _draw(dt, now) {
    const ctx = this.ctx;
    if (!ctx) return;
    this._clear();
    const alive = [];
    for (const p of this.particles) {
      const age = now - p.born;
      if (age >= LIFE_MS) continue;
      // 半隐式欧拉：先加速度、再位移
      p.vy += GRAVITY * dt;
      p.vx *= 0.995;
      p.x += p.vx * dt;
      p.y += p.vy * dt;
      p.rot += p.spin * dt;
      alive.push(p);

      const t = 1 - age / LIFE_MS;
      ctx.save();
      ctx.globalAlpha = Math.min(1, t * 1.6);
      ctx.translate(p.x, p.y);
      ctx.rotate(p.rot);
      ctx.fillStyle = p.color;
      // 高宽不等 + 旋转，纸屑才有翻面的感觉
      ctx.fillRect(-p.size / 2, -p.size / 4, p.size, p.size / 2);
      ctx.restore();
    }
    this.particles = alive;
  }

  _clear() {
    if (!this.ctx) return;
    this.ctx.clearRect(0, 0, window.innerWidth, window.innerHeight);
  }

  /** 页面卸载前摘掉 canvas 与监听，避免 rAF 继续跑。 */
  dispose() {
    if (this.raf) cancelAnimationFrame(this.raf);
    this.raf = 0;
    this.particles = [];
    window.removeEventListener('resize', this._onResize);
    this.canvas.remove();
  }
}

/**
 * 从台位元素读强调色。CSS 变量在自定义属性里存的是 hsl(...) 文本，
 * 直接当 canvas 颜色用即可，切主题后自动跟着变。
 * @param {HTMLElement} lane
 * @returns {string[]}
 */
export function laneColors(lane) {
  const style = getComputedStyle(lane);
  const pick = (name, fallback) => style.getPropertyValue(name).trim() || fallback;
  return [
    pick('--lane-bright', '#ffd782'),
    pick('--lane', '#ffc24b'),
    '#ffffff',
    pick('--gold-bright', '#ffd782'),
  ];
}
