// 插件和后台浏览器共用的有界验证流程。每次调用只推进一步，便于取消任务。
globalThis.jiwuCheckpointHandler = function () {
  let phase = 'loading', started, changed, retried = false, uncheckedAt;
  const steps = [];
  const result = (state, reason = '') => ({ state, reason, steps: [...steps] });
  const visible = node => node && node.getClientRects().length > 0 &&
    getComputedStyle(node).visibility !== 'hidden';
  const enabled = node => !node.disabled && node.getAttribute('aria-disabled') !== 'true';
  return function step(now = Date.now()) {
    if (location.protocol !== 'https:' || !['www.amazon.com', 'www.amazon.ca'].includes(location.hostname) ||
        !/^\/checkpoint\/continue\/?$/.test(location.pathname)) return result('not_target');
    if (phase === 'manual') return result('manual', 'attempt_stopped');
    started ??= now;
    const manual = reason => { phase = 'manual'; return result('manual', reason); };
    if (phase === 'submitted') return now - changed >= 20000
      ? manual('checkpoint_did_not_leave') : result('waiting');
    // 等脚本及表单加载完毕，避免在事件监听器尚未挂载时勾选。
    if (document.readyState !== 'complete') return now - started >= 15000
      ? manual('page_not_ready') : result('waiting');
    if (document.querySelector('#productTitle, input[type="password"], input[type="email"], input#captchacharacters'))
      return manual('unrecognized_controls');
    const boxes = document.querySelectorAll('input#continueCheck[type="checkbox"]');
    const labels = document.querySelectorAll('label[for="continueCheck"]');
    const buttons = [...document.querySelectorAll('button, input[type="submit"], input[type="button"]')]
      .filter(node => (node.value || node.textContent || '').trim() === 'Continue shopping' && visible(node));
    if (boxes.length !== 1 || labels.length !== 1 || buttons.length !== 1 ||
        labels[0].textContent.trim() !== 'I am human' || !visible(boxes[0]))
      return now - started >= 15000 ? manual('unrecognized_controls') : result('waiting');
    const box = boxes[0], button = buttons[0];
    if (!enabled(box)) return now - started >= 15000 ? manual('checkbox_disabled') : result('waiting');
    try {
      if (phase === 'loading') {
        changed = now;
        if (box.checked && !enabled(button)) {
          box.click(); steps.push('checkbox_unchecked'); uncheckedAt = now; phase = 'recheck';
          return result('waiting');
        }
        if (!box.checked) { box.click(); steps.push('checkbox_checked'); }
        phase = 'enabled';
      }
      if (phase === 'recheck') {
        if (now - uncheckedAt < 250) return result('waiting');
        if (box.checked) return manual('checkbox_did_not_uncheck');
        box.click(); steps.push('checkbox_rechecked'); changed = now; phase = 'enabled';
      }
      if (!box.checked) return manual('checkbox_not_checked');
      if (!enabled(button)) {
        if (!retried && now - changed >= 8000) {
          retried = true; box.click(); steps.push('checkbox_unchecked_retry');
          uncheckedAt = now; phase = 'recheck';
        } else if (retried && now - changed >= 60000) return manual('continue_button_stayed_disabled');
        return result('waiting');
      }
      // 仅点击页面自己启用的按钮；不改 disabled、不提交表单或修改网页监听器。
      button.click(); steps.push('continue_clicked'); changed = now; phase = 'submitted';
      return result('waiting');
    } catch { return manual('control_error'); }
  };
};
