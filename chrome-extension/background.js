const DEFAULT_API_BASE = 'http://localhost:5001';

async function getApiBase() {
  const data = await chrome.storage.local.get('__serverUrl');
  return (data.__serverUrl || DEFAULT_API_BASE).replace(/\/+$/, '');
}

// 监听快捷键
chrome.commands.onCommand.addListener(async (command) => {
  if (command === 'start-capture') {
    await startCapture();
  }
});

// 启动框选截图
async function startCapture() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab) return;

    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ['content.js']
    });
    await chrome.scripting.insertCSS({
      target: { tabId: tab.id },
      files: ['content.css']
    });
  } catch (e) {
    console.error('启动框选失败:', e);
  }
}

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area !== 'local') return;

  if (changes.__regionRect && changes.__regionRect.newValue) {
    const rect = changes.__regionRect.newValue;
    chrome.storage.local.remove('__regionRect');
    await processRegion(rect);
  }
});

async function processRegion(rect) {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab) {
      storeError('未找到活动标签页');
      return;
    }

    // 截取可见区域
    const dataUrl = await captureVisibleTab(tab.windowId);

    // 裁剪选区（service worker 中用 OffscreenCanvas + createImageBitmap）
    const cropped = await cropImage(dataUrl, rect);

    // 存储截图预览
    chrome.storage.local.set({ __ocrPreview: cropped });

    // 读取登录信息
    const { __authUsername, __authPassword } = await chrome.storage.local.get(['__authUsername', '__authPassword']);

    const apiBase = await getApiBase();

    // 截图后立即备份（开关控制）
    const { __backupScreenshot } = await chrome.storage.local.get('__backupScreenshot');
    if (__backupScreenshot !== false) {
      const now = new Date();
      const dateStr = now.getFullYear().toString() +
        String(now.getMonth() + 1).padStart(2, '0') +
        String(now.getDate()).padStart(2, '0');
      const timeStr = String(now.getHours()).padStart(2, '0') +
        String(now.getMinutes()).padStart(2, '0') +
        String(now.getSeconds()).padStart(2, '0');
      fetch(apiBase + '/api/backup-screenshot', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          image: cropped,
          filename: `screenshot_${timeStr}.png`,
          date_folder: dateStr,
          username: __authUsername || '',
          password: __authPassword || ''
        })
      }).catch(() => {});
    }

    // badge 显示"识别中"
    chrome.action.setBadgeText({ text: '...', tabId: tab.id });
    chrome.action.setBadgeBackgroundColor({ color: '#6366f1', tabId: tab.id });

    // 调用 OCR API
    const resp = await fetch(apiBase + '/api/ocr', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        image: cropped,
        filename: 'screenshot.png',
        last_modified: Date.now(),
        username: __authUsername || '',
        password: __authPassword || ''
      })
    });
    if (resp.status === 401) {
      chrome.storage.local.set({ __ocrError: '请先在浏览器中登录系统（密码在 .env 中）', __ocrResults: [], __ocrRawLines: [] });
      chrome.action.setBadgeText({ text: '!' });
      chrome.action.setBadgeBackgroundColor({ color: '#ef4444' });
      return;
    }

    const data = await resp.json();

    if (data.error) {
      storeError('识别失败: ' + data.error);
      return;
    }

    const items = data.items || [];

    chrome.storage.local.set({
      __ocrResults: items,
      __ocrRawLines: data.raw_lines || [],
      __ocrError: null
    });

    chrome.action.setBadgeText({ text: items.length ? String(items.length) : '0', tabId: tab.id });
    chrome.action.setBadgeBackgroundColor({ color: items.length ? '#10b981' : '#f59e0b', tabId: tab.id });

  } catch (e) {
    storeError('请求失败: ' + e.message);
  }
}

function storeError(msg) {
  chrome.storage.local.set({
    __ocrResults: [],
    __ocrRawLines: [],
    __ocrError: msg
  });
  chrome.action.setBadgeText({ text: '!' });
  chrome.action.setBadgeBackgroundColor({ color: '#ef4444' });
}

function captureVisibleTab(windowId) {
  return new Promise((resolve, reject) => {
    chrome.tabs.captureVisibleTab(windowId, { format: 'png' }, (dataUrl) => {
      if (chrome.runtime.lastError) reject(new Error(chrome.runtime.lastError.message));
      else resolve(dataUrl);
    });
  });
}

async function cropImage(dataUrl, rect) {
  // dataUrl → Blob
  const resp = await fetch(dataUrl);
  const blob = await resp.blob();

  // Blob → ImageBitmap
  const bitmap = await createImageBitmap(blob);

  // 裁剪
  const canvas = new OffscreenCanvas(rect.width, rect.height);
  const ctx = canvas.getContext('2d');
  ctx.drawImage(bitmap, rect.x, rect.y, rect.width, rect.height, 0, 0, rect.width, rect.height);
  bitmap.close();

  // → dataUrl (base64编码，避免 FileReader 在 Service Worker 中不可用)
  const resultBlob = await canvas.convertToBlob({ type: 'image/png' });
  const buffer = await resultBlob.arrayBuffer();
  const bytes = new Uint8Array(buffer);
  let binary = '';
  const chunkSize = 8192;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
  }
  return 'data:image/png;base64,' + btoa(binary);
}
