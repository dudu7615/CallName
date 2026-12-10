/**
 * 两个窗口共用的 pywebview 桥接工具。
 *
 * 后端的返回值一律是 `ApiResponse`（见 callname/schemas.py）：
 * `{ ok, data, error }`。`unwrap()` 把成功信封拆成 data，失败信封转成
 * `ApiFailure`，让调用方能用普通的 try/catch 处理。
 */

/** 后端错误信封转成的异常；`code` 用于分支，`message` 直接展示。 */
export class ApiFailure extends Error {
  /** @param {{ code: string, message: string }} error */
  constructor(error) {
    super(error.message);
    this.code = error.code;
  }
}

/**
 * 拆信封：成功返回 `data`，失败抛 `ApiFailure`。
 * @param {Promise<{ ok: boolean, data?: any, error?: { code: string, message: string } }>} promise
 */
export async function unwrap(promise) {
  const response = await promise;
  if (!response || response.ok !== true) {
    throw new ApiFailure(
      (response && response.error) || { code: 'UNKNOWN', message: '未知错误' },
    );
  }
  return response.data;
}

/**
 * 给 toast 拼文案用：Error 取 message，其他值转字符串。
 * 原来这一行三目运算在两个文件里写了二十多次。
 * @param {unknown} error
 * @returns {string}
 */
export function errText(error) {
  return error instanceof Error ? error.message : String(error);
}

/**
 * 生成一个 toast 控制器。两个窗口的提示条样式不同（主窗口在页面内、
 * 管理窗口固定在底部），但显隐时序完全一样，所以只抽行为、不抽样式。
 * @param {HTMLElement} element
 * @param {number} [defaultMs]
 * @returns {(message: string, ms?: number, isError?: boolean) => void}
 */
export function createToast(element, defaultMs = 2600) {
  let timer = 0;
  return (message, ms = defaultMs, isError = false) => {
    element.textContent = message;
    element.classList.toggle('is-error', isError);
    element.classList.add('show');
    window.clearTimeout(timer);
    timer = window.setTimeout(() => element.classList.remove('show'), ms);
  };
}
