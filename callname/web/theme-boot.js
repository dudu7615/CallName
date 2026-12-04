/**
 * 主题预热：必须在首帧之前执行，否则会先画出深色再翻成亮色（黑闪/白闪）。
 *
 * 用普通 <script>（不是 type="module"）同步加载：module 默认 defer，会等到
 * DOM 解析完才跑，那时第一帧已经画出来了。pywebview 打开窗口时把主题拼在
 * URL fragment 上（index.html#theme=light）；fragment 不参与 pywebview 的
 * 静态文件路由，可以安全地当参数用。
 */
(function applyThemeFromHash() {
  var match = /(?:^|[#&])theme=(dark|light)(?:&|$)/.exec(window.location.hash || '');
  var theme = match ? match[1] : null;
  if (theme) document.documentElement.dataset.theme = theme;
})();
