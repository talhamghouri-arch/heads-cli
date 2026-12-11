'use strict';

// Heads VS Code client. The extension is a thin JSON-RPC client for
// `heads --ide`: it forwards prompts, renders streamed events, and answers
// approval requests. No bundler and no runtime dependencies.

const vscode = require('vscode');
const cp = require('child_process');
const crypto = require('crypto');

const MAX_LINE = 8 * 1024 * 1024;
const REQUEST_TIMEOUT = 120000;

let output;
let bridge;
let chatView;

function log() {
  if (!output) return;
  output.appendLine(Array.prototype.map.call(arguments, String).join(' '));
}

function spawnAsync(command, args, options) {
  return new Promise((resolve, reject) => {
    let child;
    try {
      child = cp.spawn(command, args, options);
    } catch (error) {
      reject(error);
      return;
    }
    const onError = (error) => {
      child.removeListener('spawn', onSpawn);
      reject(error);
    };
    const onSpawn = () => {
      child.removeListener('error', onError);
      resolve(child);
    };
    child.once('error', onError);
    child.once('spawn', onSpawn);
  });
}

class HeadsBridge {
  constructor(context, cwd) {
    this.context = context;
    this.cwd = cwd;
    this.child = null;
    this.buffer = Buffer.alloc(0);
    this.nextId = 1;
    this.pending = new Map();
    this.intentionalStop = false;
    this.started = false;
    this.state = { busy: false, provider: '', model: '', mode: '', sessionId: '' };
    this.permissionModes = ['ask', 'edits', 'auto', 'plan', 'readonly'];
    this.onEvent = () => {};
  }

  async start() {
    if (this.child) return;
    this.intentionalStop = false;
    this.buffer = Buffer.alloc(0);
    const config = vscode.workspace.getConfiguration('heads');
    const extra = config.get('args') || [];
    const command = String(config.get('command') || 'heads').trim() || 'heads';
    const python = String(config.get('python') || 'python').trim() || 'python';
    const base = ['--ide', '--cwd', this.cwd].concat(extra);
    const options = {
      cwd: this.cwd,
      windowsHide: true,
      env: Object.assign({}, process.env, { PYTHONUTF8: '1', HEADS_IDE: '1' }),
      stdio: ['pipe', 'pipe', 'pipe'],
    };
    let child;
    try {
      child = await spawnAsync(command, base, options);
    } catch (error) {
      log('could not start "' + command + '":', error.message);
      child = await spawnAsync(python, ['-m', 'heads'].concat(base), options);
    }
    this.child = child;
    this.started = true;
    child.stdout.on('data', (chunk) => this.onData(chunk));
    child.stderr.on('data', (chunk) => log('stderr:', chunk.toString('utf8').trimEnd()));
    child.once('error', (error) => {
      log('bridge error:', error.message);
      this.failAll(error);
    });
    child.once('exit', (code, signal) => this.onExit(code, signal));
    child.stdin.on('error', () => {});
    try {
      const init = await this.request('initialize', {});
      this.permissionModes = init.permissionModes || this.permissionModes;
      this.state = init.state || this.state;
      log('bridge ready:', JSON.stringify(init.server || {}));
      return init;
    } catch (error) {
      this.stop();
      throw error;
    }
  }

  stop() {
    this.intentionalStop = true;
    const child = this.child;
    this.child = null;
    if (!child) return;
    try {
      child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: this.nextId++, method: 'shutdown' }) + '\n');
    } catch (_) {
      // already gone
    }
    const timer = setTimeout(() => {
      try {
        child.kill();
      } catch (_) {
        // ignore
      }
    }, 1500);
    child.once('exit', () => clearTimeout(timer));
  }

  failAll(error) {
    for (const [, entry] of this.pending) {
      clearTimeout(entry.timer);
      entry.reject(error);
    }
    this.pending.clear();
  }

  onExit(code, signal) {
    const wasIntentional = this.intentionalStop;
    this.child = null;
    this.started = false;
    this.state.busy = false;
    this.failAll(new Error('heads bridge exited (code ' + code + ')'));
    if (!wasIntentional) {
      this.onEvent('bridge/down', {
        text: 'heads exited unexpectedly' + (signal ? ' (' + signal + ')' : '') + '.',
      });
    }
  }

  onData(chunk) {
    this.buffer = Buffer.concat([this.buffer, chunk]);
    if (this.buffer.length > MAX_LINE) {
      log('dropping oversized bridge buffer');
      this.buffer = Buffer.alloc(0);
      return;
    }
    for (;;) {
      const index = this.buffer.indexOf(10);
      if (index === -1) break;
      const line = this.buffer.subarray(0, index).toString('utf8').trim();
      this.buffer = this.buffer.subarray(index + 1);
      if (line) this.dispatch(line);
    }
  }

  dispatch(line) {
    let message;
    try {
      message = JSON.parse(line);
    } catch (error) {
      log('ignoring non-JSON line from bridge:', line.slice(0, 200));
      return;
    }
    if (message && message.id !== undefined && message.id !== null && !message.method) {
      const entry = this.pending.get(message.id);
      if (!entry) return;
      this.pending.delete(message.id);
      clearTimeout(entry.timer);
      if (message.error) {
        const error = new Error(message.error.message || 'bridge error');
        error.code = message.error.code;
        entry.reject(error);
      } else {
        entry.resolve(message.result);
      }
      return;
    }
    if (!message || typeof message.method !== 'string') return;
    if (message.method === 'chat/state' || message.method === 'session/changed') {
      this.state = Object.assign({}, this.state, message.params || {});
    }
    this.onEvent(message.method, message.params || {});
  }

  send(payload) {
    const child = this.child;
    if (!child || !child.stdin.writable) {
      throw new Error('heads bridge is not running');
    }
    child.stdin.write(JSON.stringify(payload) + '\n');
  }

  request(method, params, timeout) {
    return new Promise((resolve, reject) => {
      const id = this.nextId++;
      const entry = {
        resolve,
        reject,
        timer: setTimeout(() => {
          this.pending.delete(id);
          reject(new Error(method + ' timed out'));
        }, timeout || REQUEST_TIMEOUT),
      };
      this.pending.set(id, entry);
      try {
        this.send({ jsonrpc: '2.0', id, method, params: params || {} });
      } catch (error) {
        clearTimeout(entry.timer);
        this.pending.delete(id);
        reject(error);
      }
    });
  }
}

function workspaceRoot() {
  const folders = vscode.workspace.workspaceFolders;
  if (folders && folders.length) return folders[0].uri.fsPath;
  return undefined;
}

function severityName(severity) {
  switch (severity) {
    case vscode.DiagnosticSeverity.Error:
      return 'error';
    case vscode.DiagnosticSeverity.Warning:
      return 'warning';
    case vscode.DiagnosticSeverity.Information:
      return 'info';
    default:
      return 'hint';
  }
}

function collectContext() {
  const config = vscode.workspace.getConfiguration('heads');
  const editor = vscode.window.activeTextEditor;
  if (!editor) return undefined;
  const document = editor.document;
  const context = { file: vscode.workspace.asRelativePath(document.uri, false) };
  if (config.get('attachSelection') && !editor.selection.isEmpty) {
    const text = document.getText(editor.selection);
    if (text.trim()) {
      context.selection = {
        text: text.slice(0, 20000),
        start: { line: editor.selection.start.line },
        end: { line: editor.selection.end.line },
      };
    }
  }
  if (config.get('attachDiagnostics')) {
    const rows = vscode.languages.getDiagnostics(document.uri).slice(0, 50).map((item) => ({
      file: context.file,
      line: item.range.start.line + 1,
      severity: severityName(item.severity),
      message: item.message,
    }));
    if (rows.length) context.diagnostics = rows;
  }
  return context;
}

function showError(error) {
  const text = error && error.message ? error.message : String(error);
  log('error:', text);
  vscode.window.showErrorMessage('Heads: ' + text);
  if (chatView) chatView.post('notice', { level: 'error', text });
}

async function ensureBridge() {
  if (bridge && bridge.started) return bridge;
  if (!bridgePromise) {
    bridgePromise = startBridge().finally(() => {
      bridgePromise = null;
    });
  }
  return bridgePromise;
}

let bridgePromise = null;

async function startBridge() {
  const cwd = workspaceRoot();
  if (!cwd) {
    throw new Error('open a folder before starting Heads');
  }
  bridge = new HeadsBridge(extensionContext, cwd);
  bridge.onEvent = (method, params) => {
    if (chatView) chatView.post('event', { method, params });
  };
  await bridge.start();
  return bridge;
}

let extensionContext;

class ChatViewProvider {
  constructor(context) {
    this.context = context;
    this.view = null;
  }

  resolveWebviewView(view) {
    this.view = view;
    view.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, 'media')],
    };
    view.webview.html = this.html(view.webview);
    view.webview.onDidReceiveMessage((message) => this.onMessage(message));
    view.onDidDispose(() => {
      this.view = null;
    });
  }

  post(type, payload) {
    if (this.view) {
      this.view.webview.postMessage(Object.assign({ type }, payload || {}));
    }
  }

  async onMessage(message) {
    if (!message || typeof message.type !== 'string') return;
    try {
      switch (message.type) {
        case 'ready':
          this.post('state', { state: bridge ? bridge.state : {}, attached: Boolean(workspaceRoot()) });
          this.restoreHistory();
          break;
        case 'send':
          await this.send(
            String(message.text || ''),
            Array.isArray(message.images) ? message.images : []
          );
          break;
        case 'cancel':
          await this.cancel();
          break;
        case 'approval':
          if (!bridge || !bridge.started) return;
          await bridge.request('approval/respond', {
            id: String(message.id || ''),
            decision: String(message.decision || 'no'),
          });
          break;
        case 'pickModel':
          await pickModel();
          break;
        case 'pickMode':
          await pickMode();
          break;
        case 'newSession':
          await newSession();
          break;
        case 'restart':
          await restartBridge();
          break;
        case 'openSettings':
          vscode.commands.executeCommand('workbench.action.openSettings', 'heads');
          break;
        default:
          break;
      }
    } catch (error) {
      showError(error);
    }
  }

  async send(text, images) {
    const hasImages = Array.isArray(images) && images.length > 0;
    if (!text.trim() && !hasImages) return;
    const active = await ensureBridge();
    const context = collectContext();
    const params = { text };
    if (context) params.context = context;
    if (hasImages) params.images = images;
    await active.request('chat/send', params);
  }

  async cancel() {
    if (!bridge || !bridge.started) return;
    await bridge.request('chat/cancel', {});
    this.post('notice', { level: 'warning', text: 'Stopping...' });
  }

  async restoreHistory() {
    if (!bridge || !bridge.started || bridge.state.busy) return;
    try {
      const history = await bridge.request('session/history', { limit: 60 });
      this.post('reset', {});
      this.post('history', { messages: history.messages || [] });
    } catch (error) {
      log('could not restore history:', error.message);
    }
  }

  html(webview) {
    const nonce = crypto.randomBytes(16).toString('base64');
    const csp = [
      "default-src 'none'",
      "style-src 'unsafe-inline'",
      "script-src 'nonce-" + nonce + "'",
      "img-src " + webview.cspSource + ' data:',
    ].join('; ');
    return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="${csp}">
<style>
  :root { color-scheme: light dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 0;
    font-family: var(--vscode-font-family);
    font-size: var(--vscode-font-size);
    color: var(--vscode-foreground);
    background: var(--vscode-sideBar-background, transparent);
    display: flex;
    flex-direction: column;
    height: 100vh;
  }
  header {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 6px 8px;
    border-bottom: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.3));
    flex: 0 0 auto;
  }
  .chip {
    border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.3));
    background: var(--vscode-button-secondaryBackground, transparent);
    color: var(--vscode-button-secondaryForeground, inherit);
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 11px;
    cursor: pointer;
    max-width: 45%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .chip:hover { background: var(--vscode-toolbar-hoverBackground, rgba(128,128,128,0.2)); }
  .spacer { flex: 1; }
  #log {
    flex: 1 1 auto;
    overflow-y: auto;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .row { display: flex; flex-direction: column; gap: 2px; }
  .who { font-size: 10px; text-transform: uppercase; letter-spacing: 0.06em; opacity: 0.6; }
  .bubble {
    border-radius: 6px;
    padding: 6px 8px;
    white-space: pre-wrap;
    word-wrap: break-word;
    overflow-wrap: anywhere;
    line-height: 1.45;
  }
  .user .bubble { background: var(--vscode-button-background); color: var(--vscode-button-foreground); }
  .assistant .bubble { background: var(--vscode-editor-background, rgba(128,128,128,0.08)); border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.25)); }
  .assistant .bubble code { font-family: var(--vscode-editor-font-family); font-size: 0.95em; }
  .tool {
    border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.3));
    border-radius: 6px;
    font-size: 12px;
    overflow: hidden;
  }
  .tool-head {
    display: flex;
    gap: 6px;
    align-items: baseline;
    padding: 4px 8px;
    background: var(--vscode-textBlockQuote-background, rgba(128,128,128,0.08));
    cursor: pointer;
  }
  .tool-name { font-weight: 600; }
  .tool-detail { opacity: 0.75; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tool pre {
    margin: 0;
    padding: 6px 8px;
    max-height: 220px;
    overflow: auto;
    font-family: var(--vscode-editor-font-family);
    font-size: 11px;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .tool.error { border-color: var(--vscode-errorForeground, #f44); }
  .tool.error .tool-name { color: var(--vscode-errorForeground, #f44); }
  .tool.ok .tool-name { color: var(--vscode-testing-iconPassed, #3fb950); }
  .notice { font-size: 11px; opacity: 0.8; padding: 2px 4px; border-left: 2px solid var(--vscode-panel-border, #888); }
  .notice.warning { color: var(--vscode-editorWarning-foreground, #d29922); border-color: currentColor; }
  .notice.error { color: var(--vscode-errorForeground, #f44); border-color: currentColor; }
  .approval {
    border: 1px solid var(--vscode-editorWarning-foreground, #d29922);
    border-radius: 6px;
    padding: 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .approval .title { font-weight: 600; }
  .approval .reason { font-size: 11px; opacity: 0.8; }
  .approval pre {
    margin: 0;
    max-height: 180px;
    overflow: auto;
    font-family: var(--vscode-editor-font-family);
    font-size: 11px;
    white-space: pre-wrap;
    word-break: break-word;
    background: var(--vscode-textCodeBlock-background, rgba(128,128,128,0.12));
    padding: 6px;
    border-radius: 4px;
  }
  .attachments { display: flex; flex-wrap: wrap; gap: 6px; }
  .attachment {
    display: flex;
    align-items: center;
    gap: 4px;
    border: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.3));
    border-radius: 4px;
    padding: 2px 4px;
    font-size: 10px;
    max-width: 100%;
  }
  .attachment img { width: 28px; height: 28px; object-fit: cover; border-radius: 3px; }
  .attachment span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 120px; }
  .attachment button { padding: 0 4px; font-size: 10px; background: transparent; color: inherit; }
  .bubble .thumbs { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 4px; }
  .bubble .thumbs img {
    max-width: 120px;
    max-height: 90px;
    border-radius: 3px;
    border: 1px solid rgba(128,128,128,0.35);
  }
  .actions { display: flex; gap: 6px; flex-wrap: wrap; }
  button {
    font-family: inherit;
    font-size: 11px;
    border: none;
    border-radius: 4px;
    padding: 4px 10px;
    cursor: pointer;
    background: var(--vscode-button-background);
    color: var(--vscode-button-foreground);
  }
  button.secondary { background: var(--vscode-button-secondaryBackground); color: var(--vscode-button-secondaryForeground); }
  button.danger { background: var(--vscode-inputValidation-errorBackground, #5a1d1d); color: var(--vscode-errorForeground, #fff); }
  button:disabled { opacity: 0.5; cursor: default; }
  footer {
    flex: 0 0 auto;
    border-top: 1px solid var(--vscode-panel-border, rgba(128,128,128,0.3));
    padding: 6px 8px;
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  #composer { display: flex; gap: 6px; align-items: flex-end; }
  #attach { flex: 0 0 auto; align-self: stretch; }
  textarea {
    flex: 1;
    resize: none;
    min-height: 42px;
    max-height: 160px;
    font-family: inherit;
    font-size: inherit;
    color: var(--vscode-input-foreground);
    background: var(--vscode-input-background);
    border: 1px solid var(--vscode-input-border, rgba(128,128,128,0.4));
    border-radius: 4px;
    padding: 6px 8px;
  }
  #status { font-size: 10px; opacity: 0.7; display: flex; gap: 8px; min-height: 12px; }
  #status .meter { flex: 1; max-width: 120px; height: 4px; border-radius: 2px; background: rgba(128,128,128,0.25); overflow: hidden; align-self: center; }
  #status .meter span { display: block; height: 100%; width: 0; background: var(--vscode-progressBar-background, #0e70c0); }
  #typing { font-size: 11px; opacity: 0.65; display: none; }
</style>
</head>
<body>
<header>
  <button class="chip" id="model" title="Select model">model</button>
  <button class="chip" id="mode" title="Permission mode">mode</button>
  <span class="spacer"></span>
  <button class="chip" id="new" title="New session">new</button>
</header>
<div id="log"></div>
<div id="typing">working...</div>
<footer>
  <div id="status"><span id="rate"></span><span id="context"></span><span class="meter" id="meter"><span></span></span></div>
  <div id="attachments" class="attachments"></div>
  <div id="composer">
    <button id="attach" class="secondary" title="Attach images (or paste/drop them)">Image</button>
    <textarea id="input" rows="2" placeholder="Ask Heads about this workspace"></textarea>
    <button id="send">Send</button>
    <button id="stop" class="danger" disabled>Stop</button>
  </div>
  <input id="file" type="file" accept="image/png,image/jpeg,image/gif,image/webp" multiple hidden>
</footer>
<script nonce="${nonce}">
(function () {
  const vscode = acquireVsCodeApi();
  const log = document.getElementById('log');
  const input = document.getElementById('input');
  const send = document.getElementById('send');
  const stop = document.getElementById('stop');
  const typing = document.getElementById('typing');
  const attachButton = document.getElementById('attach');
  const fileInput = document.getElementById('file');
  const tray = document.getElementById('attachments');
  const modelChip = document.getElementById('model');
  const modeChip = document.getElementById('mode');
  const rate = document.getElementById('rate');
  const contextLabel = document.getElementById('context');
  const meter = document.querySelector('#meter span');
  const newButton = document.getElementById('new');
  const status = { busy: false, provider: '', model: '', mode: '', window: 0 };
  let streamBubble = null;
  let streamText = '';
  let lastNotice = { text: '', at: 0 };
  let pendingImages = [];
  const MAX_IMAGES = 6;
  const MAX_IMAGE_BYTES = 4000000;
  const toolCards = new Map();

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 60;
  }

  function scroll(force) {
    if (force || nearBottom()) log.scrollTop = log.scrollHeight;
  }

  function addRow(who, text, kind) {
    const row = el('div', 'row ' + kind);
    row.appendChild(el('div', 'who', who));
    row.appendChild(el('div', 'bubble', text));
    log.appendChild(row);
    scroll(true);
    return row.querySelector('.bubble');
  }

  function notice(text, level) {
    const now = Date.now();
    if (lastNotice.text === text && now - lastNotice.at < 1500) return;
    lastNotice = { text: text, at: now };
    log.appendChild(el('div', 'notice ' + (level || 'info'), text));
    scroll();
  }

  function updateHeader() {
    modelChip.textContent = status.model ? status.model : 'model';
    modelChip.title = (status.provider ? status.provider + ' / ' : '') + (status.model || 'select model');
    modeChip.textContent = status.mode || 'mode';
    modeChip.title = 'Permission mode: ' + (status.mode || 'unknown');
  }

  function setBusy(busy) {
    status.busy = busy;
    typing.style.display = busy ? 'block' : 'none';
    send.disabled = busy;
    stop.disabled = !busy;
    newButton.disabled = busy;
  }

  function finishStream() {
    streamBubble = null;
    streamText = '';
  }

  function ensureStream() {
    if (!streamBubble) {
      streamBubble = addRow('heads', '', 'assistant');
      streamText = '';
    }
    return streamBubble;
  }

  function toolCard(name) {
    const existing = toolCards.get(name);
    if (existing) return existing;
    const card = el('div', 'tool');
    const head = el('div', 'tool-head');
    head.appendChild(el('span', 'tool-name', name));
    const detail = el('span', 'tool-detail', '');
    head.appendChild(detail);
    const body = el('pre', '', '');
    card.appendChild(head);
    card.appendChild(body);
    head.addEventListener('click', function () {
      body.style.display = body.style.display === 'none' ? 'block' : 'none';
    });
    log.appendChild(card);
    scroll();
    const entry = { card: card, head: head, detail: detail, body: body };
    toolCards.set(name, entry);
    return entry;
  }

  function summarizeArgs(args) {
    if (!args || typeof args !== 'object') return '';
    const keys = Object.keys(args);
    if (!keys.length) return '';
    const first = keys[0];
    let value = args[first];
    if (typeof value === 'object') value = JSON.stringify(value);
    value = String(value === undefined ? '' : value).replace(/\\s+/g, ' ').slice(0, 120);
    return first + ': ' + value;
  }

  function approvalCard(params) {
    const card = el('div', 'approval');
    card.appendChild(el('div', 'title', params.title || params.name || 'Permission required'));
    if (params.reason) card.appendChild(el('div', 'reason', params.reason));
    const detail = params.detail || (params.args ? JSON.stringify(params.args, null, 2) : '');
    card.appendChild(el('pre', '', detail));
    const actions = el('div', 'actions');
    const buttons = [];
    function add(label, decision, cls) {
      const button = el('button', cls || '', label);
      button.addEventListener('click', function () {
        buttons.forEach(function (item) { item.disabled = true; });
        button.textContent = decision === 'no' ? 'Denied' : 'Allowed';
        vscode.postMessage({ type: 'approval', id: params.id, decision: decision });
      });
      actions.appendChild(button);
      buttons.push(button);
    }
    add('Allow once', 'yes');
    add('Always allow', 'always', 'secondary');
    add('Deny', 'no', 'danger');
    card.appendChild(actions);
    log.appendChild(card);
    scroll(true);
  }

  function handleEvent(method, params) {
    switch (method) {
      case 'chat/started':
        setBusy(true);
        finishStream();
        toolCards.forEach(function (entry) {
          entry.detail.textContent = 'interrupted';
          entry.card.classList.add('error');
        });
        toolCards.clear();
        break;
      case 'chat/thinking':
        if (params.active) setBusy(true);
        break;
      case 'chat/delta': {
        const bubble = ensureStream();
        streamText += params.text || '';
        bubble.textContent = streamText;
        scroll();
        break;
      }
      case 'chat/message':
        if (streamBubble) {
          // Keep streamed text when the final text is empty; that is the
          // cancel path, where request_end("") follows a partial answer.
          if ((params.text || '').trim()) streamBubble.textContent = params.text;
          finishStream();
        } else if ((params.text || '').trim()) {
          addRow('heads', params.text, 'assistant');
        }
        break;
      case 'chat/tool': {
        const name = params.name || 'tool';
        const entry = toolCard(name);
        if (params.phase === 'begin') {
          entry.detail.textContent = summarizeArgs(params.args);
        } else if (params.phase === 'stream') {
          entry.body.textContent += params.chunk || '';
          scroll();
        } else if (params.phase === 'result') {
          entry.detail.textContent = params.display || '';
          entry.body.textContent = params.diff || params.detail || '';
          entry.card.classList.add(params.isError ? 'error' : 'ok');
          toolCards.delete(name);
          scroll();
        }
        break;
      }
      case 'chat/approval':
        approvalCard(params);
        break;
      case 'chat/notice':
        notice(params.text || '', params.level || 'info');
        break;
      case 'chat/usage':
        if (params.cumulative) {
          status.input = params.cumulative.input_tokens;
          status.output = params.cumulative.output_tokens;
        }
        break;
      case 'chat/context': {
        const tokens = params.tokens || 0;
        const window = params.window || status.window || 0;
        status.window = window;
        contextLabel.textContent = tokens ? (Math.round(tokens / 100) / 10) + 'K' + (window ? ' / ' + Math.round(window / 1000) + 'K' : '') : '';
        contextLabel.title = tokens + ' context tokens' + (window ? ' of ' + window : '');
        meter.style.width = window ? Math.min(100, Math.round((tokens / window) * 100)) + '%' : '0';
        break;
      }
      case 'chat/done':
        setBusy(false);
        finishStream();
        if (params.tokensPerSecond) rate.textContent = params.tokensPerSecond + ' tok/s';
        if (params.error && params.error !== 'interrupted') notice(params.error, 'error');
        if (params.interrupted) notice('Interrupted.', 'warning');
        break;
      case 'chat/state':
      case 'session/changed':
        applyState(params);
        break;
      case 'bridge/down':
        setBusy(false);
        notice(params.text || 'heads stopped.', 'error');
        break;
      default:
        break;
    }
  }

  function applyState(state) {
    if (!state) return;
    if (state.provider) status.provider = state.provider;
    if (state.model) status.model = state.model;
    if (state.mode) status.mode = state.mode;
    if (state.contextWindow) status.window = state.contextWindow;
    if (typeof state.busy === 'boolean') setBusy(state.busy);
    updateHeader();
    if (state.session && state.session.title) {
      document.title = state.session.title;
    }
  }

  window.addEventListener('message', function (event) {
    const message = event.data;
    if (!message) return;
    if (message.type === 'event') {
      handleEvent(message.method, message.params || {});
    } else if (message.type === 'state') {
      applyState(message.state);
    } else if (message.type === 'notice') {
      notice(message.text || '', message.level || 'info');
    } else if (message.type === 'reset') {
      log.textContent = '';
      rootToolCards();
      finishStream();
      rate.textContent = '';
      contextLabel.textContent = '';
      meter.style.width = '0';
    } else if (message.type === 'history') {
      renderHistory(message.messages || []);
    } else if (message.type === 'restarted') {
      notice('Bridge restarted.', 'info');
    }
  });

  function rootToolCards() {
    toolCards.forEach(function (entry) { entry.card.remove(); });
    toolCards.clear();
  }

  function renderHistory(messages) {
    messages.forEach(function (item) {
      if (!item) return;
      const hasImages = item.imageNames && item.imageNames.length;
      if (!item.content && !hasImages) return;
      if (item.role === 'user') {
        const bubble = addRow('you', item.content || '', 'user');
        if (hasImages) addNameStrip(bubble, item.imageNames);
      } else if (item.role === 'assistant') {
        addRow('heads', item.content, 'assistant');
      }
    });
    scroll(true);
  }

  function addNameStrip(bubble, names) {
    const strip = el('div', 'attachments');
    names.forEach(function (name) {
      strip.appendChild(el('div', 'attachment', name));
    });
    bubble.insertBefore(strip, bubble.firstChild);
  }

  function addThumbs(bubble, items) {
    const strip = el('div', 'thumbs');
    items.forEach(function (item) {
      const img = document.createElement('img');
      img.src = item.dataUrl;
      img.alt = item.name;
      strip.appendChild(img);
    });
    bubble.insertBefore(strip, bubble.firstChild);
  }

  function formatSize(size) {
    if (size >= 1000000) return (Math.round(size / 100000) / 10) + ' MB';
    if (size >= 1000) return Math.round(size / 1000) + ' KB';
    return size + ' B';
  }

  function renderTray() {
    tray.textContent = '';
    pendingImages.forEach(function (item, index) {
      const chip = el('div', 'attachment');
      const thumb = document.createElement('img');
      thumb.src = item.dataUrl;
      thumb.alt = item.name;
      chip.appendChild(thumb);
      const label = el('span', '', item.name + ' (' + formatSize(item.bytes) + ')');
      label.title = item.name;
      chip.appendChild(label);
      const remove = el('button', '', 'x');
      remove.title = 'Remove image';
      remove.addEventListener('click', function () {
        pendingImages.splice(index, 1);
        renderTray();
      });
      chip.appendChild(remove);
      tray.appendChild(chip);
    });
    tray.style.display = pendingImages.length ? 'flex' : 'none';
  }

  function addFiles(files) {
    Array.prototype.slice.call(files || []).forEach(function (file) {
      if (!file || !/^image\\/(png|jpeg|gif|webp)$/.test(file.type)) {
        notice('Only PNG, JPEG, GIF, or WebP images can be attached.', 'warning');
        return;
      }
      if (pendingImages.length >= MAX_IMAGES) {
        notice('At most ' + MAX_IMAGES + ' images per message.', 'warning');
        return;
      }
      if (file.size > MAX_IMAGE_BYTES) {
        notice(file.name + ' is larger than 4 MB.', 'error');
        return;
      }
      const reader = new FileReader();
      reader.onload = function () {
        const result = String(reader.result || '');
        const comma = result.indexOf(',');
        if (comma < 0) return;
        pendingImages.push({
          name: file.name || 'image',
          mediaType: file.type,
          data: result.slice(comma + 1),
          bytes: file.size,
          dataUrl: result,
        });
        renderTray();
      };
      reader.readAsDataURL(file);
    });
  }

  function submit() {
    const text = input.value;
    if ((!text.trim() && !pendingImages.length) || status.busy) return;
    const outbound = pendingImages.map(function (item) {
      return { name: item.name, mediaType: item.mediaType, data: item.data };
    });
    const shown = pendingImages.slice();
    input.value = '';
    input.style.height = 'auto';
    const bubble = addRow('you', text.trim(), 'user');
    if (shown.length) addThumbs(bubble, shown);
    pendingImages = [];
    renderTray();
    finishStream();
    vscode.postMessage({ type: 'send', text: text, images: outbound });
  }

  send.addEventListener('click', submit);
  stop.addEventListener('click', function () { vscode.postMessage({ type: 'cancel' }); });
  attachButton.addEventListener('click', function () { fileInput.click(); });
  fileInput.addEventListener('change', function () {
    addFiles(fileInput.files);
    fileInput.value = '';
  });
  ['dragover', 'drop'].forEach(function (name) {
    document.addEventListener(name, function (event) {
      if (!event.dataTransfer) return;
      event.preventDefault();
      if (name === 'drop') addFiles(event.dataTransfer.files);
    });
  });
  input.addEventListener('paste', function (event) {
    const data = event.clipboardData;
    if (!data) return;
    const files = [];
    Array.prototype.slice.call(data.items || []).forEach(function (item) {
      if (item.kind === 'file') {
        const file = item.getAsFile();
        if (file) files.push(file);
      }
    });
    if (files.length) {
      event.preventDefault();
      addFiles(files);
    }
  });
  modelChip.addEventListener('click', function () { vscode.postMessage({ type: 'pickModel' }); });
  modeChip.addEventListener('click', function () { vscode.postMessage({ type: 'pickMode' }); });
  document.getElementById('new').addEventListener('click', function () {
    if (status.busy) return;
    log.textContent = '';
    rate.textContent = '';
    contextLabel.textContent = '';
    meter.style.width = '0';
    rootToolCards();
    finishStream();
    vscode.postMessage({ type: 'newSession' });
  });
  input.addEventListener('keydown', function (event) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      submit();
    }
  });
  input.addEventListener('input', function () {
    input.style.height = 'auto';
    input.style.height = Math.min(160, input.scrollHeight) + 'px';
  });

  setBusy(false);
  updateHeader();
  renderTray();
  vscode.postMessage({ type: 'ready' });
})();
</script>
</body>
</html>`;
  }
}

async function pickModel() {
  const active = await ensureBridge();
  const result = await active.request('models/list', {}, 60000);
  const choices = result.choices || [];
  if (!choices.length) {
    const reasons = (result.failures || []).map((row) => row.provider + ': ' + row.error).join('\n');
    vscode.window.showWarningMessage('No models available.' + (reasons ? ' ' + reasons : ''));
    return;
  }
  const items = choices.map((choice) => ({
    label: choice.model,
    description: choice.provider,
    detail: active.state.model === choice.model && active.state.provider === choice.provider ? 'current' : '',
    provider: choice.provider,
    model: choice.model,
  }));
  const picked = await vscode.window.showQuickPick(items, {
    title: 'Heads: select model',
    matchOnDescription: true,
    placeHolder: active.state.provider + ' / ' + active.state.model,
  });
  if (!picked) return;
  const state = await active.request('model/set', { provider: picked.provider, model: picked.model });
  bridge.state = state;
  if (chatView) chatView.post('event', { method: 'session/changed', params: state });
}

async function pickMode() {
  const active = await ensureBridge();
  const picked = await vscode.window.showQuickPick(
    active.permissionModes.map((mode) => ({
      label: mode,
      description: MODE_HELP[mode] || '',
    })),
    { title: 'Heads: permission mode', placeHolder: active.state.mode }
  );
  if (!picked) return;
  const state = await active.request('mode/set', { mode: picked.label });
  bridge.state = state;
  if (chatView) chatView.post('event', { method: 'session/changed', params: state });
}

const MODE_HELP = {
  ask: 'ask before every tool call',
  edits: 'allow edits, ask for shell and the rest',
  auto: 'run everything inside the workspace',
  plan: 'read-only planning, no edits or shell',
  readonly: 'read-only',
};

async function newSession() {
  const active = await ensureBridge();
  await active.request('session/new', {});
  const state = await active.request('chat/state', {});
  bridge.state = state;
  if (chatView) {
    chatView.post('reset', {});
    chatView.post('event', { method: 'session/changed', params: state });
  }
}

async function resumeSession() {
  const active = await ensureBridge();
  const result = await active.request('session/list', {});
  const sessions = result.sessions || [];
  if (!sessions.length) {
    vscode.window.showInformationMessage('Heads: no saved sessions in this workspace.');
    return;
  }
  const picked = await vscode.window.showQuickPick(
    sessions.map((row) => ({
      label: row.title || row.id,
      description: row.id,
      detail: (row.model || '') + (row.messages !== undefined ? '  ' + row.messages + ' messages' : ''),
      id: row.id,
    })),
    { title: 'Heads: resume session', matchOnDescription: true }
  );
  if (!picked) return;
  const state = await active.request('session/load', { id: picked.id });
  bridge.state = state;
  const history = await active.request('session/history', { limit: 60 });
  if (chatView) {
    chatView.post('reset', {});
    chatView.post('event', { method: 'session/changed', params: state });
    chatView.post('history', { messages: history.messages || [] });
  }
}

async function restartBridge() {
  if (bridge) bridge.stop();
  bridge = null;
  await ensureBridge();
  if (chatView) {
    chatView.post('restarted', {});
    chatView.post('event', { method: 'session/changed', params: bridge.state });
  }
}

function activate(context) {
  extensionContext = context;
  output = vscode.window.createOutputChannel('Heads');
  context.subscriptions.push(output);

  chatView = new ChatViewProvider(context);
  context.subscriptions.push(
    vscode.window.registerWebviewViewProvider('heads.chat', chatView, {
      webviewOptions: { retainContextWhenHidden: true },
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand('heads.openChat', () =>
      vscode.commands.executeCommand('heads.chat.focus')
    ),
    vscode.commands.registerCommand('heads.newChat', () => newSession().catch(showError)),
    vscode.commands.registerCommand('heads.selectModel', () => pickModel().catch(showError)),
    vscode.commands.registerCommand('heads.selectMode', () => pickMode().catch(showError)),
    vscode.commands.registerCommand('heads.resumeSession', () => resumeSession().catch(showError)),
    vscode.commands.registerCommand('heads.restart', () => restartBridge().catch(showError)),
    vscode.commands.registerCommand('heads.stop', () => {
      if (!bridge || !bridge.started) return;
      bridge.request('chat/cancel', {}).catch(showError);
    })
  );

  context.subscriptions.push({ dispose: () => { if (bridge) bridge.stop(); } });
}

function deactivate() {
  if (bridge) bridge.stop();
}

module.exports = { activate, deactivate };
