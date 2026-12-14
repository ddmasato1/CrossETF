// Run on tests.preview only. Exercise the real Vue app at CSS breakpoints.
(async () => {
  const frame = document.createElement('iframe');
  frame.style.cssText = 'position:fixed;top:0;left:0;height:850px;border:none';
  frame.src = '/';
  const loaded = new Promise(resolve => frame.onload = resolve);
  document.body.append(frame);
  const failures = [];
  const pause = () => new Promise(resolve => setTimeout(resolve, 80));
  try {
    await loaded;
    const doc = frame.contentDocument;
    const one = selector => doc.querySelector(selector);
    const all = selector => [...doc.querySelectorAll(selector)];
    for (let i = 0; i < 50 && !one('article'); i++) await pause();
    const details = all('button').find(b => b.textContent.trim() === '展开详情');
    details?.click();
    await pause();
    for (const width of [320, 375, 390, 479, 480, 639, 640, 768, 1024, 1440]) {
      frame.style.width = width + 'px';
      await pause();
      for (const dark of [true, false]) {
        const check = (test, message) => { if (!test) failures.push({width, dark, message}); };
        if (doc.documentElement.classList.contains('dark') !== dark) one('button[aria-label^="切换到"]').click();
        one('.fear-greed-rating').click();
        await pause();
        const tooltip = one('#fearGreedExplanation').getBoundingClientRect();
        check(tooltip.left >= 0 && tooltip.right <= width, 'tooltip outside viewport');
        check(doc.documentElement.scrollWidth <= width, 'page overflow');
        check(one('canvas').width > 0 && one('canvas').height > 0, 'empty chart');
        check(one('article').offsetWidth > 0 === (width < 640), 'card breakpoint');
        check(one('table').offsetWidth > 0 === (width >= 640), 'table breakpoint');
        check(one('[aria-label="自动刷新频率"]').offsetWidth > 16, 'refresh hit area');
        check(all('select').every(s => s.options.length === 12), 'missing calculator options');
        const amount = all('span').find(s => s.textContent.trim().startsWith('≈'));
        check(amount && amount.getBoundingClientRect().height < 30, 'amount split');
        if (width < 640) {
          for (const group of ['etf', 'sector']) {
            const button = one('[data-mobile-' + group + '-list] button');
            button.click();
            await frame.contentWindow.Vue.nextTick();
            check(all('article dl').length === 1 && button.ariaExpanded === 'true', 'exclusive card');
            check(all('article dd, article .break-words').every(el => el.scrollWidth <= el.clientWidth + 1), 'clipped fields');
          }
        }
        one('button[title^="点击查看每日"]').click();
        await pause();
        check(one('[role=dialog]')?.textContent.includes('2026-10-16'), 'missing history');
        one('[aria-label="关闭历史档案"]').click();
        await frame.contentWindow.Vue.nextTick();
      }
    }
    if (failures.length) throw new Error(JSON.stringify(failures));
    return '20 viewport/theme combinations passed';
  } finally {
    frame.remove();
  }
})()
