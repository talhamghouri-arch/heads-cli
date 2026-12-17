'use strict';

// Tests for the VS Code webview panel without a VS Code host. The `vscode`
// module is replaced with a small mock before extension.js is loaded.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
const test = require('node:test');

const posted = [];
const commands = [];
let registeredProvider = null;

const vscodeMock = {
  Uri: {
    joinPath(base, ...parts) {
      return { fsPath: path.join(base.fsPath || base.path || '', ...parts) };
    },
  },
  window: {
    createOutputChannel() {
      return { appendLine() {}, dispose() {} };
    },
    registerWebviewViewProvider(_id, provider) {
      registeredProvider = provider;
      return { dispose() {} };
    },
    showErrorMessage() {},
    showWarningMessage() {},
    showInformationMessage() {},
  },
  commands: {
    registerCommand(name) {
      commands.push(name);
      return { dispose() {} };
    },
    executeCommand(name, ...args) {
      commands.push({ name, args });
      return Promise.resolve();
    },
  },
  workspace: {
    workspaceFolders: undefined,
    getConfiguration() {
      return { get() { return undefined; } };
    },
  },
};

const originalLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === 'vscode') return vscodeMock;
  return originalLoad.call(this, request, parent, isMain);
};

const extension = require('../extension.js');
Module._load = originalLoad;

function makeContext() {
  return {
    extensionUri: { fsPath: '/tmp/heads-vscode' },
    subscriptions: [],
  };
}

function makeView() {
  const view = {
    webview: {
      cspSource: 'vscode-webview://test',
      options: null,
      html: '',
      postMessage(message) {
        posted.push(message);
        return Promise.resolve(true);
      },
      onDidReceiveMessage(callback) {
        view._onMessage = callback;
      },
    },
    onDidDispose(callback) {
      view._onDispose = callback;
    },
  };
  return view;
}

test('activate registers the chat view and commands', () => {
  extension.activate(makeContext());
  assert.ok(registeredProvider, 'webview provider was not registered');
  for (const name of [
    'heads.openChat',
    'heads.newChat',
    'heads.selectModel',
    'heads.selectMode',
    'heads.resumeSession',
    'heads.restart',
    'heads.stop',
  ]) {
    assert.ok(commands.includes(name), 'missing command: ' + name);
  }
});

test('webview HTML carries a nonce-based content security policy', () => {
  const view = makeView();
  registeredProvider.resolveWebviewView(view);
  const html = view.webview.html;
  assert.equal(view.webview.options.enableScripts, true);
  assert.match(html, /http-equiv="Content-Security-Policy"/);
  assert.match(html, /default-src 'none'/);
  const csp = html.match(/content="([^"]+)"/);
  assert.ok(csp, 'CSP meta tag is missing');
  const nonceMatch = csp[1].match(/script-src 'nonce-([^']+)'/);
  assert.ok(nonceMatch, 'script-src nonce is missing');
  assert.ok(html.includes('<script nonce="' + nonceMatch[1] + '">'), 'script tag does not use the CSP nonce');
  assert.match(view.webview.options.localResourceRoots[0].fsPath, /media$/);
  const scriptTags = html.match(/<script\b[^>]*>/g) || [];
  assert.ok(scriptTags.length > 0, 'webview script is missing');
  for (const tag of scriptTags) {
    assert.ok(tag.includes('nonce='), 'script tag without nonce: ' + tag);
  }
});

test('ready message posts state and unknown messages are ignored', async () => {
  const view = makeView();
  registeredProvider.resolveWebviewView(view);
  posted.length = 0;
  await view._onMessage({ type: 'ready' });
  assert.equal(posted[0].type, 'state');
  assert.deepEqual(posted[0].state, {});
  assert.equal(posted[0].attached, false);
  posted.length = 0;
  await view._onMessage({ type: 'not-a-real-message' });
  await view._onMessage(null);
  await view._onMessage({ type: 42 });
  assert.equal(posted.length, 0);
});

test('openSettings forwards to the VS Code settings command', async () => {
  const view = makeView();
  registeredProvider.resolveWebviewView(view);
  commands.length = 0;
  await view._onMessage({ type: 'openSettings' });
  assert.deepEqual(commands, [
    { name: 'workbench.action.openSettings', args: ['heads'] },
  ]);
});

test('empty sends do nothing before a bridge starts', async () => {
  const view = makeView();
  registeredProvider.resolveWebviewView(view);
  posted.length = 0;
  await view._onMessage({ type: 'send', text: '   ' });
  assert.equal(posted.length, 0);
});

test('webview renders untrusted text without innerHTML', () => {
  const source = fs.readFileSync(path.join(__dirname, '..', 'extension.js'), 'utf8');
  assert.ok(!/\binnerHTML\b/.test(source), 'extension.js uses innerHTML');
  assert.ok(!/\bouterHTML\b/.test(source), 'extension.js uses outerHTML');
  assert.ok(!/\binsertAdjacentHTML\b/.test(source), 'extension.js uses insertAdjacentHTML');
  assert.ok(source.includes('textContent'), 'expected textContent rendering');
});
