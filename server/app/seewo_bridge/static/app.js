/* Dashboard logic for seewo-bridge: vanilla JS, no external resources.
 * Message bodies are only fetched after the reader ticks "显示正文". */
(function () {
  'use strict';

  var KEY_STORAGE = 'seewo.accessKey';
  var PAGE_SIZE = 20;
  var MAX_PAGES = 15; // "load earlier" stops here; reload the page to go back to the newest
  var POLL_MS = 30000;

  var STATE_TEXT = {
    ok: '会话正常',
    needs_relogin: '需要重新登录',
    error: '请求出错（会自动重试）',
    no_session: '尚无会话',
    starting: '正在验证会话'
  };
  var TYPE_TEXT = { text: '文字', image: '图片', emoji: '表情', card: '贺卡' };
  var EMOJI_LABELS = ['OK', '点赞', '加油', '好好学习', '抱抱', '期待哦', '生日快乐', '爱你哟',
    '谢谢', '逢考必过', '太感动了', '收到', '我可以的', '送你花花', '乖巧', '我错了',
    'Biu~', '拜拜', '我方了', '好冷', '妙啊', '晚安', '辛苦了', '问号'];

  var state = {
    key: sessionStorage.getItem(KEY_STORAGE) || '',
    connected: false,
    showContent: true,
    emojiId: '1',
    pagesLoaded: 0,
    reachedEnd: false,
    seen: {},
    topSignature: ''
  };

  function $(id) { return document.getElementById(id); }

  function api(path, options) {
    options = options || {};
    var init = { method: options.method || 'GET', headers: { 'Authorization': 'Bearer ' + state.key } };
    if (options.body !== undefined) {
      init.body = options.body;
      // fetch() sends a string body as text/plain; JSON endpoints require application/json.
      // FormData bodies must keep the browser-generated multipart boundary.
      if (typeof options.body === 'string') { init.headers['Content-Type'] = 'application/json'; }
    }
    return fetch(path, init).then(function (response) {
      return response.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (err) { data = null; }
        if (!response.ok) {
          var failure = new Error(data && data.error && data.error.message ? data.error.message : (text || ('HTTP ' + response.status)));
          failure.status = response.status;
          failure.code = data && data.error && data.error.code;
          throw failure;
        }
        return data;
      });
    });
  }

  function fmt(ms) {
    return ms ? new Date(ms).toLocaleString('zh-CN', { hour12: false }) : '—';
  }

  var toastTimer = null;
  function toast(text) {
    var box = $('toast');
    box.textContent = text;
    box.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { box.classList.remove('show'); }, 3500);
  }

  function failure(err) {
    if (err && err.status === 401) {
      disconnect();
      toast('访问密钥不正确');
    } else {
      toast(err && err.message ? err.message : '请求失败');
    }
  }

  /* ---- status ----------------------------------------------------------------- */
  function renderStatus(status) {
    var badge = $('stateBadge');
    badge.className = 'badge ' + status.state;
    badge.textContent = STATE_TEXT[status.state] || status.state;
    $('stateText').textContent = status.stateText || '';
    $('version').textContent = 'v' + status.version;
    $('childName').textContent = status.childName || '未知';
    $('childUid').textContent = status.childUid || '—';
    $('syncedAt').textContent = fmt(status.syncedAt);
    $('lastOkAt').textContent = fmt(status.lastOkAt);
    $('nextProbeAt').textContent = status.nextProbeAt ? fmt(status.nextProbeAt) : '—';
    $('cookieExpiresAt').textContent = status.localCookieExpiresAt ? fmt(status.localCookieExpiresAt) : '未知';
    $('toolContactAt').textContent = fmt(status.lastLoginToolContactAt);
    $('reloginHint').hidden = status.state !== 'needs_relogin';
    var lastError = $('lastError');
    if (status.lastError) {
      lastError.hidden = false;
      lastError.textContent = '最近一次错误：' + (status.lastError.message || '') + '（' + fmt(status.lastError.at) + '）';
    } else {
      lastError.hidden = true;
    }
    $('sendCard').hidden = !status.allowSend;
    $('sendOffCard').hidden = !!status.allowSend;
  }

  function refreshStatus() {
    return api('/api/status').then(renderStatus);
  }

  /* ---- messages --------------------------------------------------------------- */
  function renderMessage(row) {
    var item = document.createElement('li');
    item.className = row.IsOwn ? 'mine' : 'theirs';

    var avatar = document.createElement('span');
    avatar.className = 'avatar';
    avatar.textContent = row.IsOwn ? '我' : '孩';

    var bubble = document.createElement('div');
    bubble.className = 'bubble';

    var meta = document.createElement('div');
    meta.className = 'meta';
    var who = document.createElement('b');
    who.textContent = row.IsOwn ? '我 → 孩子' : '孩子 → 我';
    meta.appendChild(who);
    var typeName = TYPE_TEXT[row.TypeName] || '未知';
    meta.appendChild(document.createTextNode(' · ' + fmt(row.SendTime) + ' · ' +
      typeName + (row.ContentLength ? ' · ' + row.ContentLength + ' 字' : '')));
    if (state.showContent && row.SenderName) {
      meta.appendChild(document.createTextNode(' · 发送者：' + row.SenderName));
    }

    var body = document.createElement('div');
    if (state.showContent) {
      body.className = 'body';
      if (row.TypeName === 'emoji') {
        var id = String(row.Content || '').trim();
        body.textContent = '内置表情 #' + id + ' · ' + (EMOJI_LABELS[Number(id) - 1] || '');
        if (/^([1-9]|1[0-9]|2[0-4])$/.test(id)) {
          var face = document.createElement('img');
          face.className = 'emoji-img';
          face.loading = 'lazy';
          face.alt = EMOJI_LABELS[Number(id) - 1] || ('表情 ' + id);
          face.src = '/emoji/' + id + '.png';
          face.onerror = function () { face.remove(); };
          body.appendChild(face);
        }
      } else if (row.TypeName === 'card' && row.CardText) {
        body.textContent = '贺卡：' + row.CardText;
      } else {
        body.textContent = row.Content || '';
      }
      if (row.HasResource && row.ResourceUrl) {
        var img = document.createElement('img');
        img.loading = 'lazy';
        img.alt = '';
        img.referrerPolicy = 'no-referrer';
        img.src = row.ResourceUrl;
        img.onerror = function () { img.remove(); };
        body.appendChild(img);
      }
    } else {
      body.className = 'body placeholder';
      if (row.ContentLength) {
        body.textContent = '（正文已隐藏，勾选「显示正文」查看）';
      } else if (row.HasResource || row.HasCardConfig) {
        body.textContent = '（含图片或贺卡资源，勾选「显示正文」查看）';
      } else {
        body.textContent = '（空）';
      }
    }
    bubble.appendChild(meta);
    bubble.appendChild(body);
    item.appendChild(avatar);
    item.appendChild(bubble);
    return item;
  }

  function appendRows(rows, older) {
    // API pages are chronological (oldest -> newest); page 1 is the newest page,
    // so appending page 1 in its natural order puts the latest note at the bottom.
    // Earlier pages are inserted above the current top without moving the viewport.
    var box = $('messages');
    var scroller = $('chatScroll');
    var anchor = older ? box.firstChild : null;
    var anchorTop = anchor ? anchor.getBoundingClientRect().top : 0;
    var fresh = 0;
    rows.forEach(function (row) {
      if (state.seen[row.Id]) { return; }
      state.seen[row.Id] = true;
      fresh += 1;
      var item = renderMessage(row);
      if (older) { box.insertBefore(item, anchor); }
      else { box.appendChild(item); }
    });
    // Keep the previously visible content in place when older notes are prepended.
    if (older && anchor) { scroller.scrollTop += anchor.getBoundingClientRect().top - anchorTop; }
    else if (!older) { scroller.scrollTop = scroller.scrollHeight; }
    return fresh;
  }

  function resetList() {
    state.pagesLoaded = 0;
    state.reachedEnd = false;
    state.seen = {};
    state.topSignature = '';
    $('messages').textContent = '';
    $('moreButton').disabled = false;
    $('moreButton').textContent = '加载更早的留言';
  }

  function loadNextPage(force) {
    if (state.reachedEnd) { return Promise.resolve(); }
    if (state.pagesLoaded >= MAX_PAGES) {
      state.reachedEnd = true;
      $('moreButton').disabled = true;
      $('moreButton').textContent = '已到单页加载上限，刷新可回到最新';
      return Promise.resolve();
    }
    var page = state.pagesLoaded + 1;
    var url = '/api/messages?pageSize=' + PAGE_SIZE + '&page=' + page + (state.showContent ? '&content=1' : '') + (force ? '&refresh=1' : '');
    return api(url).then(function (data) {
      var rows = data.Messages || [];
      if (page === 1) { state.topSignature = rows.map(function (r) { return r.Id; }).join(','); }
      var added = appendRows(rows, page > 1);
      state.pagesLoaded += 1;
      if (rows.length < PAGE_SIZE) {
        state.reachedEnd = true;
        $('moreButton').disabled = true;
        $('moreButton').textContent = '没有更早的留言了';
      }
      $('messagesMeta').textContent = '已显示 ' + Object.keys(state.seen).length + ' 条' + (data.Cached ? '（' + Math.max(0, Math.round((Date.now() - data.FetchedAt) / 1000)) + ' 秒前的数据）' : '');
      return added;
    });
  }

  function loadTop(force) {
    resetList();
    return loadNextPage(force);
  }

  function poll() {
    if (!state.connected || document.visibilityState !== 'visible') { return; }
    refreshStatus().catch(function () { /* banner is enough */ });
    api('/api/messages?pageSize=' + PAGE_SIZE + '&page=1' + (state.showContent ? '&content=1' : ''))
      .then(function (data) {
        var signature = (data.Messages || []).map(function (r) { return r.Id; }).join(',');
        if (signature !== state.topSignature) { return loadTop(false); }
      })
      .catch(function () { /* the status card reports failures */ });
  }

  /* ---- sending ---------------------------------------------------------------- */
  function afterSend(data) {
    var box = $('sendResult');
    box.className = 'hint good';
    box.textContent = '已发送（' + fmt(data.SentAt) + '），对方在班牌和微信里都能看到。';
    toast('已发送');
    return loadTop(true);
  }

  function sendFailure(err) {
    var box = $('sendResult');
    box.className = 'hint warn';
    box.textContent = err && err.message ? '发送失败：' + err.message : '发送失败';
    failure(err);
  }

  function sendJson(kind) {
    var payload = { type: kind, allowSend: true };
    var what;
    if (kind === 'text') {
      payload.text = $('sendText').value;
      what = $('sendText').value.trim();
      if (!what) { return toast('请先输入要发送的文字'); }
    } else {
      payload.emojiId = $('emojiId').value;
      what = '内置表情 #' + payload.emojiId + ' ' + (EMOJI_LABELS[Number(payload.emojiId) - 1] || '');
    }
    if (!confirm('确认发送？对方可见：' + what)) { return; }
    api('/api/send', { method: 'POST', body: JSON.stringify(payload) }).then(afterSend).catch(sendFailure);
  }

  function sendFile(kind) {
    var file = $('imageFile').files[0];
    if (!file) { return toast('请先选择一张 PNG 或 JPG 图片'); }
    var form = new FormData();
    form.append('type', kind);
    form.append('allowSend', 'true');
    form.append('file', file, file.name);
    var what = kind === 'image' ? '图片 ' + file.name : '贺卡（正文：' + $('sendText').value.trim() + '）';
    if (kind === 'card') {
      var text = $('sendText').value.trim();
      if (!text) { return toast('发送贺卡需要先在上面的输入框里写贺卡正文'); }
      form.append('cardText', text);
    }
    if (!confirm('确认发送？对方可见：' + what)) { return; }
    api('/api/send', { method: 'POST', body: form }).then(afterSend).catch(sendFailure);
  }

  /* ---- emoji picker ------------------------------------------------------------ */
  function selectEmoji(id) {
    state.emojiId = String(id);
    $('emojiId').value = state.emojiId;
    $('emojiPreview').src = '/emoji/' + state.emojiId + '.png';
    $('emojiPreviewLabel').textContent = state.emojiId + ' · ' + (EMOJI_LABELS[Number(state.emojiId) - 1] || '');
    Array.prototype.forEach.call($('emojiPicker').children, function (tile) {
      tile.classList.toggle('selected', tile.getAttribute('data-id') === state.emojiId);
    });
  }

  function initEmojiPicker() {
    var select = $('emojiId');
    EMOJI_LABELS.forEach(function (label, index) {
      var id = String(index + 1);
      var option = document.createElement('option');
      option.value = id;
      option.textContent = id + ' · ' + label;
      select.appendChild(option);
      var tile = document.createElement('button');
      tile.type = 'button';
      tile.className = 'emoji-choice';
      tile.setAttribute('data-id', id);
      tile.title = id + ' · ' + label;
      var img = document.createElement('img');
      img.src = '/emoji/' + id + '.png';
      img.alt = label;
      img.loading = 'lazy';
      var caption = document.createElement('span');
      caption.textContent = label;
      tile.appendChild(img);
      tile.appendChild(caption);
      tile.addEventListener('click', function () { selectEmoji(id); });
      $('emojiPicker').appendChild(tile);
    });
    select.addEventListener('change', function () { selectEmoji(select.value); });
    selectEmoji('1');
  }

  /* ---- integration settings --------------------------------------------------- */
  function updateOnebotMode() {
    var mode = $('onebotMode').value;
    var jsonApi = mode === 'http_api';
    $('astrbotFields').hidden = jsonApi;
    $('onebotUserIdLabel').hidden = !jsonApi;
    $('onebotReportButton').disabled = mode === 'ws_client';
    $('onebotReportButton').title = mode === 'ws_client' ? '反向 WebSocket 模式会自动推送孩子的新留言' : '';
    $('onebotApiUrl').placeholder = mode === 'ws_client' ? 'ws://127.0.0.1:6200/ws'
      : mode === 'astrbot' ? 'http://127.0.0.1:6199' : 'http://127.0.0.1:3000';
    $('onebotToken').placeholder = mode === 'ws_client' ? 'AstrBot 机器人的反向 WebSocket Token' : '留空表示不修改';
    if (mode === 'ws_client') {
      $('onebotModeHint').textContent = '反向 WebSocket 模式：在 AstrBot 机器人列表新建 OneBot(aiocqhttp) 机器人后，把它的反向 WebSocket 地址（ws://主机:端口/ws）与 Token 填到这里；桥会主动连上去，把孩子新留言作为 OneBot 事件推送，并通过 send_private_msg 把回复发回希沃。测试连接只做握手。';
    } else {
      $('onebotModeHint').textContent = 'AstrBot 上报模式：API 地址填 aiocqhttp 适配器的 HTTP POST 端点（本机 http://127.0.0.1:6199）；「测试连接」只发一个 lifecycle 元事件，不会触发大模型或发消息。';
    }
  }

  function renderSettings(view) {
    $('aiEnabled').checked = !!view.ai.enabled;
    $('aiBaseUrl').value = view.ai.baseUrl || '';
    $('aiModel').value = view.ai.model || '';
    $('aiSystemPrompt').value = view.ai.systemPrompt || '';
    $('aiApiKey').value = '';
    $('aiApiKey').placeholder = view.ai.hasApiKey ? '已保存（留空表示不修改）' : '留空表示不修改';
    $('aiBadge').textContent = view.ai.enabled ? (view.aiReady ? '已启用' : '待补全') : '未启用';
    $('aiBadge').className = 'badge' + (view.aiReady ? ' ok' : '');
    $('onebotEnabled').checked = !!view.onebot.enabled;
    $('onebotApiUrl').value = view.onebot.apiUrl || '';
    $('onebotMode').value = view.onebot.mode || 'http_api';
    $('onebotSelfId').value = view.onebot.selfId || '';
    $('onebotEventUserId').value = view.onebot.eventUserId || '';
    updateOnebotMode();
    $('onebotUserId').value = view.onebot.reportUserId || '';
    $('onebotReportEnabled').checked = !!view.onebot.reportEnabled;
    $('onebotToken').value = '';
    $('onebotToken').placeholder = view.onebot.hasAccessToken ? '已保存（留空表示不修改）' : '留空表示不修改';
    $('onebotBadge').textContent = view.onebot.enabled ? (view.onebotReady ? '已启用' : '待补全') : '未启用';
    $('onebotBadge').className = 'badge' + (view.onebotReady ? ' ok' : '');
    if (view.lastTest && view.lastTest.ai) {
      $('aiStatus').textContent = view.lastTest.ai.ok
        ? ('上次测试成功：' + view.lastTest.ai.model + ' · ' + view.lastTest.ai.latencyMs + ' ms')
        : ('上次测试失败：' + (view.lastTest.ai.error || ''));
    }
    if (view.lastTest && view.lastTest.onebot) {
      $('onebotStatus').textContent = view.lastTest.onebot.ok
        ? ('上次测试成功：' + (view.lastTest.onebot.nickname || 'OneBot') + ' · ' + view.lastTest.onebot.latencyMs + ' ms')
        : ('上次测试失败：' + (view.lastTest.onebot.error || ''));
    }
  }

  function settingsPayload() {
    return {
      ai: {
        enabled: $('aiEnabled').checked,
        baseUrl: $('aiBaseUrl').value.trim(),
        model: $('aiModel').value.trim(),
        systemPrompt: $('aiSystemPrompt').value,
        apiKey: $('aiApiKey').value || null
      },
      onebot: {
        enabled: $('onebotEnabled').checked,
        apiUrl: $('onebotApiUrl').value.trim(),
        mode: $('onebotMode').value,
        selfId: $('onebotSelfId').value.trim(),
        eventUserId: $('onebotEventUserId').value.trim(),
        accessToken: $('onebotToken').value || null,
        reportEnabled: $('onebotReportEnabled').checked,
        reportUserId: $('onebotUserId').value.trim()
      }
    };
  }

  function loadSettings() {
    return api('/api/settings').then(renderSettings);
  }

  function saveSettings() {
    return api('/api/settings', { method: 'POST', body: JSON.stringify(settingsPayload()) })
      .then(function (data) { renderSettings(data.Settings); toast('设置已保存'); })
      .catch(failure);
  }

  function testIntegration(which) {
    var box = $(which + 'Status');
    box.textContent = '测试中…';
    return api('/api/settings/test/' + which, { method: 'POST' })
      .then(function (data) {
        box.textContent = '连接成功：' + (data.Result.model || data.Result.nickname || 'OK') + ' · ' + data.Result.latencyMs + ' ms';
        toast('连接成功');
        return loadSettings();
      })
      .catch(function (err) { box.textContent = '测试失败：' + err.message; failure(err); });
  }

  function generateReply() {
    $('sendResult').textContent = '正在生成回复…';
    return api('/api/ai/generate', { method: 'POST' })
      .then(function (data) {
        $('sendText').value = data.Text;
        $('sendResult').className = 'hint good';
        $('sendResult').textContent = '已生成回复（' + data.Model + '），请确认后再点「发送文字」。';
      })
      .catch(function (err) { $('sendResult').className = 'hint warn'; $('sendResult').textContent = '生成失败：' + err.message; failure(err); });
  }

  function reportLatest() {
    return api('/api/onebot/report', { method: 'POST' })
      .then(function () { toast('已上报最新留言'); return loadSettings(); })
      .catch(failure);
  }

  /* ---- settings drawer -------------------------------------------------------- */
  function toggleSettings(open) {
    $('settingsPanel').hidden = !open;
    $('settingsBackdrop').hidden = !open;
    if (open) { $('settingsClose').focus(); }
    else { $('settingsButton').focus(); }
  }

  /* ---- session ---------------------------------------------------------------- */
  function consumeKeyFromUrl() {
    // The login tool's "open panel" action opens "#key=<access key>": a URL fragment never
    // reaches the server. Keep it in the session store and drop it from the address bar at once.
    var match = /[#&]key=([^&]+)/.exec(location.hash);
    if (!match) { return; }
    state.key = decodeURIComponent(match[1]);
    sessionStorage.setItem(KEY_STORAGE, state.key);
    history.replaceState(null, '', location.pathname + location.search);
  }

  function connect() {
    var key = $('accessKey').value.trim() || state.key;
    if (!key) { return toast('请输入访问密钥'); }
    state.key = key;
    sessionStorage.setItem(KEY_STORAGE, key);
    refreshStatus()
      .then(function () {
        state.connected = true;
        $('main').hidden = false;
        $('accessKey').value = '';
        $('connect').disabled = true;
        $('disconnect').hidden = false;
        $('settingsButton').hidden = false;
        return loadTop(true).then(loadSettings);
      })
      .catch(failure);
  }

  function disconnect() {
    state.connected = false;
    state.key = '';
    sessionStorage.removeItem(KEY_STORAGE);
    $('main').hidden = true;
    $('messages').textContent = '';
    $('connect').disabled = false;
    $('disconnect').hidden = true;
    $('settingsButton').hidden = true;
    $('sendResult').textContent = '';
    toggleSettings(false);
  }

  function init() {
    initEmojiPicker();
    $('connect').addEventListener('click', connect);
    $('disconnect').addEventListener('click', disconnect);
    $('accessKey').addEventListener('keydown', function (event) { if (event.key === 'Enter') { connect(); } });
    $('probeButton').addEventListener('click', function () {
      api('/api/probe', { method: 'POST' }).then(function (data) { renderStatus(data.Status); toast('检查完成'); }).catch(failure);
    });
    $('refreshButton').addEventListener('click', function () { refreshStatus().catch(failure); loadTop(true).catch(failure); });
    $('showContent').addEventListener('change', function (event) { state.showContent = event.target.checked; loadTop(false).catch(failure); });
    $('moreButton').addEventListener('click', function () { loadNextPage(false).catch(failure); });
    $('sendTextButton').addEventListener('click', function () { sendJson('text'); });
    $('sendEmojiButton').addEventListener('click', function () { sendJson('emoji'); });
    $('sendImageButton').addEventListener('click', function () { sendFile('image'); });
    $('sendCardButton').addEventListener('click', function () { sendFile('card'); });
    $('aiGenerateButton').addEventListener('click', generateReply);
    $('aiSaveButton').addEventListener('click', saveSettings);
    $('aiTestButton').addEventListener('click', function () { testIntegration('ai'); });
    $('onebotSaveButton').addEventListener('click', saveSettings);
    $('onebotTestButton').addEventListener('click', function () { testIntegration('onebot'); });
    $('onebotReportButton').addEventListener('click', reportLatest);
    $('onebotMode').addEventListener('change', updateOnebotMode);
    $('settingsButton').addEventListener('click', function () { toggleSettings(true); });
    $('settingsClose').addEventListener('click', function () { toggleSettings(false); });
    $('settingsBackdrop').addEventListener('click', function () { toggleSettings(false); });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !$('settingsPanel').hidden) { toggleSettings(false); }
    });
    setInterval(poll, POLL_MS);
    consumeKeyFromUrl();
    if (state.key) { connect(); }   // remembered from the last visit, or handed over by the login tool
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
